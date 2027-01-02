import json

import pytest

from phai_eval.metrics.classification import classify
from phai_eval.metrics.metric_projection import project_metrics
from phai_eval.metrics.native_results import NATIVE_ENVELOPE_KEYS, result_receipt, validate_results
from phai_eval.metrics.scores import score_row
from phai_eval.sdk.stream_timing import FirstTokenScanner, image_stats, summarize


def test_image_stats_ignores_schema_types_and_keeps_real_images():
    schema = {"properties": {"type": {"type": ["string", "null"]}}}
    image = {"type": "image", "source": {"data": "YQ=="}}
    assert image_stats(
        {"tools": [schema], "content": [image, {"type": "image", "source": []}]}
    ) == (1, 1)


@pytest.mark.parametrize(
    ("protocol", "event"),
    [
        ("openai-chat", {"choices": 1}),
        ("openai-chat", {"choices": [None, {"delta": []}]}),
        ("anthropic-messages", {"type": {}}),
        ("anthropic-messages", {"type": "content_block_start", "content_block": 1}),
        ("anthropic-messages", {"type": "content_block_delta", "delta": []}),
        ("openai-responses", {"type": []}),
    ],
)
def test_first_token_ignores_malformed_fields(protocol, event):
    assert not FirstTokenScanner(protocol).feed(b"data: " + json.dumps(event).encode() + b"\n\n")


def test_only_historical_execute_wrapper_collisions_count_as_platform_failures():
    receipt = {
        "stage": "execute",
        "status": "failed",
        "failure_scope": "task",
        "error_type": "FileExistsError",
        "error": "Runtime operation failed; inspect private worker logs",
    }
    assert classify(receipt)[0] == "platform_failure"
    assert classify(receipt, mode="rollout")[0] == "platform_failure"
    for change in (
        {"stage": None},
        {"status": "success"},
        {"error_type": "RuntimeError"},
        {"error": "task error"},
        {"result": {}},
    ):
        assert classify({**receipt, **change})[0] == "unscored"
    assert classify({**receipt, "reward": 0}, mode="rollout")[0] == "sampled"


def _oom_service(status="running", name="main", environment="environment"):
    return {
        "service": name,
        "environment": environment,
        "state": {"OOMKilled": True, "Status": status},
    }


@pytest.mark.parametrize(
    "extra,category",
    [
        ({"failure_category": "platform_failure"}, "platform_failure"),
        ({"failed_phase": "agent_setup"}, "environment_failure"),
        ({"model_relay": {"connection_failure": True}}, "call_failure"),
        (
            {
                "model_relay": {
                    "status": "used",
                    "forwarded_requests": 1,
                    "upstream_status_counts": {"402": 1},
                }
            },
            "call_failure",
        ),
        ({"model_relay": {"upstream_status_counts": {"500": 1}}}, "call_failure"),
        ({"model_relay": {"timing": {"decode_tps_p50": 40}}}, "call_failure"),
        (
            {
                "result": {
                    "agent_result": {
                        "metadata": {"controller_failure": {"type": "ControllerError"}}
                    }
                }
            },
            "environment_failure",
        ),
    ],
)
def test_oom_preserves_higher_priority_category_and_cause(extra, category):
    receipt = {"kind": "harbor", "reward": 0, "agent_exception_type": "AgentTimeoutError", **extra}
    expected = classify(receipt)
    assert expected[0] == category
    assert classify({**receipt, "service_summary": [_oom_service()]}) == expected


@pytest.mark.parametrize("reward", [0, 1])
def test_recovered_child_oom_keeps_clean_score(reward):
    receipt = {
        "result": {"exception_info": None, "verifier_result": {"rewards": {"reward": reward}}},
        "agent_exception_type": None,
        "verifier_outcome": {"status": "passed"},
        "service_summary": [_oom_service()],
    }
    row = score_row(receipt)
    assert row["category"] == "scored" and row["reward"] == reward
    assert not row["retryable"] and not row["cause"]
    assert classify(receipt, mode="rollout")[0] == "sampled"
    failed = {**receipt, "status": "failed"}
    assert classify(failed, mode="rollout")[1]["exception_type"] == "container_oom"


def test_oom_does_not_reclassify_legacy_receipt_without_kind():
    receipt = {"failure_category": "resources", "reward": 1, "agent_exception_type": "AgentCrash"}
    assert classify({**receipt, "service_summary": [_oom_service()]}) == classify(receipt)
    assert classify(receipt)[0] == "scored"


