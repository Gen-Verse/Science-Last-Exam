"""Parse MiniMax Code stream-json output into ATIF trajectories and failure summaries."""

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


def _extract_usage(obj, totals):
    if not isinstance(obj, dict):
        return False
    inp = obj.get("inputTokens") if obj.get("inputTokens") is not None else obj.get("input_tokens")
    out = (
        obj.get("outputTokens") if obj.get("outputTokens") is not None else obj.get("output_tokens")
    )
    cached = (
        obj.get("cacheReadTokens")
        if obj.get("cacheReadTokens") is not None
        else obj.get("cache_read_input_tokens", 0)
    )
    if type(inp) is int and type(out) is int:
        totals["input_tokens"] += inp
        totals["output_tokens"] += out
        totals["cached_tokens"] += cached if type(cached) is int else 0
        return True
    return False


def _render_tool_output(output):
    if isinstance(output, str):
        return output
    if isinstance(output, dict):
        parts = output.get("content")
        if isinstance(parts, list):
            texts = [
                part["text"]
                for part in parts
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ]
            if texts:
                return "\n".join(texts)
        if isinstance(output.get("text"), str):
            return output["text"]
    if output is None:
        return ""
    return json.dumps(output, ensure_ascii=False)


def _process_item_completed(item, steps, pending_thinking, model_name):
    item_type = item.get("type")
    if item_type == "reasoning":
        content = item.get("content")
        if isinstance(content, str) and content:
            pending_thinking.append(content)
        return
    if item_type == "tool_call":
        tc = item.get("toolCall")
        if not isinstance(tc, dict) or tc.get("parentToolCallId"):
            return
        call_id = str(tc.get("id") or item.get("id") or f"call_{len(steps)}")
        args = tc.get("input") if isinstance(tc.get("input"), dict) else {}
        step = {
            "source": "agent",
            "model_name": model_name,
            "message": "",
            "reasoning_content": "".join(pending_thinking) or None,
            "tool_calls": [
                {
                    "tool_call_id": call_id,
                    "function_name": str(tc.get("name") or "tool"),
                    "arguments": args,
                }
            ],
        }
        rendered = _render_tool_output(tc.get("output"))
        if rendered:
            step["observation"] = {"results": [{"source_call_id": call_id, "content": rendered}]}
        steps.append(step)
        pending_thinking.clear()
        return
    if item_type == "agent_message":
        content = item.get("content")
        if isinstance(content, str) and content:
            steps.append(
                {
                    "source": "agent",
                    "model_name": model_name,
                    "message": content,
                    "reasoning_content": "".join(pending_thinking) or None,
                }
            )
            pending_thinking.clear()


def build_minimax_trajectory(raw_text, *, instruction, model_name, version, session_id=None):
    """Convert MiniMax Code stream-json events into an ATIF-v1.6 trajectory + token counts."""
    events = parse_stream_jsonl(raw_text)
    steps = [{"source": "user", "message": instruction}]
    totals = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}
    has_usage = False
    detected_session = session_id
    pending_thinking = []

    for event in events:
        if isinstance(event.get("sessionId"), str) and not detected_session:
            detected_session = event["sessionId"]
        for key in ("usage", "tokenUsage"):
            if _extract_usage(event.get(key), totals):
                has_usage = True
        if event.get("type") == "item.completed" and isinstance(event.get("item"), dict):
            _process_item_completed(event["item"], steps, pending_thinking, model_name)

    if pending_thinking:
        steps.append(
            {
                "source": "agent",
                "model_name": model_name,
                "message": "",
                "reasoning_content": "".join(pending_thinking),
            }
        )
    final_metrics = None
    if has_usage:
        final_metrics = {
            "total_prompt_tokens": totals["input_tokens"],
            "total_completion_tokens": totals["output_tokens"],
            "total_cached_tokens": totals["cached_tokens"],
        }
    trajectory = build_atif_trajectory(
        session_id=detected_session or "minimax-code-session",
        agent_name="minimax-code",
        agent_version=version,
        model_name=model_name,
        steps=steps,
        final_metrics=final_metrics,
        extra={"original_format": "minimax-code-stream-json", "event_count": len(events)},
    )
    return trajectory, (totals if has_usage else None)


def failed_stream_summary(stdout_text, status, stderr_text="", *, sensitive_values=()):
    events = parse_stream_jsonl(stdout_text)
    errors = [
        e.get("error") or e.get("message")
        for e in events
        if "error" in str(e.get("type") or "").lower()
        or "failed" in str(e.get("type") or "").lower()
    ]
    detail = next((str(item) for item in reversed(errors) if item), "")
    if not detail and stderr_text.strip():
        detail = stderr_text.strip().splitlines()[-1]
    if not detail:
        detail = "no diagnostic output was written"
    return _redact(f"MiniMax Code exited with status {status}: {detail[:500]}", sensitive_values)
