"""Parse Antigravity CLI stream-json output into ATIF trajectories and failure summaries."""

from __future__ import annotations

import json

from phai_eval.sdk.atif import build_atif_trajectory


def _redact(text, secrets=()):
    for value in secrets:
        if value:
            text = text.replace(value, "[REDACTED]")
    return text


def parse_stream_jsonl(raw_text):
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


def _step_usage(usage):
    if not isinstance(usage, dict):
        return None
    inp = usage.get("input_tokens")
    out = usage.get("output_tokens")
    thinking = usage.get("thinking_tokens") or 0
    cached = usage.get("cache_read_tokens") or 0
    if type(inp) is int and type(out) is int:
        return {
            "prompt_tokens": inp,
            "completion_tokens": out + (thinking if type(thinking) is int else 0),
            "cached_tokens": cached if type(cached) is int else 0,
        }
    return None


def _step_from_update(update, model_name, step_count, deltas):
    step_type = str(update.get("step_type") or update.get("type") or "")
    state = str(update.get("state") or "")
    step_idx = update.get("step_index")
    if isinstance(update.get("text_delta"), str) and step_idx is not None:
        deltas.setdefault(step_idx, []).append(update["text_delta"])
    if state == "ACTIVE" or step_type == "user_input":
        return None

    tool_info = update.get("tool_info") if isinstance(update.get("tool_info"), dict) else {}
    tool_name = tool_info.get("name") or update.get("tool_name") or update.get("tool")
    text = (
        "".join(deltas.pop(step_idx, ()))
        if step_idx in deltas
        else (update.get("response") or update.get("text") or update.get("content") or "")
    )
    thought = update.get("thinking") or update.get("thought") or ""
    metrics = _step_usage(update.get("usage"))

    if tool_name:
        args = tool_info.get("parameters") or update.get("args") or update.get("arguments") or {}
        if not isinstance(args, dict):
            args = {"raw": args}
        call_id = str(update.get("call_id") or step_idx or step_count)
        step = {
            "source": "agent",
            "model_name": model_name,
            "message": text if isinstance(text, str) else "",
            "reasoning_content": thought if isinstance(thought, str) and thought else None,
            "tool_calls": [
                {
                    "tool_call_id": call_id,
                    "function_name": str(tool_name),
                    "arguments": args,
                }
            ],
            "metrics": metrics,
        }
        output = tool_info.get("output")
        if output is None:
            output = (
                update.get("output") if update.get("output") is not None else update.get("result")
            )
        if output is not None:
            rendered = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
            step["observation"] = {"results": [{"source_call_id": call_id, "content": rendered}]}
        return step

    if (isinstance(text, str) and text) or (isinstance(thought, str) and thought):
        return {
            "source": "agent",
            "model_name": model_name,
            "message": text if isinstance(text, str) else "",
            "reasoning_content": thought if isinstance(thought, str) and thought else None,
            "metrics": metrics,
            "extra": {"step_type": step_type} if step_type else None,
        }
    return None


def _parse_result_usage(usage):
    if not isinstance(usage, dict):
        return None
    inp = usage.get("input_tokens")
    out = usage.get("output_tokens")
    thinking = usage.get("thinking_tokens") or 0
    cached = usage.get("cache_read_tokens") or 0
    if type(inp) is int and type(out) is int:
        return {
            "input_tokens": inp,
            "output_tokens": out + (thinking if type(thinking) is int else 0),
            "cached_tokens": cached if type(cached) is int else 0,
            "thinking_tokens": thinking if type(thinking) is int else 0,
        }
    return None


def build_antigravity_trajectory(raw_text, *, instruction, model_name, version, session_id=None):
    """Convert Antigravity CLI stream-json events into an ATIF-v1.6 trajectory + usage."""
    events = parse_stream_jsonl(raw_text)
    steps = [{"source": "user", "message": instruction}]
    detected_session = session_id
    final_usage = None
    result_response = ""
    deltas = {}

    for event in events:
        kind = event.get("event")
        if isinstance(event.get("conversation_id"), str) and event["conversation_id"]:
            detected_session = detected_session or event["conversation_id"]
        if kind == "step_update" and isinstance(event.get("step_update"), dict):
            step = _step_from_update(event["step_update"], model_name, len(steps), deltas)
            if step is not None:
                steps.append(step)
        elif kind == "result" and isinstance(event.get("result"), dict):
            res = event["result"]
            if isinstance(res.get("conversation_id"), str) and res["conversation_id"]:
                detected_session = detected_session or res["conversation_id"]
            if isinstance(res.get("response"), str):
                result_response = res["response"]
            parsed_usage = _parse_result_usage(res.get("usage"))
            if parsed_usage is not None:
                final_usage = parsed_usage

    if len(steps) == 1 and result_response:
        steps.append({"source": "agent", "model_name": model_name, "message": result_response})

    final_metrics = None
    if final_usage is not None:
        final_metrics = {
            "total_prompt_tokens": final_usage["input_tokens"],
            "total_completion_tokens": final_usage["output_tokens"],
            "total_cached_tokens": final_usage["cached_tokens"],
            "extra": {"thinking_tokens": final_usage["thinking_tokens"]},
        }
    trajectory = build_atif_trajectory(
        session_id=detected_session or "antigravity-cli-session",
        agent_name="antigravity-cli",
        agent_version=version,
        model_name=model_name,
        steps=steps,
        final_metrics=final_metrics,
        extra={"original_format": "antigravity-cli-stream-json", "event_count": len(events)},
    )
    return trajectory, final_usage


def failed_stream_summary(stdout_text, status, stderr_text="", *, sensitive_values=()):
    events = parse_stream_jsonl(stdout_text)
    detail = ""
    for event in reversed(events):
        if event.get("event") == "result":
            err = (event.get("result") or {}).get("error")
            if err:
                detail = str(err)
                break
    if not detail and stderr_text.strip():
        detail = stderr_text.strip().splitlines()[-1]
    if not detail:
        detail = "no diagnostic output was written"
    return _redact(f"Antigravity CLI exited with status {status}: {detail[:500]}", sensitive_values)
