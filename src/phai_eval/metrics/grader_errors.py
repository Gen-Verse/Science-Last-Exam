"""Runtime grading decisions for Harbor receipts."""

from phai_eval.contracts.scoring.metric_contract import Comparison
from phai_eval.sdk.rewards import verifier_rewards


def is_judge_error(receipt):
    """Judge transport or policy failure, independent of an authored reward."""
    relay = receipt.get("judge_relay") or {}
    if relay.get("status") != "used":
        return False
    successful = any(
        str(status).isdigit() and 200 <= int(status) < 300 and count > 0
        for status, count in (relay.get("upstream_status_counts") or {}).items()
    )
    return bool(
        relay.get("connection_failure")
        or (relay.get("forwarded_requests", 0) > 0 and not successful)
        or (receipt.get("verifier_outcome") or {}).get("exception_type") == "JudgeNetworkError"
    )


def is_grader_error(receipt, metrics=None):
    """Service reward failures are grader errors only without agent exceptions.

    Include generation/replay evidence: an agent crash can prevent service
    grading, and missing reward alone must not authorize replaying model work.
    Declared verifier flags retain their behavior; numeric 1 equals 1.0.
    """
    if receipt.get("failed_phase") == "environment_setup":
        return False
    if is_judge_error(receipt) or (metrics or {}).get("invalid_pass_flags"):
        return True
    if (receipt.get("reward_source") or {}).get("status") == "failed" and not any(
        stage.get("agent_exception_type")
        for stage in (receipt, receipt.get("generation") or {}, receipt.get("replay") or {})
    ):
        return True
    declaration = (metrics or {}).get("grader_error")
    if not declaration:
        return False
    value = verifier_rewards(receipt).get(declaration["key"])
    expected = declaration["value"]

    # Do not equate textual flags or booleans with numerical flags.
    def numeric(value):
        return isinstance(value, int | float) and not isinstance(value, bool)

    same_type = numeric(value) and numeric(expected) or type(value) is type(expected)
    return same_type and value == expected


def harbor_metrics(receipt, metrics, scope=None):
    """Keep legacy receipts unchanged unless a task or contract declares metrics."""
    default_error = {"key": "grader_error", "value": 1}
    if scope is not None:
        return {**scope, "grader_error": metrics.get("grader_error") or default_error}
    if "metadata" not in receipt:
        return metrics
    metadata = receipt.get("metadata") or {}
    primary = metadata.get("raw_metric", (metrics or {}).get("primary", "reward"))
    if not isinstance(primary, str) or not primary:
        raise ValueError("metadata.raw_metric requires a nonempty verifier key")
    resolved = {
        **(metrics or {}),
        "primary": primary,
        "grader_error": (metrics or {}).get("grader_error") or default_error,
    }
    if resolved.get("success"):
        resolved["success"] = {"metric": primary, **resolved["success"]}
    elif {"pass_operator", "pass_at", "pass_metric"} & metadata.keys():
        resolved["success"] = Comparison(
            metric=metadata.get("pass_metric", primary),
            op=metadata.get("pass_operator", ">="),
            threshold=metadata.get("pass_at", 1),
        ).model_dump()
    else:
        rewards = verifier_rewards(receipt)
        flags = [key for key in ("passed", "pass", "equivalence_pass") if key in rewards]
        if flags:
            value = rewards[flags[0]]
            if value not in (0, 1) or any(rewards[key] != value for key in flags):
                resolved["invalid_pass_flags"] = True
            resolved["success"] = Comparison(metric=flags[0], op="==", threshold=1).model_dump()
        elif metadata.get("pass_policy") == "fallback_60_percent":
            resolved["success"] = Comparison(metric=primary, op=">=", threshold=0.6).model_dump()
    return resolved
