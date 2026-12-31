from phai_eval.metrics.aggregate import aggregate_scores
from phai_eval.metrics.metric_projection import project_metrics
from phai_eval.metrics.scores import score_row


def _contract():
    return {
        "schema_version": 1,
        "sampling": {"source": "execution", "key": "samples_per_task"},
        "scopes": [
            {
                "subset": "repair",
                "primary": "reward_repair",
                "report": ["reward_repair", "equivalence_pass", "reward"],
                "score_type": "continuous",
                "denominator": "scored_only",
                "success": {"metric": "equivalence_pass", "op": "==", "threshold": 1},
                "headline": [
                    {"kind": "task_mean", "name": "mean", "value": "score"},
                    {"kind": "task_mean", "name": "pass_rate", "value": "success"},
                ],
            }
        ],
    }


def _trial(task, **rewards):
    return {
        "kind": "harbor",
        "task_id": task,
        "subset": "repair",
        "result": {"verifier_result": {"rewards": rewards}},
    }


def _project(rows, contract):
    tasks = [{"task_id": row["task_id"], "expected_samples": 1, "subset": "repair"} for row in rows]
    return project_metrics(contract, tasks, rows)["subsets"]["repair"]


def test_harbor_primary_and_success_are_independent():
    contract = _contract()
    rows = []
    for value in (0, 1):
        receipt = _trial(str(value), reward=0, reward_repair=0.75, equivalence_pass=value)
        row = score_row(receipt, metrics=contract)
        assert row["reward"] == 0.75
        assert (
            row["metric_samples"][0]["metrics"] == receipt["result"]["verifier_result"]["rewards"]
        )
        rows.append(row)
    projected = _project(rows, contract)
    assert [head["value"] for head in projected["headline"]] == [0.75, 0.5]
    assert projected["report"]["reward"]["value"] == 0


def test_harbor_relay_pollution_excludes_only_interrupted_trial():
    contract = _contract()
    receipt = _trial("a", reward_repair=0, equivalence_pass=0)
    receipt["model_relay"] = {"upstream_status_counts": {"500": 1, "200": 1}}
    assert _project([receipt], contract)["scored_samples"] == 1
    receipt["agent_exception_type"] = "AgentTimeoutError"
    receipt["result"]["exception_info"] = {"exception_type": receipt["agent_exception_type"]}
    row = score_row(receipt, metrics=contract)
    assert row["category"] == "call_failure"
    sample = row["metric_samples"][0]
    assert sample["status"] == "unscored"
    assert sample["metrics"]["reward_repair"] == 0
    assert sample["execution_outcome"] == "call_failure"
    for evidence in (receipt, row):
        assert _project([evidence], contract)["scored_samples"] == 0
    del receipt["model_relay"]
    assert score_row(receipt, metrics=contract)["category"] == "scored"


def test_harbor_grader_failures_exclude_numeric_zero():
    contract = _contract()
    receipt = _trial("a", reward_repair=0, equivalence_pass=0)
    for evidence in [
        {
            "judge_relay": {
                "status": "used",
                "forwarded_requests": 1,
                "upstream_status_counts": {"500": 1},
            }
        },
        _trial("a", reward_repair=0, grader_error=1),
        _trial("a", reward_repair=0, broken="yes"),
    ]:
        trial = {**receipt, **evidence}
        if "broken" in trial["result"]["verifier_result"]["rewards"]:
            contract["grader_error"] = {"key": "broken", "value": "yes"}
        row = score_row(trial, metrics=contract)
        assert row["category"] == "grader_error"
        assert row["reward"] is None
        assert row["metric_samples"][0]["status"] == "unscored"
        for item in (trial, row):
            assert _project([item], contract)["scored_samples"] == 0


def test_harbor_per_task_metadata_preserves_raw_metrics_and_pass_rate():
    rows = []
    for value in (0, 1):
        receipt = _trial(str(value), reward=0.75, full_credit=value)
        receipt["metadata"] = {
            "raw_metric": "reward",
            "pass_metric": "full_credit",
            "pass_operator": "==",
            "pass_at": 1,
        }
        row = score_row(receipt)
        assert row["passed"] == value
        assert row["metrics"] == {"reward": 0.75, "full_credit": value}
        rows.append(row)
    overall = aggregate_scores(rows)["overall"]
    assert overall["mean@k"]["1"] == 0.75
    assert overall["pass@k"]["1"] == 0.5


def test_task_metadata_is_a_fallback_for_the_declared_scope():
    trial = _trial("a", reward=0, reward_repair=0.75, equivalence_pass=0)
    trial["metadata"] = {
        "raw_metric": "reward_repair",
        "pass_operator": ">",
        "pass_at": 0.5,
    }
    fallback = score_row(trial)
    assert fallback["reward"] == 0.75
    assert fallback["passed"] == 1
    contract = _contract()
    contract["scopes"].insert(
        0,
        {
            "primary": "reward",
            "score_type": "binary",
            "denominator": "scored_only",
            "headline": [{"kind": "task_mean", "name": "mean", "value": "score"}],
        },
    )
    scoped = score_row(trial, metrics=contract)
    assert scoped["reward"] == 0.75
    assert scoped["passed"] == 0
    trial["result"]["verifier_result"]["rewards"]["grader_error"] = 1
    assert score_row(trial)["category"] == "grader_error"


def test_standalone_invalid_pass_flags_preserve_evidence():
    for flags in ({"passed": 2}, {"passed": 1, "pass": 0}):
        row = score_row({**_trial("a", reward=1, **flags), "metadata": {}})
        assert row["category"] == "grader_error"
        assert row["metrics"] == {"reward": 1, **flags}
        assert row["passed"] is None


def test_standalone_fallback_requires_explicit_policy():
    trial = {**_trial("a", reward=0.6), "metadata": {}}
    assert "passed" not in score_row(trial)
    trial["metadata"]["pass_policy"] = "fallback_60_percent"
    assert score_row(trial)["passed"] == 1
    trial["result"]["verifier_result"]["rewards"]["passed"] = 0
    assert score_row(trial)["passed"] == 0
