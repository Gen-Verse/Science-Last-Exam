"""Pure effective-selection → samples → eligibility → declared reductions."""

from collections import Counter

from phai_eval.contracts.base.layout import TERMINAL
from phai_eval.contracts.scoring.metric_contract import (
    captured_contract,
    metric_hash,
    metric_scope,
    validate_contract,
)
from phai_eval.metrics.grader_errors import harbor_metrics
from phai_eval.metrics.metric_context import run_metric_capture
from phai_eval.metrics.metric_reducers import (
    headline_curves,
    reduce_headline,
    report_metrics,
    scope_curves,
    success_text,
)
from phai_eval.metrics.receipt_policy import assess, is_native
from phai_eval.sdk.receipt_samples import harbor_sample, normalize_samples
from phai_eval.sdk.rewards import scalar
from phai_eval.sdk.sample_schema import check_samples


def _select(rows):
    current = {}
    for row in rows:
        if not row.get("is_effective", True):
            continue
        task = row.get("task_id")
        if task is None:
            raise ValueError("metric row requires task_id")
        old = current.get(task)
        if old is None or row.get("attempt", 1) >= old.get("attempt", 1):
            current[task] = row
    return current.values()


def _metric_samples(row, contract, scope):
    samples = row.get("metric_samples")
    if samples is None:
        samples = normalize_samples(
            row,
            schema_version=2
            if row.get("samples") and isinstance(row["samples"][0], dict)
            else row.get("result_schema_version", 1),
            primary=scope["primary"],
        )
    # A native bundle can retain healthy siblings when another trial failed.
    if is_native(row) or ("result" not in row and ("samples" in row or "attempted" in row)):
        return samples
    category = row.get("category")
    if "result" in row and category in (None, "scored"):
        category = assess(row, metrics=harbor_metrics(row, contract, scope)).category
    return [harbor_sample(sample, category) for sample in samples]


def _slots(contract, tasks, rows):
    membership = {task["task_id"]: task for task in tasks}
    if len(membership) != len(tasks):
        raise ValueError("duplicate selected task")
    slots = {task: {} for task in membership}
    for task in tasks:
        count = task.get("expected_samples")
        if type(count) is not int or count <= 0:
            raise ValueError("expected_samples must be a positive integer")
        if metric_scope(contract, task.get("subset")) is None:
            raise ValueError(f"{task['task_id']}: no matching declared scope")
    for row in _select(rows):
        if row.get("metric_error"):
            raise ValueError(f"{row['task_id']}: {row['metric_error']}")
        task_id = row.get("benchmark_task_id", row["task_id"])
        if task_id not in membership:
            raise ValueError(f"unknown selected task {task_id}")
        task = membership[task_id]
        for key in ("subset", "groups", "counts"):
            if key in row and row[key] != task.get(key, None if key == "subset" else {}):
                raise ValueError(f"{task_id}: conflicting frozen {key}")
        scope = metric_scope(contract, task.get("subset"))
        normalized = _metric_samples(row, contract, scope)
        check_samples(normalized, task["expected_samples"])
        for sample in normalized:
            index = sample["sample_index"]
            if "selected_samples" in task and index not in task["selected_samples"]:
                raise ValueError(f"{task_id}/{index}: sample outside frozen selection")
            if index in slots[task_id]:
                raise ValueError(f"{task_id}/{index}: duplicate effective sample")
            slots[task_id][index] = sample
    return slots


def _coverage(tasks, slots, partial):
    expected = sum(
        len(t.get("selected_samples", range(1, t["expected_samples"] + 1))) for t in tasks
    )
    observed = [sample for t in tasks for sample in slots[t["task_id"]].values()]
    scored = sum(s["status"] == "scored" for s in observed)
    missing = expected - len(observed)
    return {
        "expected_tasks": len(tasks),
        "observed_tasks": sum(bool(slots[t["task_id"]]) for t in tasks),
        "scored_tasks": sum(
            any(s["status"] == "scored" for s in slots[t["task_id"]].values()) for t in tasks
        ),
        "expected_samples": expected,
        "observed_samples": len(observed),
        "scored_samples": scored,
        "pending_samples": missing if partial else 0,
        "unscored_samples": len(observed) - scored + (0 if partial else missing),
        "outcomes": dict(Counter(s["execution_outcome"] for s in observed)),
    }


