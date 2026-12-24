"""Evaluate each eligible sample independently of aggregate denominator policy."""

from phai_eval.metrics.metric_reducers import success_value
from phai_eval.sdk.rewards import scalar


def check_scores(row, scope=None, *, expected=None):
    """Return no evidence for incomplete checks, including operational failures."""
    if (
        row.get("category", "scored") != "scored"
        or row.get("status") in {"grader_error", "scorer_error", "call_failure", "infra_error"}
        or row.get("attempted") is False
        or "metric_error" in row
    ):
        return []
    scope = scope or {}
    rule = scope.get("success") or row.get("success")
    samples = row.get("metric_samples")
    try:
        if samples is None:
            if row.get("passed") is not None:
                return [scalar(row["passed"])]
            if row.get("sample_metrics") is not None and rule:
                return [success_value(rule, item) for item in row["sample_metrics"]]
            if rule:
                return [success_value(rule, row.get("metrics", {}))]
            return [scalar(value) for value in row.get("samples", [row.get("reward")])]
        if expected is not None and (type(expected) is not int or len(samples) != expected):
            return []
        if not samples or any(sample["status"] != "scored" for sample in samples):
            return []
        first = samples[0]["metrics"]
        primary = scope.get("primary", "reward" if "reward" in first else "score")
        values = []
        for sample in samples:
            metrics = sample["metrics"]
            score = scalar(metrics[primary])
            values.append(success_value(rule, metrics) if rule else score)
        return values
    except (ValueError, TypeError, KeyError, AttributeError):
        return []
