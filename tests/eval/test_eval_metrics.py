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
