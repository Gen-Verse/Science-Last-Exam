"""Project the same effective trial evidence into local and registry reports."""

from phai_eval.contracts.config.effective_config import make_effective, run_effective
from phai_eval.contracts.scoring.benchmark_metrics import resolve_success
from phai_eval.contracts.scoring.metric_contract import metric_scope
from phai_eval.metrics.aggregate import aggregate_scores
from phai_eval.metrics.metric_context import record_metric_contract
from phai_eval.metrics.metric_projection import project_metrics
from phai_eval.metrics.metric_reducers import report_metrics
from phai_eval.metrics.receipt_policy import is_native
from phai_eval.metrics.scores import score_table
from phai_eval.metrics.stream_speed import summarize_run_stream
from phai_eval.metrics.tokens import token_totals


def _native_score(row, task, contract):
    scope = metric_scope(contract, task["subset"])
    slots = {task["task_id"]: {s["sample_index"]: s for s in row.get("metric_samples", [])}}
    return report_metrics(scope, [task], slots)[scope["primary"]]["value"]


def local_report(config, receipts, contract, origin, tasks, *, headline=None, relays=None):
    contexts = {task["task_id"]: task for task in tasks}
    for receipt in receipts:
        task = contexts.get(receipt.get("benchmark_task_id", receipt["task_id"]))
        if task:
            for key in ("subset", "groups", "counts"):
                receipt.setdefault(key, task[key])
    records = [r["effective_config"] for r in receipts if r.get("effective_config")]
    effective = run_effective(records) if records else make_effective(config)
    detail = {"results": receipts, "model_relays": relays or {}}
    declaration = contract or config["benchmark"].get("metrics")
    success = resolve_success(declaration)
    if success:
        declaration = {**declaration, "success": success}
    scores = score_table(detail, include_samples=True, metrics=declaration, headline=headline)
    rows = scores["tasks"]
    if contract:
        record_metric_contract(effective, contract, origin, tasks)
        metrics = project_metrics(contract, tasks, rows)
    else:
        metrics = aggregate_scores(rows, success=success, headline=headline)
        metrics.update(scores)
    results = []
    for receipt, row in zip(receipts, rows, strict=True):
        score = row["reward"]
        status = str(row["category"])
        if is_native(receipt):
            status = receipt["native_status"]
            if contract:
                score = _native_score(row, contexts[row["task_id"]], contract)
        elif status in {"platform_failure", "environment_failure", "unscored"}:
            status = "infra_error"
        result = {**receipt, **row, "score": score, "status": status}
        if "success" in receipt:
            # Harbor success describes execution, independently of the pass rule.
            result["success"] = receipt["success"]
        results.append(result)
    valid = [r["score"] for r in results if r["status"] == "scored" and r["score"] is not None]
    mean = sum(valid) / len(valid) if valid else None
    metrics.update(mean_score=mean, scored=len(valid))
    overall = metrics["overall"]
    heads = overall.get("headline")
    if heads is None:
        heads = [{"name": "reward", "value": overall["mean@k"].get("1")}]
        if overall["pass@k"]:
            heads.append({"name": "pass_rate", "value": overall["pass@k"]["1"]})
    document = {
        "results": results,
        "scores": scores,
        "metrics": metrics,
        "headline": heads,
        "effective_config": effective,
        "tokens": token_totals(detail),
        "stream": summarize_run_stream(detail, rows),
    }
    if contract and not metrics["complete"]:
        document["error"] = metrics.get("unavailable_reason", "incomplete metrics")
    return document
