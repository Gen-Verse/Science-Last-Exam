"""Per-task score rows: the reward and why a task ended, in the PRD §6 categories.

A Harbor receipt's `status` says whether the trial ran without an exception, not
whether the answer was right. A model that times out may still leave a state the
verifier scores 1, and a clean run may score 0. These rows put the reward and
the cause side by side so neither is read as the other.
"""

from math import isfinite
from urllib.parse import unquote

from phai_eval.contracts.config.run_modes import is_rollout
from phai_eval.contracts.packages.harbor_samples import sample_metadata
from phai_eval.contracts.packages.trial_status import agent_did_not_start, capture_complete
from phai_eval.contracts.scoring.headline import finite_number, validate_headline_evidence
from phai_eval.contracts.scoring.metric_contract import is_v1, metric_scope
from phai_eval.metrics.grader_errors import harbor_metrics
from phai_eval.metrics.metric_reducers import success_value
from phai_eval.metrics.receipt_policy import assess, is_native, number
from phai_eval.metrics.stream_speed import SLOW_STREAM_TIMEOUT, timeout_attribution
from phai_eval.sdk.constants import NATIVE_FAILURE_CATEGORIES, RETRYABLE, FailureCategory
from phai_eval.sdk.receipt_samples import normalize_samples
from phai_eval.sdk.rewards import verifier_rewards
from phai_eval.sdk.sample_schema import sample_failure


def _metric_keys(metrics):
    keys = metrics.get("report", ["reward"])
    if success := metrics.get("success"):
        keys = [*keys, success["metric"]]
    return dict.fromkeys(keys)


def _bundled_retryable(receipt, *, metrics, mode):
    """A bundled task can retain finite samples and still need recovery of its
    failed trials. Use the same classifier for each explicit terminal trial."""
    return any(
        assess(
            {**trial, "kind": receipt["kind"], "native_status": trial["status"]},
            metrics=metrics,
            mode=mode,
        ).category
        in RETRYABLE
        for trial in receipt.get("trials", [])
        if trial.get("status")
    )


def _stream_timeout_fields(receipt, retryable):
    """The measurement that attributed a timed-out task, for a plan and a card.

    ``retry_reason`` is what a retry plan prints in place of the bare category,
    so the operator reads ``slow_stream_timeout`` rather than ``call_failure``.
    """
    attribution = timeout_attribution(receipt)
    if attribution is None:
        return {}
    reason = attribution["reason"] == SLOW_STREAM_TIMEOUT and retryable
    return {
        "stream_timeout": attribution,
        **({"retry_reason": SLOW_STREAM_TIMEOUT} if reason else {}),
    }


def _record_metrics(row, receipt, metrics, scope, native, rollout):
    category = row["category"]
    if scope:
        row["attempt"] = receipt.get("attempt", 1)
        try:
            row["metric_samples"] = normalize_samples(
                receipt if native else {**receipt, "category": category},
                schema_version=receipt.get("result_schema_version", 1),
                primary=scope["primary"],
            )
            row["retryable"] |= any(
                NATIVE_FAILURE_CATEGORIES.get(sample_failure(sample)) in RETRYABLE
                for sample in row["metric_samples"]
            )
        except (ValueError, KeyError, TypeError) as error:
            row["metric_error"] = str(error)
        for key in ("subset", "groups", "counts"):
            if key in receipt:
                row[key] = receipt[key]
    if not native and (scope or "metadata" in receipt) and not rollout:
        values = verifier_rewards(receipt)
        row["metrics"] = dict(values)
        if rule := metrics.get("success"):
            if not scope:
                row["metadata"] = {
                    **(receipt.get("metadata") or {}),
                    "raw_metric": metrics["primary"],
                    "pass_metric": rule["metric"],
                    "pass_operator": rule["op"],
                    "pass_at": rule["threshold"],
                }
            row["success"] = rule
            row["passed"] = None
            if category == FailureCategory.SCORED:
                try:
                    row["passed"] = success_value(rule, values)
                except ValueError:
                    # Missing success operands do not erase an independent raw score.
                    pass
    elif metrics is not None and not scope:
        values = receipt if native else verifier_rewards(receipt)
        row["metrics"] = {
            key: value
            if category not in RETRYABLE and value is not None and isfinite(value)
            else None
            for key in _metric_keys(metrics)
            for value in [row["reward"] if native and key == "reward" else number(values.get(key))]
        }


