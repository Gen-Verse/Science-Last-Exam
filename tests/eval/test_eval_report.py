"""Local CLI through published JSON, with only the Docker boundary replaced."""

import json
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from phai_eval import cli
from phai_eval.runners import harbor_sandbox


def _run(root, trial, *args, expected=0):
    output = root / "run"
    with (
        patch.object(harbor_sandbox, "preflight"),
        patch.object(harbor_sandbox, "sweep"),
        patch.object(harbor_sandbox, "_worker", trial),
        redirect_stdout(StringIO()) as stream,
    ):
        status = cli.main(
            ["self-check", str(root / "demo.phai"), "--output-dir", str(output), *args]
        )
        assert status == expected, stream.getvalue()
    return tuple(
        json.loads((output / f"{name}.json").read_text()) for name in ("summary", "results")
    )


def _task(root, name, metadata):
    task = root / name
    task.mkdir()
    (task / "instruction.md").write_text("task")
    (task / "task.toml").write_text("[metadata]\n" + metadata)


def _receipt(**values):
    return {"success": True, "result": {"verifier_result": {"rewards": values}}}


def test_local_nonreward_metric_context_and_sample_selection(tmp_path):
    for name in ("a", "b"):
        _task(tmp_path, name, 'subset="repair"\ngroups={field="math"}\ncounts={items=2}')
    (tmp_path / "demo.phai").write_text('[benchmark]\npath="."\n[execution]\nsamples_per_task=2')
    (tmp_path / "phai-benchmark.toml").write_text(
        """task_metadata="meta.json"
[metrics]
schema_version=1
sampling={source="execution",key="samples_per_task"}
[[metrics.scopes]]
subset="repair"
primary="reward_repair"
report=["reward_repair","reward","equivalence_pass"]
score_type="continuous"
denominator="scored_only"
success={metric="equivalence_pass",op="==",threshold=1}
headline=[{name="mean",kind="task_mean",value="score"},{name="pass_rate",kind="task_mean",value="success"}]
"""
    )
    context = {"subset": "repair", "groups": {"field": "other"}}
    (tmp_path / "meta.json").write_text(
        json.dumps({"schema_version": 1, "tasks": [{"id": "b", "metric_context": context}]})
    )

    async def trial(payload):
        return _receipt(
            reward_repair=0.75, reward=0, equivalence_pass=int(payload["task_id"] == "a#2")
        )

    summary, results = _run(tmp_path, trial, "--tasks", "a#2", "b#1", expected=1)
    assert summary["headline"][0]["value"] == 0.75
    subset = summary["metrics"]["subsets"]["repair"]
    assert [head["value"] for head in subset["headline"]] == [0.75, 0.5]
    assert summary["metrics"]["scored"] == 2
    first, second = results["results"]
    assert first["score"] == 0.75 and first["passed"] == 1 and not first["matched"]
    assert first["metadata"]["counts"] == {"items": 2}
    assert second["groups"] == context["groups"] and second["matched"]
    assert first["metrics"] == {"reward_repair": 0.75, "reward": 0, "equivalence_pass": 1}


def test_local_judge_only_continuous_checks(tmp_path):
    _task(tmp_path, "a", 'raw_metric="quality"\npass_metric="full_credit"\npass_at=1')
    (tmp_path / "a/solution").mkdir()
    (tmp_path / "demo.phai").write_text(
        '[benchmark]\npath="."\n[models.judge]\nname="judge"\nbase_url="http://localhost/v1"'
    )
    (tmp_path / "phai-benchmark.toml").write_text('[roles]\nrequired=["agent","judge"]')

    async def trial(payload):
        config = payload["config"]
        assert set(config["models"]) == {"judge"}
        return _receipt(quality=0.75, full_credit=int(config["harness"]["agent"] == "oracle"))

    summary, results = _run(tmp_path, trial)
    assert summary["state"] == "success"
    assert [r["passed"] for r in results["results"]] == [1, 0]
    assert all(r["matched"] for r in results["results"])


def test_failed_graders_cannot_pass_empty(tmp_path):
    for name in ("a", "b"):
        _task(tmp_path, name, "")
    (tmp_path / "demo.phai").write_text('[benchmark]\npath="."')

    async def trial(payload):
        if payload["task_id"] == "a":
            return _receipt(reward=0, grader_error=1)
        judge = {"status": "used", "forwarded_requests": 1, "upstream_status_counts": {"500": 1}}
        return {**_receipt(reward=0), "judge_relay": judge}

    summary, results = _run(tmp_path, trial, expected=1)
    assert list(summary["checks"]) == ["empty"]
    assert summary["metrics"]["scored"] == 0
    assert all(r["status"] == "grader_error" and not r["matched"] for r in results["results"])


def test_conjunction_checks_every_scored_sample():
    from phai_eval.metrics.self_check import check_scores

    scope = {
        "primary": "quality",
        "success": {
            "all_of": [
                {"metric": "quality", "op": ">=", "threshold": 0.7},
                {"metric": "safe", "op": "==", "threshold": 1},
            ]
        },
    }
    samples = [{"status": "scored", "metrics": {"quality": 0.75, "safe": safe}} for safe in (1, 0)]
    assert check_scores({"metric_samples": samples}, scope, expected=2) == [1, 0]
    for category in ("grader_error", "call_failure", "infra_error"):
        assert not check_scores({"category": category, "reward": 0})
    samples[0]["status"] = "unscored"
    assert not check_scores({"metric_samples": samples}, scope)


def test_standalone_verifier_metrics_and_pass_rules(tmp_path):
    cases = {
        "declared": (
            'raw_metric="score"\npass_metric="scientific_pass"',
            {"score": 0.6109, "scientific_pass": 0},
        ),
        "threshold": ('pass_at=0.75\npass_operator=">"', {}),
        "flag": ("", {"passed": 0}),
        "alternate": ("", {"pass": 0}),
        "equivalence": ("", {"equivalence_pass": 1}),
    }
    for name, (metadata, _) in cases.items():
        _task(tmp_path, name, metadata)
    (tmp_path / "demo.phai").write_text('[benchmark]\npath="."')

    async def trial(payload):
        return _receipt(reward=0.75, loss=0.15, **cases[payload["task_id"]][1])

    summary, results = _run(tmp_path, trial, expected=1)
    rows = {row["task_id"]: row for row in results["results"]}
    assert rows["declared"]["score"] == 0.6109
    for key, (_, values) in cases.items():
        row = rows[key]
        assert row["success"] is True
        assert row["metrics"] == {"reward": 0.75, "loss": 0.15, **values}
        assert row["passed"] == int(key == "equivalence")
        assert row["matched"] == (key != "equivalence")
        assert (
            row["metadata"]["pass_metric"]
            == {
                "declared": "scientific_pass",
                "threshold": "reward",
                "flag": "passed",
                "alternate": "pass",
                "equivalence": "equivalence_pass",
            }[key]
        )
    assert summary["metrics"]["overall"]["pass@k"]["1"] == 0.2
