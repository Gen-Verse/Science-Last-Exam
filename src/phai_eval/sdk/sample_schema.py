"""Native sample wire schema shared by writers and readers."""

from phai_eval.sdk.constants import EXECUTION_OUTCOMES, NATIVE_FAILURE_CATEGORIES


def check_samples(samples, expected=None):
    if not isinstance(samples, list):
        raise ValueError("samples must be an array")
    seen = set()
    for sample in samples:
        if not isinstance(sample, dict) or set(sample) - {
            "sample_index",
            "status",
            "metrics",
            "execution_outcome",
            "failure_category",
            "evidence",
            "diagnostics",
            "trajectory",
        }:
            raise ValueError("invalid sample fields")
        index = sample.get("sample_index")
        if (
            type(index) is not int
            or index < 1
            or index in seen
            or (expected is not None and index > expected)
        ):
            raise ValueError("duplicate or out-of-range sample_index")
        seen.add(index)
        if sample.get("status") not in {"scored", "unscored"} or not isinstance(
            sample.get("metrics"), dict
        ):
            raise ValueError("sample requires scored/unscored status and metrics")
        if sample.get("execution_outcome") not in EXECUTION_OUTCOMES:
            raise ValueError("unknown execution_outcome")
        category = sample.get("failure_category")
        if category is not None and (
            not isinstance(category, str) or category not in NATIVE_FAILURE_CATEGORIES
        ):
            raise ValueError("sample requires a known failure_category")
        evidence = sample.get("evidence")
        if evidence is not None and (not isinstance(evidence, str) or not evidence):
            raise ValueError("sample evidence must be a nonempty reference")
        trajectory = sample.get("trajectory")
        if trajectory is not None and (not isinstance(trajectory, str) or not trajectory):
            raise ValueError("sample trajectory must be a nonempty reference")


def sample_failure(sample):
    """Use explicit failure evidence for operational retry classification."""
    return sample.get("failure_category") or {
        "call_failure": "call_failure",
        "environment_failure": "environment",
        "grader_error": "scorer",
        "platform_failure": "batch_interrupted",
        "agent_timeout": "agent_timeout",
        "not_attempted": "not_attempted",
        "cancelled": "cancelled",
        "unknown": "unknown",
    }.get(sample.get("execution_outcome"))
