"""Independent, scored-only task estimators; no I/O or upstream metric reuse."""

from collections import Counter, defaultdict
from math import comb, isfinite
from operator import eq, ge, gt, le, lt

from phai_eval.contracts.packages.harbor_samples import sample_metadata
from phai_eval.metrics.headline import project_headline
from phai_eval.sdk.constants import INFRA_FAILURE_CATEGORIES


def _scored(value):
    return isinstance(value, int | float) and not isinstance(value, bool) and isfinite(value)


def _ks(n):
    k, values = 1, []
    while k <= n:
        values.append(k)
        k *= 2
    if n and values[-1] != n:
        values.append(n)
    return values


def _estimates(entries, cache, success):
    tasks = [rewards for rewards, _ in entries]
    distribution = Counter(len(rewards) for rewards in tasks)
    healthy = [rewards for rewards in tasks if rewards]
    binary = all(reward in (0, 1) for rewards in healthy for reward in rewards)
    ks = _ks(min(map(len, healthy))) if healthy else []
    mean = (
        sum(sum(rewards) / len(rewards) for rewards in healthy) / len(healthy) if healthy else None
    )
    definition = "reward == 1" if binary and healthy else None
    reason = "non-binary reward" if not binary else ("no scored samples" if not healthy else None)
    candidates = healthy
    if success is not None:
        metric = success["metric"]
        threshold = success["threshold"]
        definition = f"{metric} {success['op']} {threshold}"
        compare = {"==": eq, ">=": ge, ">": gt, "<=": le, "<": lt}[success["op"]]
        available = any(_scored(value) for _, values in entries for value in values)
        reason = (
            f"metric {metric} not reported"
            if healthy and not available
            else "no scored samples"
            if not healthy
            else None
        )
        binary = reason is None
        candidates = [
            [int(_scored(value) and compare(value, threshold)) for value in values]
            for rewards, values in entries
            if rewards
        ]
    histogram = Counter((len(values), values.count(1)) for values in candidates)
    passed, consistent = {}, {}
    if binary:
        for k in ks:
            any_sum = all_sum = 0.0
            for (n, c), count in histogram.items():
                key = n, c, k
                if key not in cache:
                    denominator = comb(n, k)
                    cache[key] = (
                        (denominator - comb(n - c, k)) / denominator,
                        comb(c, k) / denominator,
                    )
                any_value, all_value = cache[key]
                any_sum += count * any_value
                all_sum += count * all_value
            passed[str(k)] = any_sum / len(healthy)
            consistent[str(k)] = all_sum / len(healthy)
    return {
        "tasks": len(tasks),
        "scored_tasks": len(healthy),
        "unscored_tasks": len(tasks) - len(healthy),
        "scored_samples": sum(len(rewards) for rewards in healthy),
        "n_distribution": {str(n): count for n, count in sorted(distribution.items())},
        "k": ks,
        "success_definition": definition,
        "pass_unavailable_reason": reason,
        "mean@k": {str(k): mean for k in ks},
        "pass@k": passed if binary and healthy else None,
        "pass^k": consistent if binary and healthy else None,
    }


def _latest_rows(rows):
    """The effective row per task: ``attempt`` is retry order, not multiplicity."""
    current = {}
    for row in rows:
        task = row.get("task_id")
        if task is None or not row.get("is_effective", True):
            continue
        previous = current.get(task)
        if previous is None or row.get("attempt", 1) >= previous.get("attempt", 1):
            current[task] = row
    return current


def rollout_aggregate(rows, *, partial=False):
    """What a sampling Run produced: complete trajectories over trials (ADR 0060).

    A rollout Run runs no verifier, so there is no score to average and no
    headline to project. ``complete`` counts the trials classified ``sampled``
    whose capture the relay finished; a trial stopped by an infrastructure
    failure stays in the denominator, because the Run attempted it and got no
    usable trajectory. ``rate`` is None for an empty Run rather than zero.
    """
    current = _latest_rows(rows)
    complete = sum(bool(row.get("sampled")) for row in current.values())
    total = len(current)
    return {
        "partial": partial,
        "mode": "rollout",
        "trajectory_yield": {
            "complete": complete,
            "total": total,
            "rate": complete / total if total else None,
        },
    }


