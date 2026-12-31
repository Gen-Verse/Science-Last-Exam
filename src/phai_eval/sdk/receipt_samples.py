"""Versioned receipt adapters preserving independent statistical sample evidence."""

from copy import deepcopy

from phai_eval.sdk.constants import (
    CALL_FAILURES,
    EXECUTION_OUTCOMES,
    NATIVE_FAILURE_CATEGORIES,
    RETRYABLE,
    FailureCategory,
    is_native_kind,
)
from phai_eval.sdk.rewards import scalar as scalar
from phai_eval.sdk.rewards import verifier_rewards as verifier_rewards
from phai_eval.sdk.sample_schema import check_samples


def execution_outcome(receipt):
    """Derive the sibling outcome field from existing failure/controller evidence."""
    explicit = receipt.get("execution_outcome")
    if explicit is not None:
        if explicit not in EXECUTION_OUTCOMES:
            raise ValueError("unknown execution_outcome")
        return explicit
    if receipt.get("grader_error") is True:
        return "grader_error"
    failure = receipt.get("failure_category")
    if failure in {"not_attempted", "cancelled", "agent_timeout"}:
        return failure
    category = NATIVE_FAILURE_CATEGORIES.get(failure, receipt.get("category"))
    error = receipt.get("error")
    error_type = error.get("type") if isinstance(error, dict) else None
    exception = (
        receipt.get("agent_exception_type")
        or error_type
        or (((receipt.get("result") or {}).get("exception_info") or {}).get("exception_type"))
    )
    if exception and "AgentTimeout" in exception:
        return "agent_timeout"
    if exception in CALL_FAILURES or category == FailureCategory.CALL_FAILURE:
        return str(FailureCategory.CALL_FAILURE)
    if category in {
        FailureCategory.ENVIRONMENT_FAILURE,
        FailureCategory.GRADER_ERROR,
        FailureCategory.PLATFORM_FAILURE,
    }:
        return str(category)
    if receipt.get("status") in {"cancelled", "not_attempted"}:
        return receipt["status"]
    if receipt.get("native_status", receipt.get("status")) in {
        "scored",
        "success",
    } or verifier_rewards(receipt):
        return "completed"
    return "unknown"


def _sample(index, metrics, source, primary):
    try:
        scalar(metrics.get(primary))
        scored = source.get("status") not in {
            "infra_error",
            "scorer_error",
            "unscored",
            "not_attempted",
        }
    except ValueError:
        # Supplied malformed scored values remain scored so projection rejects them.
        scored = primary in metrics and metrics[primary] is not None
    outcome = execution_outcome({"status": "scored" if scored else "unscored", **source})
    if outcome == "grader_error":
        scored = False
    return {
        "sample_index": index,
        "status": "scored" if scored else "unscored",
        "metrics": deepcopy(metrics),
        "execution_outcome": outcome,
        **(
            {"failure_category": source["failure_category"]}
            if source.get("failure_category")
            else {}
        ),
    }


def harbor_sample(sample, category):
    """Keep verifier evidence while excluding operationally invalid Harbor trials."""
    if category is None or category == FailureCategory.SCORED:
        return sample
    return {
        **sample,
        "status": "unscored",
        **({"execution_outcome": str(category)} if category in RETRYABLE else {}),
    }


def normalize_samples(receipt, *, schema_version=1, primary="reward"):
    """Adapt v2, native v1 trial/vector/scalar, or formal Harbor receipts."""
    if schema_version == 2 or receipt.get("result_schema_version") == 2:
        samples = receipt.get("samples")
        check_samples(samples)
        return deepcopy(samples)
    if schema_version != 1:
        raise ValueError("unsupported result_schema_version")
    try:
        native = is_native_kind(receipt)
    except ValueError:
        native = "score" in receipt
    native |= "native_status" in receipt
    if native:
        if isinstance(receipt.get("trials"), list):
            trials = receipt["trials"]
            indices = [t["trial"] for t in trials]
            if len(set(indices)) != len(indices) or any(
                type(i) is not int or i < 0 for i in indices
            ):
                raise ValueError("invalid native v1 trial indices")
            # Published v1 native trial vectors use stable zero-based indices.
            return [
                _sample(
                    t["trial"] + 1,
                    {
                        **(t.get("native_metrics") or {}),
                        **t,
                        "reward": t.get("reward", t.get("score")),
                    },
                    t,
                    primary,
                )
                for t in trials
            ]
        graded = (receipt.get("native_metrics") or {}).get("graded_list")
        if graded is not None:
            if not isinstance(graded, list) or any(type(v) is not bool for v in graded):
                raise ValueError("native graded_list requires booleans")
            return [
                _sample(i, {"reward": int(v)}, {"status": "scored"}, primary)
                for i, v in enumerate(graded, 1)
            ]
        vector = receipt.get("samples")
        if isinstance(vector, list):
            metrics = receipt.get("sample_metrics")
            return [
                _sample(
                    i,
                    {**(metrics[i - 1] if metrics else {}), "reward": value},
                    {"status": "scored" if value is not None else "unscored"},
                    primary,
                )
                for i, value in enumerate(vector, 1)
            ]
        values = {
            **(receipt.get("native_metrics") or {}),
            **(receipt.get("metrics") or {}),
            "reward": receipt.get("score", receipt.get("reward")),
        }
        return [_sample(1, values, receipt, primary)]
    values = verifier_rewards(receipt)
    # Persisted score rows retain original numeric verifier keys under metrics.
    if not values and "metrics" in receipt:
        values = receipt["metrics"]
    if not values and receipt.get("reward") is not None:
        values = {"reward": receipt["reward"]}
    sample = _sample(receipt.get("sample_index", 1), values, receipt, primary)
    return [harbor_sample(sample, receipt.get("category"))]
