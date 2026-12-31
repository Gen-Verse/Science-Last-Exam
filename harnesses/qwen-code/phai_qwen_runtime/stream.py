"""Parse Qwen Code stream-json output into ATIF trajectories and failure summaries."""

from __future__ import annotations

import json

from phai_eval.sdk.atif import build_atif_trajectory


def _redact(text, secrets=()):
    for value in secrets:
        if value:
            text = text.replace(value, "[REDACTED]")
    return text


def parse_stream_jsonl(raw_text):
    """Parse Qwen Code stream-json lines, ignoring non-JSON warnings."""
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


def _parse_usage(usage):
    if not isinstance(usage, dict):
        return None
    inp = usage.get("input_tokens")
    out = usage.get("output_tokens")
    cached = usage.get("cache_read_input_tokens") or 0
    if type(inp) is int and type(out) is int and (inp > 0 or out > 0):
        return {
            "input_tokens": inp,
            "output_tokens": out,
            "cached_tokens": cached if type(cached) is int else 0,
        }
    return None


def _render_tool_content(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            item["text"] if isinstance(item, dict) else item
            for item in content
            if isinstance(item, str)
            or (isinstance(item, dict) and isinstance(item.get("text"), str))
        ]
        if parts:
            return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


def _record_assistant(message, bare_model, steps, pending_thinking, summed):
    if not isinstance(message, dict):
        return False
    step_model = message.get("model") or bare_model
    usage = _parse_usage(message.get("usage"))
    step_metrics = None
    has_usage = False
    if usage is not None:
        summed["input_tokens"] += usage["input_tokens"]
        summed["output_tokens"] += usage["output_tokens"]
        summed["cached_tokens"] += usage["cached_tokens"]
        has_usage = True
        step_metrics = {
            "prompt_tokens": usage["input_tokens"],
            "completion_tokens": usage["output_tokens"],
            "cached_tokens": usage["cached_tokens"],
        }
    texts, tool_calls = [], []
    for block in message.get("content") or ():
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "thinking":
            thought = block.get("thinking") or block.get("text")
            if isinstance(thought, str) and thought:
                pending_thinking.append(thought)
        elif btype == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                texts.append(text)
        elif btype == "tool_use":
            raw_args = block.get("input")
            args = raw_args if isinstance(raw_args, dict) else {"raw": raw_args}
            tool_calls.append(
                {
                    "tool_call_id": str(block.get("id") or f"call_{len(steps)}"),
                    "function_name": str(block.get("name") or "tool"),
                    "arguments": args,
                }
            )
    if texts or tool_calls:
        steps.append(
            {
                "source": "agent",
                "model_name": step_model,
                "message": "".join(texts),
                "reasoning_content": "".join(pending_thinking) or None,
                "tool_calls": tool_calls or None,
                "metrics": step_metrics,
            }
        )
        pending_thinking.clear()
    return has_usage


def _record_user_tool_results(message, steps):
    if not isinstance(message, dict):
        return
    for block in message.get("content") or ():
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        rendered = _render_tool_content(block.get("content"))
        obs_item = {"content": rendered}
        if block.get("tool_use_id"):
            obs_item["source_call_id"] = str(block["tool_use_id"])
        if steps and steps[-1]["source"] == "agent":
            steps[-1].setdefault("observation", {"results": []})["results"].append(obs_item)
        else:
            steps.append({"source": "user", "message": rendered})


def build_qwen_trajectory(raw_text, *, instruction, model_name, version, session_id=None):
    """Convert Qwen Code stream-json events into an ATIF-v1.6 trajectory + token counts."""
    events = parse_stream_jsonl(raw_text)
    bare_model = (model_name or "").removeprefix("openai/")
    steps = [{"source": "user", "message": instruction}]
    detected_session = session_id
    pending_thinking = []
    summed = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}
    has_summed = False
    result_usage = None
    result_text = ""

    for event in events:
        sess = event.get("session_id")
        if isinstance(sess, str) and sess and not detected_session:
            detected_session = sess
        kind = event.get("type")
        if kind == "assistant":
            if _record_assistant(event.get("message"), bare_model, steps, pending_thinking, summed):
                has_summed = True
        elif kind == "user":
            _record_user_tool_results(event.get("message"), steps)
        elif kind == "result":
            parsed = _parse_usage(event.get("usage"))
            if parsed is not None:
                result_usage = parsed
            if isinstance(event.get("result"), str) and event["result"]:
                result_text = event["result"]

    if pending_thinking:
        steps.append(
            {
                "source": "agent",
                "model_name": bare_model,
                "message": "",
                "reasoning_content": "".join(pending_thinking),
            }
        )
    if len(steps) == 1 and result_text:
        steps.append({"source": "agent", "model_name": bare_model, "message": result_text})

    final_usage = result_usage or (summed if has_summed else None)
    final_metrics = (
        {
            "total_prompt_tokens": final_usage["input_tokens"],
            "total_completion_tokens": final_usage["output_tokens"],
            "total_cached_tokens": final_usage["cached_tokens"],
        }
        if final_usage is not None
        else None
    )
    trajectory = build_atif_trajectory(
        session_id=detected_session or "qwen-code-session",
        agent_name="qwen-code",
        agent_version=version,
        model_name=bare_model,
        steps=steps,
        final_metrics=final_metrics,
        extra={"original_format": "qwen-code-stream-json", "event_count": len(events)},
    )
    return trajectory, final_usage


def failed_stream_summary(stdout_text, status, stderr_text="", *, sensitive_values=()):
    events = parse_stream_jsonl(stdout_text)
    detail = ""
    for event in reversed(events):
        if event.get("type") == "result" and event.get("is_error"):
            err = event.get("error")
            if isinstance(err, dict) and err.get("message"):
                detail = str(err["message"])
                break
            if event.get("result"):
                detail = str(event["result"])
                break
        if event.get("type") == "error":
            err = event.get("error") or event.get("message")
            if err:
                detail = str(err)
                break
    if not detail and stderr_text.strip():
        detail = stderr_text.strip().splitlines()[-1]
    if not detail:
        detail = "no diagnostic output was written"
    redacted = _redact(detail, sensitive_values)[:500]
    return f"Qwen Code exited with status {status}: {redacted}"