def aggregate_scores(rows, *, partial=False, success=None, headline=None):
    """Aggregate current score rows, equally weighting tasks within each scope.

    Rows may carry a ``samples`` reward sequence for packages that bundle
    candidates in one receipt, and ``subset``. Otherwise reward is one sample.
    ``attempt`` is retry order, never sample multiplicity: retain only the latest
    row per execution task. Explicit Harbor samples then group by original task.
    ``is_effective=False`` explicitly excludes historical evidence.
    No threshold is guessed for non-binary rewards. k eligibility excludes tasks
    with zero scored samples, which remain visible in the n distribution/counts.

    Work is linear in rows plus visible samples for bounded n<=1024: geometric
    k values have total k O(n); integer combinations never overflow as floats.
    Identical (n,c,k) calculations are shared between overall and subset scopes.
    """
    current = _latest_rows(rows)
    per_task = any("passed" in row and row.get("success") != success for row in current.values())
    if per_task:
        success = {"metric": "passed", "op": "==", "threshold": 1}
    metric = success["metric"] if success is not None else "reward"

    def metric_value(row):
        if per_task:
            return row.get("passed")
        if metric in row.get("metrics", {}):
            return row["metrics"][metric]
        return row.get("reward") if metric == "reward" else None

    tasks, subsets, unscored = [], defaultdict(list), Counter()
    not_started = Counter()
    infra_failed, attempted, scored_results = Counter(), Counter(), Counter()
    grouped = {}
    for task, row in current.items():
        metadata = sample_metadata(row)
        # Namespace explicit samples separately: legacy IDs are never decoded.
        key = ("harbor", metadata["benchmark_task_id"]) if metadata else ("legacy", task)
        grouped.setdefault(key, []).append(row)
    for group in grouped.values():
        row = group[0]
        if sample_metadata(row):
            # Each Harbor execution is one sample. An unscored sibling cannot
            # discard other samples that reached the verifier successfully.
            samples = [sample.get("reward") for sample in group]
            rewards = [float(value) for value in samples if _scored(value)]
            values = [metric_value(sample) for sample in group if _scored(sample.get("reward"))]
        else:
            # Native package-level failure excludes the whole bundled task.
            samples = row.get("samples", [row.get("reward")])
            rewards = (
                [float(value) for value in samples if _scored(value)]
                if (_scored(row.get("reward")))
                else []
            )
            sample_metrics = row.get("sample_metrics")
            if not rewards:
                values = []
            elif sample_metrics is not None:
                values = [
                    sample_metrics[i].get(metric)
                    for i, value in enumerate(samples)
                    if _scored(value)
                ]
            elif metric == "reward" and "samples" in row:
                values = [value for value in samples if _scored(value)]
            else:
                values = [metric_value(row)] * len(rewards)
        subset = row.get("subset")
        tasks.append((rewards, values))
        subsets[subset].append((rewards, values))
        unscored[subset] += len(samples) - len(rewards)
        for sample in group:
            infra_failed[subset] += sample.get("category") in INFRA_FAILURE_CATEGORIES
            attempted[subset] += sample.get("attempted", True)
            scored_results[subset] += _scored(sample.get("reward"))
        not_started[subset] += any(sample.get("agent_did_not_start") for sample in group)
    cache = {}
    overall = _estimates(tasks, cache, success)
    overall["unscored_samples"] = sum(unscored.values())
    overall["agent_did_not_start"] = sum(not_started.values())
    overall.update(
        infra_failed_samples=sum(infra_failed.values()),
        attempted_samples=sum(attempted.values()),
        scored_results=sum(scored_results.values()),
    )
    breakdown = {}
    # Null subset is represented separately, so a real subset named
    # "unassigned" can never collide with absent domain metadata.
    unassigned = None
    for subset, group in subsets.items():
        value = _estimates(group, cache, success)
        value["unscored_samples"] = unscored[subset]
        value["agent_did_not_start"] = not_started[subset]
        value["infra_failed_samples"] = infra_failed[subset]
        value["attempted_samples"] = attempted[subset]
        value["scored_results"] = scored_results[subset]
        if subset is None:
            unassigned = value
        else:
            breakdown[subset] = value
    return project_headline(
        {"partial": partial, "overall": overall, "subsets": breakdown, "unassigned": unassigned},
        current.values(),
        headline,
    )


def add_section(aggregate, section):
    """Add an aggregate section; warnings from all sections accumulate instead of replacing."""
    if "warnings" in section:
        aggregate["warnings"] = [*aggregate.get("warnings", []), *section["warnings"]]
    aggregate.update({key: value for key, value in section.items() if key != "warnings"})
    return aggregate