def test_positive_timeout_score_requires_container_exit_for_oom_attribution():
    receipt = {
        "result": {"exception_info": {"exception_type": "AgentTimeoutError"}},
        "agent_exception_type": "AgentTimeoutError",
        "reward": 0.75,
    }
    running = score_row({**receipt, "service_summary": [_oom_service()]})
    assert running["category"] == "scored" and running["reward"] == 0.75
    exited = score_row({**receipt, "service_summary": [_oom_service("exited")]})
    assert exited["cause"]["exception_type"] == "container_oom"
    assert exited["reward"] is None and exited["verifier_reward"] == 0.75


@pytest.mark.parametrize(
    "failure",
    [{}, {"reward": 0, "grader_error": True}, {"reward": 1, "agent_exception_type": "AgentCrash"}],
)
def test_oom_identifies_failed_sidecar(failure):
    service = _oom_service(name="compiler")
    category, cause = classify({**failure, "service_summary": [service]})
    assert category == "environment_failure" and cause["exception_type"] == "container_oom"
    assert cause["role"] == "service" and "compiler (environment)" in cause["message"]


@pytest.mark.parametrize("forwarded", [0, 1])
def test_container_oom_excludes_reward_without_changing_start_evidence(forwarded):
    receipt = {
        "agent_exception_type": "AgentCrash",
        "result": {
            "exception_info": {"exception_type": "AgentCrash"},
            "verifier_result": {"rewards": {"reward": 0}},
        },
        "model_relay": {"status": "used", "forwarded_requests": forwarded, "rejected_requests": 0},
        "service_summary": [_oom_service()],
    }
    row = score_row(receipt)
    assert row["category"] == "environment_failure"
    assert row["cause"]["exception_type"] == "container_oom"
    assert row["role"] == "agent" and "main (environment)" in row["cause"]["message"]
    assert row["agent_did_not_start"] is (forwarded == 0)
    assert row["reward"] is None and row["verifier_reward"] == 0 and row["retryable"]
    assert classify(receipt, mode="rollout") == (row["category"], row["cause"])


@pytest.mark.parametrize("flag", [False, None, "true", 1])
def test_exit_137_requires_positive_container_oom_evidence(flag):
    service = {"state": {"ExitCode": 137, "OOMKilled": flag}}
    previous = {"service_summary": [{"state": {"OOMKilled": True}}]}
    receipt = {
        "reward": 1,
        "agent_exception_type": "AgentCrash",
        "stage_oom_kills": 1,
        "service_summary": [None, {"state": None}, service],
        "agent_start_retry": {"attempts": [previous, {}]},
    }
    assert classify(receipt)[0] == "scored"


@pytest.mark.parametrize("stage", ["generation", "replay"])
def test_container_oom_applies_to_both_harbor_stages_only(stage):
    evidence = {
        "service_summary": [{"environment": "tests", "service": "main", "oom_killed": True}]
    }
    assert score_row({"reward": 1, stage: evidence})["category"] == "scored"
    row = score_row({"reward": 1, "verifier_outcome": {"status": "failed"}, stage: evidence})
    assert row["category"] == "environment_failure"
    assert row["cause"]["exception_type"] == "container_oom"
    assert row["role"] == "verifier" and "main (tests)" in row["cause"]["message"]
    native = {"kind": "native", "native_status": "scored", "score": 1, **evidence}
    assert classify(native)[0] == "scored"
    assert classify({**native, "native_status": "scorer_error", "score": None})[0] == "grader_error"


def test_native_results():
    assert NATIVE_ENVELOPE_KEYS == {"platform_release_tag", "stream_timing"}
    row = {"task_id": "a", "status": "infra_error", "failure_category": "provider_timeout"}
    assert validate_results({"results": [row]}, ["a"]) == [row]
    receipt = result_receipt(row)
    assert classify(receipt)[0] == "call_failure"
    assert score_row(receipt)["retryable"]
    with pytest.raises(ValueError, match="cannot have a score"):
        validate_results({"results": [dict(row, score=0)]}, ["a"])


def test_timing_and_declared_score():
    summary = summarize([({"image_count": 1, "image_bytes": 7}, True)])
    assert summary["multimodal"]["image_bytes_total"] == 7
    contract = {
        "schema_version": 1,
        "sampling": {"fixed": 1},
        "scopes": [
            {
                "primary": "reward",
                "score_type": "binary",
                "denominator": "scored_only",
                "headline": [{"name": "accuracy", "kind": "task_mean", "value": "success"}],
            }
        ],
    }
    tasks = [{"task_id": name, "expected_samples": 1} for name in ("a", "b")]
    rows = [
        {
            "task_id": name,
            "samples": [
                {
                    "sample_index": 1,
                    "status": "scored",
                    "metrics": {"reward": value},
                    "execution_outcome": "completed",
                }
            ],
        }
        for name, value in (("a", 1), ("b", 0))
    ]
    result = project_metrics(contract, tasks, rows)
    assert result["complete"]
    assert result["overall"]["headline"][0]["value"] == 0.5