def score_row(receipt, *, metrics=None, headline=None, mode=None):
    """Build every receipt format from the shared classification and retry policy.

    ``mode`` is the Run's declared purpose. A rollout Run carries no verifier, so
    its rows never report a reward; a trial that left a whole capture is marked
    ``sampled`` instead, which is what a sampling Run's yield counts (ADR 0060).
    """
    native = is_native(receipt)
    contract = metrics if is_v1(metrics) else None
    scope = None
    if contract:
        # Some historical receipts lack the subset retained by the frozen selection.
        scope = metric_scope(contract, receipt.get("subset")) or contract["scopes"][0]
    if not native:
        metrics = harbor_metrics(receipt, metrics, scope)
    category, cause, original_reward = assess(receipt, metrics=metrics, mode=mode)
    rollout = is_rollout({"mode": mode})
    reward = original_reward if category == FailureCategory.SCORED and not rollout else None
    exception = ((receipt.get("result") or {}).get("exception_info") or {}).get("exception_type")
    retryable = category in RETRYABLE or (
        native and _bundled_retryable(receipt, metrics=metrics, mode=mode)
    )
    row = {
        "task_id": receipt.get("task_id"),
        **sample_metadata(receipt),
        "reward": reward,
        "category": category,
        "agent_exception": (receipt.get("error") or {}).get("type") if native else exception,
        "retryable": retryable,
        "cause": cause,
        "role": cause.get("role"),
        **_stream_timeout_fields(receipt, retryable),
    }
    if rollout:
        # The Run's product is the trajectory, so the row reports whether this
        # trial left a whole capture instead of a reward.
        row["sampled"] = category == FailureCategory.SAMPLED and capture_complete(receipt)
    if receipt.get("classification_evidence"):
        row["classification_evidence"] = receipt["classification_evidence"]
    if native:
        row["attempted"] = receipt.get("failure_category") != "not_attempted"
    else:
        row["agent_did_not_start"] = agent_did_not_start(receipt)
    if original_reward is not None and reward is None:
        row["verifier_reward"] = original_reward
    if headline is not None:
        if receipt.get("subset") is not None:
            row["subset"] = receipt["subset"]
        row["headline_metrics"] = {}
        if category == FailureCategory.SCORED:
            try:
                row["headline_metrics"] = validate_headline_evidence(
                    receipt.get("native_metrics"), headline, receipt.get("subset")
                )
            except (ValueError, KeyError, TypeError):
                # Retained corrupt evidence remains unavailable during projection.
                pass
    _record_metrics(row, receipt, metrics, scope, native, rollout)
    if receipt.get("generation") is not None:
        row["generation"] = score_row(
            {**receipt["generation"], "task_id": receipt.get("task_id")},
            metrics=contract or metrics,
            mode=mode,
        )
        row["formal_stage"] = receipt.get("formal_stage")
    return row


def _sample_row(receipt, row, subset_names, prefix_scoped, metrics):
    """Expose only sample evidence already present in the decoded receipt."""
    row = {**row, "attempt": receipt.get("attempt", 1)}
    task_id = row["task_id"]
    # Math summary declares benchmark names; the task ID encodes that exact key.
    prefix = unquote(task_id.split(":", 1)[0]) if ":" in task_id else None
    if prefix in subset_names or prefix_scoped:
        row["subset"] = prefix
    if receipt.get("subset") is not None:
        row["subset"] = receipt["subset"]
    trials = receipt.get("trials")
    graded = (receipt.get("native_metrics") or {}).get("graded_list")
    if isinstance(trials, list) and trials:
        # This is tau2's trial index, distinct from scheduler/HTTP attempts.
        unique = {trial["trial"]: trial.get("reward") for trial in trials}
        if len(unique) != len(trials):
            raise ValueError("duplicate native sample trial")
        row["samples"] = list(unique.values())
        if metrics is not None:
            keys = _metric_keys(metrics)
            row["sample_metrics"] = [
                {key: number(trial.get(key)) for key in keys} for trial in trials
            ]
        if prefix is not None:
            row["subset"] = prefix
    elif isinstance(graded, list) and graded:
        if any(type(value) is not bool for value in graded):
            raise ValueError("native graded_list must contain candidate success booleans")
        row["samples"] = [int(value) for value in graded]
    return row


def score_table(detail, *, include_samples=False, metrics=None, headline=None, mode=None):
    """Rows for every task receipt (Harbor trial or math question) plus totals."""
    subset_names = (detail.get("native_metrics") or {}).get("benchmarks", {})
    command = (detail.get("native_harness") or {}).get("entry", {}).get("command", [])
    # Failed tau receipts omit trials, but their task IDs use the same domain
    # namespace as healthy siblings. Provenance also covers all-failed Runs.
    prefix_scoped = any(module in command for module in ("phai_tau2.run", "phai_math.run"))
    prefix_scoped |= any("trials" in r for r in detail.get("results", []))
    rows = []
    for receipt in detail.get("results", []):
        if receipt.get("task_id"):
            row = score_row(receipt, metrics=metrics, headline=headline, mode=mode)
            if include_samples and not is_v1(metrics):
                row = _sample_row(receipt, row, subset_names, prefix_scoped, metrics)
            if headline is not None:
                # Declared scopes use explicit metadata, never historical ID inference.
                row.pop("subset", None)
                if receipt.get("subset") is not None:
                    row["subset"] = receipt["subset"]
            rows.append(row)
    scored = [r["reward"] for r in rows if r["reward"] is not None]
    counts = {}
    for row in rows:
        counts[row["category"]] = counts.get(row["category"], 0) + 1
    table = {
        "tasks": rows,
        "scored": len(scored),
        "reward_sum": sum(scored),
        "categories": counts,
        "agent_did_not_start": sum(bool(row.get("agent_did_not_start")) for row in rows),
    }

    if metrics is not None and not is_v1(metrics):
        table["primary_metric"] = metrics.get("primary", "reward")
        table["metrics"] = {}
        for key in metrics.get("report", ["reward"]):
            values = [
                r["metrics"][key]
                for r in rows
                if r["category"] == "scored" and finite_number(r.get("metrics", {}).get(key))
            ]
            table["metrics"][key] = {
                "scored": len(values),
                "sum": sum(values),
                "mean": sum(values) / len(values) if values else None,
            }
    return table
