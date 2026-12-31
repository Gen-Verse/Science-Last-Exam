"""Parse DSH headless --json NDJSON output into ATIF trajectories and failure summaries."""

from __future__ import annotations

import json

from phai_eval.sdk.atif import build_atif_trajectory


def _redact(text, secrets=()):
    for value in secrets:
        if value:
            text = text.replace(value, "[REDACTED]")
    return text


def parse_stream_jsonl(raw_text):
    """Parse DSH --json NDJSON lines, ignoring non-JSON diagnostic noise."""
    events = []
    for line in raw_text.split("\n"):
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            events.append(item)
    return events


def _normalize_arguments(raw_input):
    if isinstance(raw_input, dict):
        return raw_input
    if isinstance(raw_input, str):
        try:
            parsed = json.loads(raw_input)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
        return {"raw": raw_input}
    if raw_input is None:
        return {}
    return {"raw": raw_input}


def _parse_usage(usage):
    if not isinstance(usage, dict):
        return None
    inp = usage.get("inputTokens")
    out = usage.get("outputTokens")
    if type(inp) is not int or type(out) is not int:
        return None
    cached = usage.get("cacheReadTokens")
    reasoning = usage.get("reasoningTokens")
    return {
        "prompt_tokens": inp,
        "completion_tokens": out,
        "cached_tokens": cached if type(cached) is int else 0,
        "reasoning_tokens": reasoning if type(reasoning) is int else 0,
    }


def _flush_step(steps, model_name, thinking, texts, tool_calls, results, step_usage):
    if not (thinking or texts or tool_calls or results):
        return
    step = {
        "source": "agent",
        "model_name": model_name,
        "message": "".join(texts),
        "reasoning_content": "".join(thinking) or None,
    }
    if tool_calls:
        step["tool_calls"] = list(tool_calls)
    if results:
        step["observation"] = {"results": list(results)}
    if step_usage is not None:
        metrics = {
            "prompt_tokens": step_usage["prompt_tokens"],
            "completion_tokens": step_usage["completion_tokens"],
            "cached_tokens": step_usage["cached_tokens"],
        }
        if step_usage["reasoning_tokens"]:
            metrics["extra"] = {"reasoning_tokens": step_usage["reasoning_tokens"]}
        step["metrics"] = metrics
    steps.append(step)
    thinking.clear()
    texts.clear()
    tool_calls.clear()
    results.clear()


def _record_tool_result(event, pending_results):
    rendered = event.get("result")
    if not isinstance(rendered, str):
        rendered = "" if rendered is None else json.dumps(rendered, ensure_ascii=False)
    if event.get("status") == "error" and event.get("error") is not None and not rendered:
        rendered = json.dumps(event["error"], ensure_ascii=False)
    obs = {"content": rendered}
    if event.get("callId"):
        obs["source_call_id"] = str(event["callId"])
    pending_results.append(obs)


def _add_usage(totals, step_usage):
    totals["input_tokens"] += step_usage["prompt_tokens"]
    totals["output_tokens"] += step_usage["completion_tokens"]
    totals["cached_tokens"] += step_usage["cached_tokens"]
    totals["reasoning_tokens"] += step_usage["reasoning_tokens"]


def _apply_event(event, state, model_name):
    kind = event.get("type")
    if kind == "session":
        sid = event.get("sessionId")
        if isinstance(sid, str) and sid and not state["session_id"]:
            state["session_id"] = sid
    elif kind == "thinking":
        if isinstance(event.get("text"), str) and event["text"]:
            state["thinking"].append(event["text"])
    elif kind == "text":
        if isinstance(event.get("text"), str) and event["text"]:
            state["texts"].append(event["text"])
    elif kind == "tool_call":
        call_id = str(
            event.get("callId") or f"call_{len(state['steps'])}_{len(state['calls']) + 1}"
        )
        state["calls"].append(
            {
                "tool_call_id": call_id,
                "function_name": str(event.get("tool") or "tool"),
                "arguments": _normalize_arguments(event.get("input")),
            }
        )
    elif kind == "tool_result":
        _record_tool_result(event, state["results"])
    elif kind == "status" and event.get("phase") == "step_end":
        step_usage = _parse_usage(event.get("usage"))
        if step_usage is not None:
            _add_usage(state["totals"], step_usage)
            state["has_usage"] = True
        _flush_step(
            state["steps"],
            model_name,
            state["thinking"],
            state["texts"],
            state["calls"],
            state["results"],
            step_usage,
        )
    elif kind == "final":
        sid = event.get("sessionId")
        if isinstance(sid, str) and sid and not state["session_id"]:
            state["session_id"] = sid
        if isinstance(event.get("text"), str):
            state["final_text"] = event["text"]


def build_dsh_trajectory(raw_text, *, instruction, model_name, version, session_id=None):
    """Convert DSH headless --json NDJSON events into an ATIF-v1.6 trajectory + token counts."""
    events = parse_stream_jsonl(raw_text)
    state = {
        "steps": [{"source": "user", "message": instruction}],
        "totals": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
            "reasoning_tokens": 0,
        },
        "has_usage": False,
        "session_id": session_id,
        "final_text": "",
        "thinking": [],
        "texts": [],
        "calls": [],
        "results": [],
    }
    for event in events:
        _apply_event(event, state, model_name)

    _flush_step(
        state["steps"],
        model_name,
        state["thinking"],
        state["texts"],
        state["calls"],
        state["results"],
        None,
    )
    if len(state["steps"]) == 1 and state["final_text"]:
        state["steps"].append(
            {"source": "agent", "model_name": model_name, "message": state["final_text"]}
        )

    totals = state["totals"]
    final_metrics = None
    if state["has_usage"]:
        final_metrics = {
            "total_prompt_tokens": totals["input_tokens"],
            "total_completion_tokens": totals["output_tokens"],
            "total_cached_tokens": totals["cached_tokens"],
        }
        if totals["reasoning_tokens"]:
            final_metrics["extra"] = {"reasoning_tokens": totals["reasoning_tokens"]}

    trajectory = build_atif_trajectory(
        session_id=state["session_id"] or "dsh-cli-session",
        agent_name="dsh-cli",
        agent_version=version,
        model_name=model_name,
        steps=state["steps"],
        final_metrics=final_metrics,
        extra={"original_format": "dsh-headless-json", "event_count": len(events)},
    )
    return trajectory, (totals if state["has_usage"] else None)


def failed_stream_summary(stdout_text, status, stderr_text="", *, sensitive_values=()):
    events = parse_stream_jsonl(stdout_text)
    detail = ""
    for event in reversed(events):
        if event.get("type") == "final":
            reason = event.get("reason")
            if isinstance(reason, dict) and reason.get("kind") not in (None, "completed"):
                detail = json.dumps(reason, ensure_ascii=False)
                break
        if event.get("type") == "tool_result" and event.get("status") == "error":
            err = event.get("error") or event.get("result")
            if err:
                detail = err if isinstance(err, str) else json.dumps(err, ensure_ascii=False)
                break
    if not detail and stderr_text.strip():
        detail = stderr_text.strip().splitlines()[-1]
    if not detail:
        detail = "no diagnostic output was written"
    return _redact(f"DSH CLI exited with status {status}: {detail[:500]}", sensitive_values)
