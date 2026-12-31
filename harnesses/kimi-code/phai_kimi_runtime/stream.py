"""Parse Kimi Code stream-json output into ATIF trajectories and failure summaries."""

from __future__ import annotations

import json

from phai_eval.sdk.atif import build_atif_trajectory


def _redact(text, secrets=()):
    for value in secrets:
        if value:
            text = text.replace(value, "[REDACTED]")
    return text


def _text_parts(content):
    if isinstance(content, str):
        return content, ""
    if not isinstance(content, list):
        return "", ""
    texts, thoughts = [], []
    for part in content:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict):
            kind = part.get("type")
            if kind in ("think", "thinking", "reasoning"):
                val = part.get("think") or part.get("thinking") or part.get("text")
                if isinstance(val, str):
                    thoughts.append(val)
            elif isinstance(part.get("text"), str):
                texts.append(part["text"])
    return "".join(texts), "".join(thoughts)


def _tool_calls(raw_calls):
    calls = []
    for index, call in enumerate(raw_calls or (), 1):
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = fn.get("name") or call.get("name") or "tool"
        raw_args = fn.get("arguments", call.get("arguments", {}))
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
                arguments = parsed if isinstance(parsed, dict) else {"raw": raw_args}
            except ValueError:
                arguments = {"raw": raw_args}
        elif isinstance(raw_args, dict):
            arguments = raw_args
        else:
            arguments = {}
        calls.append(
            {
                "tool_call_id": str(call.get("id") or f"call_{index}"),
                "function_name": str(name),
                "arguments": arguments,
            }
        )
    return calls


def parse_stream_jsonl(raw_text):
    """Parse Kimi Code stream-json lines, ignoring non-JSON diagnostic noise."""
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


def build_kimi_trajectory(raw_text, *, instruction, model_name, version, session_id=None):
    """Convert Kimi Code stream-json events into an ATIF-v1.6 trajectory + token counts."""
    events = parse_stream_jsonl(raw_text)
    steps = [{"source": "user", "message": instruction}]
    totals = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}
    has_usage = False
    detected_session = session_id

    for event in events:
        role = event.get("role")
        ev_type = event.get("type")
        if role == "meta":
            if ev_type == "session.resume_hint" and isinstance(event.get("session_id"), str):
                detected_session = event["session_id"]
            usage = event.get("usage")
            if isinstance(usage, dict):
                inp = usage.get("input_tokens") or usage.get("prompt_tokens") or 0
                out = usage.get("output_tokens") or usage.get("completion_tokens") or 0
                cached = usage.get("cache_read_input_tokens") or usage.get("cached_tokens") or 0
                if isinstance(inp, int) and isinstance(out, int):
                    totals["input_tokens"] += inp
                    totals["output_tokens"] += out
                    totals["cached_tokens"] += cached if isinstance(cached, int) else 0
                    has_usage = True
            continue
        if role == "assistant":
            text, thought = _text_parts(event.get("content"))
            calls = _tool_calls(event.get("tool_calls"))
            step = {
                "source": "agent",
                "model_name": model_name,
                "message": text,
                "reasoning_content": thought or None,
                "tool_calls": calls or None,
            }
            steps.append(step)
        elif role == "tool":
            text, _ = _text_parts(event.get("content"))
            obs_item = {"content": text}
            if event.get("tool_call_id"):
                obs_item["source_call_id"] = str(event["tool_call_id"])
            if steps and steps[-1]["source"] == "agent":
                obs = steps[-1].setdefault("observation", {"results": []})
                obs["results"].append(obs_item)
            else:
                steps.append({"source": "user", "message": text})

    final_metrics = None
    if has_usage:
        final_metrics = {
            "total_prompt_tokens": totals["input_tokens"],
            "total_completion_tokens": totals["output_tokens"],
            "total_cached_tokens": totals["cached_tokens"],
        }
    trajectory = build_atif_trajectory(
        session_id=detected_session or "kimi-code-session",
        agent_name="kimi-code",
        agent_version=version,
        model_name=model_name,
        steps=steps,
        final_metrics=final_metrics,
        extra={"original_format": "kimi-code-stream-json", "event_count": len(events)},
    )
    return trajectory, (totals if has_usage else None)


def failed_stream_summary(stdout_text, status, stderr_text="", *, sensitive_values=()):
    events = parse_stream_jsonl(stdout_text)
    errors = [
        e.get("error_message") or e.get("message") or e.get("content")
        for e in events
        if e.get("type") in ("error", "turn.step.retrying") or e.get("is_error")
    ]
    detail = next((str(item) for item in reversed(errors) if item), "")
    if not detail and stderr_text.strip():
        detail = stderr_text.strip().splitlines()[-1]
    if not detail:
        detail = "no diagnostic output was written"
    return _redact(f"Kimi Code exited with status {status}: {detail[:500]}", sensitive_values)
