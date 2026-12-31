"""Pure-stdlib Harbor ATIF-v1.6 trajectory writer shared by CLI harnesses."""

from __future__ import annotations

from pathlib import Path

from phai_eval.sdk.atomic import atomic_json

ATIF_SCHEMA_VERSION = "ATIF-v1.6"


def _step_metrics(metrics):
    if not isinstance(metrics, dict):
        return None
    out = {}
    for key in ("prompt_tokens", "completion_tokens", "cached_tokens"):
        value = metrics.get(key)
        if type(value) is int and value >= 0:
            out[key] = value
    if metrics.get("extra"):
        out["extra"] = dict(metrics["extra"])
    # Billing belongs to the platform catalog, never a CLI self-estimate.
    out["cost_usd"] = None
    return out if len(out) > 1 else None


def _normalize_step(index: int, raw: dict) -> dict:
    source = raw.get("source", "agent")
    if source not in {"system", "user", "agent"}:
        source = "agent"
    step = {
        "step_id": index,
        "source": source,
        "message": raw.get("message") if isinstance(raw.get("message"), str) else "",
    }
    if isinstance(raw.get("timestamp"), str) and raw["timestamp"]:
        step["timestamp"] = raw["timestamp"]
    if source == "agent":
        _apply_agent_fields(step, raw)
    if isinstance(raw.get("extra"), dict) and raw["extra"]:
        step["extra"] = raw["extra"]
    return step


def _apply_agent_fields(step: dict, raw: dict) -> None:
    for key in ("model_name", "reasoning_content"):
        value = raw.get(key)
        if isinstance(value, str) and value:
            step[key] = value
    effort = raw.get("reasoning_effort")
    if isinstance(effort, (str, float, int)) and not isinstance(effort, bool):
        step["reasoning_effort"] = effort
    if isinstance(raw.get("tool_calls"), list) and raw["tool_calls"]:
        step["tool_calls"] = raw["tool_calls"]
    if isinstance(raw.get("observation"), dict) and raw["observation"].get("results"):
        step["observation"] = raw["observation"]
    metrics = _step_metrics(raw.get("metrics"))
    if metrics is not None:
        step["metrics"] = metrics


def _final_metrics_summary(step_count: int, final_metrics: dict | None) -> dict:
    summary = {"total_steps": step_count, "total_cost_usd": None}
    if not isinstance(final_metrics, dict):
        return summary
    for key in ("total_prompt_tokens", "total_completion_tokens", "total_cached_tokens"):
        value = final_metrics.get(key)
        if type(value) is int and value >= 0:
            summary[key] = value
    if isinstance(final_metrics.get("extra"), dict) and final_metrics["extra"]:
        summary["extra"] = dict(final_metrics["extra"])
    return summary


def build_atif_trajectory(
    *,
    session_id: str,
    agent_name: str,
    agent_version: str,
    model_name: str | None,
    steps: list[dict],
    final_metrics: dict | None = None,
    extra: dict | None = None,
) -> dict:
    """Build a schema-valid ATIF-v1.6 trajectory dict without third-party imports."""
    normalized_steps = [_normalize_step(index, raw) for index, raw in enumerate(steps, 1)]
    if not normalized_steps:
        normalized_steps.append({"step_id": 1, "source": "agent", "message": ""})

    agent = {"name": agent_name, "version": agent_version}
    if model_name:
        agent["model_name"] = model_name

    document = {
        "schema_version": ATIF_SCHEMA_VERSION,
        "session_id": session_id,
        "agent": agent,
        "steps": normalized_steps,
        "final_metrics": _final_metrics_summary(len(normalized_steps), final_metrics),
    }
    if isinstance(extra, dict) and extra:
        document["extra"] = extra
    return document


def write_atif_trajectory(path: Path | str, document: dict) -> Path:
    """Atomically write an ATIF trajectory JSON document."""
    target = Path(path)
    atomic_json(target, document)
    return target