def test_metric_declarations_follow_selected_metadata_and_current_entries(tmp_path, monkeypatch):
    from phai_eval.contracts.base import file_signature
    from phai_eval.metrics.metric_context import benchmark_manifest, task_contexts

    manifest = tmp_path / "phai-benchmark.toml"
    entries = [{"id": "a", "metric_context": {"subset": "base"}}]
    assert benchmark_manifest(tmp_path) == {}
    manifest.write_text('task_metadata="one.json"\n[roles]\nrequired=["agent"]')
    first = tmp_path / "one.json"
    second = tmp_path / "two.json"

    def write(path, field):
        context = {"groups": {"field": field}, "counts": {"items": 1}}
        task = {"id": "a", "metric_context": context}
        path.write_text(json.dumps({"schema_version": 1, "tasks": [task]}))

    write(first, "one")
    write(second, "two")
    now = max(p.stat().st_ctime_ns for p in (manifest, first, second))
    reads = []
    read_text = type(first).read_text

    def traced(path, *args, **kwargs):
        reads.append(path)
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(file_signature, "time_ns", lambda: now + file_signature.RACY_MARGIN_NS + 1)
        patch.setattr(type(first), "read_text", traced)
        benchmark_manifest(tmp_path)["roles"]["required"].clear()
        assert benchmark_manifest(tmp_path)["roles"]["required"] == ["agent"]
        for _ in range(2):
            value = task_contexts(entries, tmp_path)["a"]
            assert value["groups"].pop("field") == "one"
            assert value["counts"].pop("items") == 1
        assert reads == [manifest, first]
    with pytest.raises(ValueError, match="unknown metadata task"):
        task_contexts([{"id": "b"}], tmp_path)
    assert task_contexts(entries, tmp_path, native=True)["a"]["subset"] == "base"
    write(first, "new")
    assert task_contexts(entries, tmp_path)["a"]["groups"]["field"] == "new"
    manifest.write_text('task_metadata="two.json"')
    assert task_contexts(entries, tmp_path)["a"]["groups"]["field"] == "two"
    second.unlink()
    with pytest.raises(FileNotFoundError):
        task_contexts(entries, tmp_path)
    manifest.unlink()
    assert task_contexts(entries, tmp_path)["a"]["subset"] == "base"


def test_cached_metadata_cannot_follow_a_retargeted_link_outside_root(tmp_path):
    from phai_eval.metrics.metric_context import task_contexts

    root = tmp_path / "benchmark"
    root.mkdir()
    (root / "phai-benchmark.toml").write_text('task_metadata="tasks.json"')
    path = root / "tasks.json"
    path.write_text('{"schema_version":1,"tasks":[]}')
    assert task_contexts([], root) == {}
    # The target has the same inode and bytes, but the new path escapes.
    outside = path.rename(tmp_path / "outside.json")
    path.symlink_to(outside)
    with pytest.raises(ValueError, match="escapes input root"):
        task_contexts([], root)


def test_metric_contract_cache_keeps_recipe_checks_and_sampling_per_request(tmp_path):
    from phai_eval.metrics.metric_context import resolve_metric_contract, resolve_sampling

    path = tmp_path / "phai-benchmark.toml"
    declaration = """[metrics]
schema_version=1
sampling={source="execution",key="samples_per_task"}
[[metrics.scopes]]
primary="reward"
score_type="binary"
denominator="all_tasks"
headline=[{name="rate",kind="task_mean",value="success"}]
"""
    path.write_text(declaration)
    contract, source = resolve_metric_contract({}, tmp_path)
    assert source == "benchmark"
    contract["scopes"][0]["headline"][0]["name"] = "changed"
    with pytest.raises(ValueError, match="recipe metrics differ"):
        resolve_metric_contract({"benchmark": {"metrics": contract}}, tmp_path)
    current, _ = resolve_metric_contract({}, tmp_path)
    assert current["scopes"][0]["headline"][0]["name"] == "rate"
    for count in (1, 3):
        assert resolve_sampling(current, {"execution": {"samples_per_task": count}}) == count
    path.write_text(declaration.replace('"rate"', '"mean"'))
    updated, _ = resolve_metric_contract({}, tmp_path)
    assert updated["scopes"][0]["headline"][0]["name"] == "mean"