def _eligible(scope, tasks, slots, partial):
    entries, errors = {}, []
    zeroed = excluded = 0
    for task in tasks:
        task_id = task["task_id"]
        values = []
        for index in task.get("selected_samples", range(1, task["expected_samples"] + 1)):
            sample = slots[task_id].get(index)
            if sample is None:
                if partial:
                    continue
                sample = {"status": "unscored", "metrics": {}, "execution_outcome": "unknown"}
            scored = sample["status"] == "scored"
            zero = (
                (scored or not partial) and sample["execution_outcome"] in scope["zero_on"]
            ) or (not partial and scope["denominator"] == "all_tasks" and not scored)
            if not scored and not zero:
                excluded += 1
                continue
            score = None
            if scored:
                try:
                    score = scalar(sample["metrics"].get(scope["primary"]))
                    if scope["score_type"] == "binary" and score not in (0, 1):
                        raise ValueError("binary primary must be 0 or 1")
                except ValueError as error:
                    errors.append(f"{task_id}/{index}: {error}")
            zeroed += zero
            values.append(
                {
                    "score": 0 if zero else score,
                    "zero": zero,
                    "scored": scored,
                    "metrics": sample["metrics"],
                    "ref": f"{task_id}/{index}",
                }
            )
        entries[task_id] = values
    return entries, errors, zeroed, excluded


def _scope(scope, tasks, slots, contract, partial):
    coverage = _coverage(tasks, slots, partial)
    entries, errors, zeroed, excluded = _eligible(scope, tasks, slots, partial)
    complete = (
        bool(tasks)
        and coverage["scored_samples"] == coverage["expected_samples"]
        and not partial
        and not errors
    )
    result = {
        "tasks": len(tasks),
        "scored_tasks": coverage["scored_tasks"],
        "scored_samples": coverage["scored_samples"],
        "unscored_tasks": len(tasks) - coverage["scored_tasks"],
        "coverage": coverage,
        "complete": complete,
        "headline": [],
        "report": report_metrics(scope, tasks, slots),
    }
    result.update(scope_curves(scope, entries, contract["ks"], errors))
    for index, head in enumerate(scope["headline"]):
        item = {
            **head,
            "primary": index == 0,
            "metric_schema_version": 1,
            "source_metric": scope["primary"],
            "value_source": head.get("value"),
            "denominator_policy": scope["denominator"],
            "success_definition": success_text(scope.get("success")),
            "coverage": coverage,
            "zeroed_samples": zeroed,
            "excluded_samples": excluded,
            "partial": partial,
            "complete": complete,
            "metric_hash": metric_hash(contract),
            "value_basis": "observed_scored_only" if partial else scope["denominator"],
            "unit": "percent"
            if head["kind"] == "pooled_ratio"
            or head.get("value") == "success"
            or scope["score_type"] == "binary"
            else "score",
        }
        if head["kind"] == "pooled_ratio":
            item.update(numerator_key=head["numerator"], denominator_key=head["denominator"])
        if "subset" in scope:
            item["subset"] = scope["subset"]
        try:
            if errors:
                raise ValueError("; ".join(errors))
            item.update(reduce_headline(head, scope, tasks, entries))
            if head["kind"] == "group_mean":
                for group in dict.fromkeys(t["groups"][head["group_by"]] for t in tasks):
                    group_tasks = [t for t in tasks if t["groups"][head["group_by"]] == group]
                    detail = item["groups"].setdefault(
                        group,
                        {
                            "value": None,
                            "tasks": 0,
                            "samples": 0,
                            "expected_tasks": len(group_tasks),
                        },
                    )
                    detail["coverage"] = _coverage(group_tasks, slots, partial)
            item["curves"] = headline_curves(head, scope, tasks, entries, contract["ks"], errors)
            if item["value"] is None:
                item["unavailable_reason"] = "no eligible samples"
        except (ValueError, OverflowError) as error:
            item.update(value=None, complete=False, unavailable_reason=str(error))
        result["headline"].append(item)
    result["complete"] = complete and all(item["value"] is not None for item in result["headline"])
    return result


