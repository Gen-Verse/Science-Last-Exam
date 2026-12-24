"""Declared reducers, diagnostics and repeat estimators on eligible samples."""

from collections import Counter, defaultdict
from math import comb, fsum
from operator import eq, ge, gt, le, lt

from phai_eval.sdk.rewards import scalar


def success_value(rule, metrics):
    if "all_of" in rule:
        # Evaluate every operand, even when an earlier comparison is false.
        values = [success_value(child, metrics) for child in rule["all_of"]]
        return int(all(values))
    value = scalar(metrics.get(rule["metric"]))
    return int(
        {"==": eq, ">=": ge, ">": gt, "<=": le, "<": lt}[rule["op"]](value, rule["threshold"])
    )


def success_text(rule):
    if rule is None:
        return None
    if "all_of" in rule:
        return " and ".join(success_text(child) for child in rule["all_of"])
    return f"{rule['metric']} {rule['op']} {rule['threshold']:g}"


def _mean(values):
    return fsum(value / len(values) for value in values) if values else None


def _success(entry, rule):
    if entry["scored"]:
        value = success_value(rule, entry["metrics"])
    else:
        value = 0
    return 0 if entry["zero"] else value


def reduce_headline(head, scope, tasks, entries):
    if head["kind"] == "pooled_ratio":
        return _pool(head, tasks, entries)
    task_values = {}
    for task in tasks:
        values = []
        for entry in entries[task["task_id"]]:
            try:
                values.append(
                    _success(entry, scope["success"])
                    if head["value"] == "success"
                    else entry["score"]
                )
            except ValueError as error:
                raise ValueError(f"{entry['ref']}: {error}") from error
        if values:
            task_values[task["task_id"]] = _mean(values)
    if head["kind"] == "task_mean":
        contributions = list(task_values.values())
        return {
            "value": _mean(contributions),
            "contribution_sum": fsum(contributions),
            "contribution_count": len(contributions),
        }
    groups = defaultdict(list)
    all_groups = set()
    for task in tasks:
        group = task.get("groups", {}).get(head["group_by"])
        if not isinstance(group, str) or not group:
            raise ValueError(f"{task['task_id']}: missing group {head['group_by']}")
        all_groups.add(group)
        if task["task_id"] in task_values:
            groups[group].append(task)
    detail = {
        g: {
            "value": _mean([task_values[t["task_id"]] for t in ts]),
            "tasks": len(ts),
            "samples": sum(len(entries[t["task_id"]]) for t in ts),
            "expected_tasks": sum(t.get("groups", {}).get(head["group_by"]) == g for t in tasks),
        }
        for g, ts in groups.items()
    }
    return {
        "value": _mean([v["value"] for v in detail.values()]),
        "groups": detail,
        "missing_groups": len(all_groups - groups.keys()),
    }


def scope_curves(scope, entries, ks, errors):
    healthy = [values for values in entries.values() if values]
    distribution = dict(sorted(Counter(str(len(v)) for v in entries.values()).items()))
    eligible_ks = [k for k in ks if healthy and k <= min(map(len, healthy))]
    result = {
        "k": eligible_ks,
        "n_distribution": distribution,
        "mean@k": {},
        "pass@k": None,
        "pass^k": None,
        "success_definition": success_text(scope.get("success")),
        "pass_unavailable_reason": "no success definition" if not scope.get("success") else None,
    }
    if errors:
        result.update(k=[], pass_unavailable_reason="; ".join(errors))
        return result
    mean = _mean([_mean([entry["score"] for entry in values]) for values in healthy])
    result["mean@k"] = {str(k): mean for k in eligible_ks}
    if not scope.get("success"):
        return result
    try:
        counts = [
            (len(values), sum(_success(entry, scope["success"]) for entry in values))
            for values in healthy
        ]
    except ValueError as error:
        result["pass_unavailable_reason"] = str(error)
        return result
    result["pass@k"] = {
        str(k): _mean([1 - comb(n - c, k) / comb(n, k) for n, c in counts]) for k in eligible_ks
    }
    result["pass^k"] = {
        str(k): _mean([comb(c, k) / comb(n, k) for n, c in counts]) for k in eligible_ks
    }
    return result


def report_metrics(scope, tasks, slots):
    result = {}
    for key in scope["report"]:
        task_means, count, missing, error = [], 0, 0, None
        for task in tasks:
            values = []
            for sample in slots[task["task_id"]].values():
                if sample["status"] != "scored":
                    continue
                if key not in sample["metrics"]:
                    missing += 1
                    continue
                try:
                    values.append(scalar(sample["metrics"][key]))
                except ValueError as exc:
                    error = f"{task['task_id']}/{sample['sample_index']}: {exc}"
            count += len(values)
            if values:
                task_means.append(_mean(values))
        result[key] = {
            "value": None if error else _mean(task_means),
            "tasks": len(task_means),
            "samples": count,
            "missing_samples": missing,
            "diagnostic": True,
            "denominator_policy": "scored_only",
        }
        if error:
            result[key]["unavailable_reason"] = error
    return result


def headline_curves(head, scope, tasks, entries, ks, errors):
    curves = scope_curves(scope, entries, ks, errors)
    curves["weighting"] = "group_mean" if head["kind"] == "group_mean" else "task_mean"
    if head["kind"] != "group_mean":
        return curves
    groups = defaultdict(dict)
    for task in tasks:
        if entries[task["task_id"]]:
            groups[task["groups"][head["group_by"]]][task["task_id"]] = entries[task["task_id"]]
    grouped = [scope_curves(scope, values, curves["k"], errors) for values in groups.values()]
    for key in ("mean@k", "pass@k", "pass^k"):
        if curves[key] is not None:
            curves[key] = {
                str(k): _mean([group[key][str(k)] for group in grouped]) for k in curves["k"]
            }
    return curves


def _pool(head, tasks, entries):
    numerators, denominators, scored_denominators = [], [], []
    for task in tasks:
        static_key = head.get("denominator_task_field")
        static = scalar(task.get("counts", {}).get(static_key)) if static_key else None
        if static is not None and static <= 0:
            raise ValueError(f"{task['task_id']}: static denominator must be positive")
        for entry in entries[task["task_id"]]:
            if entry["scored"]:
                try:
                    a = scalar(entry["metrics"].get(head["numerator"]))
                    b = scalar(entry["metrics"].get(head["denominator"]))
                except ValueError as error:
                    raise ValueError(f"{entry['ref']}: {error}") from error
                if not 0 <= a <= b or b <= 0 or (static is not None and b != static):
                    raise ValueError(f"{entry['ref']}: invalid pooled counts")
                scored_denominators.append(b)
            else:
                a, b = 0, static
            if b is None:
                raise ValueError(f"{entry['ref']}: missing static denominator")
            numerators.append(0 if entry["zero"] else a)
            denominators.append(b)
    a, b = fsum(numerators), fsum(denominators)
    expected = (
        fsum(
            scalar(t.get("counts", {}).get(head["denominator_task_field"]))
            * len(t.get("selected_samples", range(1, t["expected_samples"] + 1)))
            for t in tasks
        )
        if head.get("denominator_task_field")
        else None
    )
    return {
        "value": a / b if b else None,
        "numerator": a,
        "denominator": b,
        "opportunity_coverage": {"scored": fsum(scored_denominators), "expected": expected},
    }