def project_metrics(contract, tasks, rows, *, partial=False):
    """Project one frozen selection; no package code, mutable recipes or I/O."""
    contract = validate_contract(contract)
    tasks = list(tasks)
    try:
        slots = _slots(contract, tasks, rows)
    except (ValueError, KeyError, TypeError) as error:
        return {
            "metric_schema_version": 1,
            "metric_hash": metric_hash(contract),
            "headline_declared": True,
            "partial": partial,
            "complete": False,
            "unavailable_reason": str(error),
            "overall": {
                "headline": [
                    {
                        "name": "unavailable",
                        "kind": "task_mean",
                        "primary": True,
                        "metric_schema_version": 1,
                        "value": None,
                        "unavailable_reason": str(error),
                    }
                ]
            },
            "subsets": {},
        }
    default = next((s for s in contract["scopes"] if "subset" not in s), None)
    exact = {s["subset"]: s for s in contract["scopes"] if "subset" in s}
    subsets = {}
    for subset in dict.fromkeys(t.get("subset") for t in tasks if t.get("subset") is not None):
        scope = exact.get(subset, default)
        if scope is None:
            raise ValueError(f"no metric scope for subset {subset}")
        subsets[subset] = _scope(
            scope, [t for t in tasks if t.get("subset") == subset], slots, contract, partial
        )
    if default:
        overall = _scope(default, tasks, slots, contract, partial)
    else:
        overall = {
            "headline": [s["headline"][0] for s in subsets.values()],
            "coverage": _coverage(tasks, slots, partial),
        }
    return {
        "metric_schema_version": 1,
        "metric_hash": metric_hash(contract),
        "headline_declared": True,
        "partial": partial,
        "complete": bool(tasks)
        and all(s.get("complete", False) for s in ([overall] if default else subsets.values())),
        "overall": overall,
        "subsets": subsets,
        "unassigned": None,
    }


def project_run_metrics(run):
    """Use only the Run's immutable capture, never a current declaration."""
    effective = run_metric_capture(run)
    if effective is None:
        return None
    return project_metrics(
        captured_contract(effective),
        effective.get("metric_tasks", []),
        [
            *run.get("detail", {}).get("metric_results", []),
            *run.get("detail", {}).get("results", []),
        ],
        partial=run["state"] not in TERMINAL,
    )


def project_metric_reward(aggregate):
    """Map the frozen primary metric's overall report to progress/v1 reward.

    Report values already encode task weighting and scored-only diagnostics.
    Missing overall reports cannot be synthesized from subset scopes, whose
    primary metrics and success definitions may differ.
    """
    overall = aggregate["overall"]
    primary = next(
        (item.get("source_metric") for item in overall["headline"] if item.get("primary")),
        None,
    )
    report = overall.get("report", {}).get(primary)
    if report is None:
        return {
            "metric": primary,
            "unavailable_reason": aggregate.get("unavailable_reason")
            or "no overall report for the reward metric",
        }
    reward = {
        "scored": report["samples"],
        "mean": report["value"],
        "denominator": report["denominator_policy"],
        "metric": primary,
    }
    if "unavailable_reason" in report:
        reward["unavailable_reason"] = report["unavailable_reason"]
    return reward
