"""Parse MiMo Code JSON event streams into ATIF trajectories and failure summaries."""

from __future__ import annotations

import json

from phai_eval.sdk.atif import build_atif_trajectory


def _redact(text, secrets=()):
    for value in secrets:
        if value:
            text = text.replace(value, "[REDACTED]")
    return text


def parse_stream_jsonl(raw_text):
    """Parse MiMo Code --format json lines, ignoring non-JSON diagnostic noise."""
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


def _render_output(output):
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    return json.dumps(output, ensure_ascii=False)


def _step_tokens(tokens):
    """Decode MiMo Code step_finish token breakdown into inclusive prompt/completion counts.

    MiMo Code reports ``input`` excluding ``cache.read``/``cache.write`` and ``output``
    excluding ``reasoning``. Per SLE accounting, prompt tokens include cache reads/writes
    and completion tokens include reasoning tokens while preserving reasoning separately.
    """
    if not isinstance(tokens, dict):
        return None
    inp = tokens.get("input")
    out = tokens.get("output")
    reasoning = tokens.get("reasoning") or 0
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    cache_read = cache.get("read") or 0
    cache_write = cache.get("write") or 0
    if type(inp) is int and type(out) is int:
        r_tok = reasoning if type(reasoning) is int else 0
        c_read = cache_read if type(cache_read) is int else 0
        c_write = cache_write if type(cache_write) is int else 0
        return {
            "input_tokens": inp + c_read + c_write,
            "output_tokens": out + r_tok,
            "cached_tokens": c_read,
            "reasoning_tokens": r_tok,
        }
    return None


def _record_tool_use(part, bare_model, steps, pending_reasoning, seen_calls):
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    status = state.get("status")
    if status not in ("completed", "error"):
        return
    call_id = str(part.get("callID") or part.get("id") or f"call_{len(steps)}")
    raw_args = state.get("input")
    args = raw_args if isinstance(raw_args, dict) else {"raw": raw_args}
    err_val = state.get("error")
    out_val = state.get("output")
    if status == "error" and err_val not in (None, ""):
        output = err_val
    elif out_val not in (None, ""):
        output = out_val
    elif err_val not in (None, ""):
        output = err_val
    else:
        output = out_val
    rendered = _render_output(output)
    existing = seen_calls.get(call_id)
    if existing is not None:
        # MiMo Code may emit duplicate completed tool_use snapshots before step_finish.
        if rendered:
            existing["observation"] = {
                "results": [{"source_call_id": call_id, "content": rendered}]
            }
        return
    step = {
        "source": "agent",
        "model_name": bare_model,
        "message": "",
        "reasoning_content": "".join(pending_reasoning) or None,
        "tool_calls": [
            {
                "tool_call_id": call_id,
                "function_name": str(part.get("tool") or "tool"),
                "arguments": args,
            }
        ],
    }
    if rendered:
        step["observation"] = {"results": [{"source_call_id": call_id, "content": rendered}]}
    steps.append(step)
    seen_calls[call_id] = step
    pending_reasoning.clear()


def _record_step_finish(part, steps, totals):
    parsed = _step_tokens(part.get("tokens"))
    if parsed is None:
        return False
    totals["input_tokens"] += parsed["input_tokens"]
    totals["output_tokens"] += parsed["output_tokens"]
    totals["cached_tokens"] += parsed["cached_tokens"]
    totals["reasoning_tokens"] += parsed["reasoning_tokens"]
    if len(steps) > 1 and steps[-1]["source"] == "agent" and "metrics" not in steps[-1]:
        steps[-1]["metrics"] = {
            "prompt_tokens": parsed["input_tokens"],
            "completion_tokens": parsed["output_tokens"],
            "cached_tokens": parsed["cached_tokens"],
        }
    return True


def build_mimo_trajectory(raw_text, *, instruction, model_name, version, session_id=None):
    """Convert MiMo Code JSON events into an ATIF-v1.6 trajectory + token counts."""
    events = parse_stream_jsonl(raw_text)
    bare_model = (model_name or "").removeprefix("openai/")
    steps = [{"source": "user", "message": instruction}]
    totals = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "reasoning_tokens": 0}
    has_usage = False
    detected_session = session_id
    pending_reasoning = []
    seen_calls = {}

    for event in events:
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        sess = event.get("sessionID") or part.get("sessionID")
        if isinstance(sess, str) and sess and not detected_session:
            detected_session = sess
        kind = event.get("type")
        if kind == "reasoning":
            text = part.get("text")
            if isinstance(text, str) and text:
                pending_reasoning.append(text)
        elif kind == "text":
            text = part.get("text")
            if isinstance(text, str) and text:
                steps.append(
                    {
                        "source": "agent",
                        "model_name": bare_model,
                        "message": text,
                        "reasoning_content": "".join(pending_reasoning) or None,
                    }
                )
                pending_reasoning.clear()
        elif kind == "tool_use":
            _record_tool_use(part, bare_model, steps, pending_reasoning, seen_calls)
        elif kind == "step_finish" and _record_step_finish(part, steps, totals):
            has_usage = True

    if pending_reasoning:
        steps.append(
            {
                "source": "agent",
                "model_name": bare_model,
                "message": "",
                "reasoning_content": "".join(pending_reasoning),
            }
        )

    final_metrics = (
        {
            "total_prompt_tokens": totals["input_tokens"],
            "total_completion_tokens": totals["output_tokens"],
            "total_cached_tokens": totals["cached_tokens"],
            "extra": {"reasoning_tokens": totals["reasoning_tokens"]},
        }
        if has_usage
        else None
    )
    trajectory = build_atif_trajectory(
        session_id=detected_session or "mimo-code-session",
        agent_name="mimo-code",
        agent_version=version,
        model_name=bare_model,
        steps=steps,
        final_metrics=final_metrics,
        extra={"original_format": "mimo-code-json", "event_count": len(events)},
    )
    return trajectory, (totals if has_usage else None)


def failed_stream_summary(stdout_text, status, stderr_text="", *, sensitive_values=()):
    events = parse_stream_jsonl(stdout_text)
    detail = ""
    for event in reversed(events):
        if "error" in str(event.get("type") or "").lower():
            err = event.get("error") or event.get("message")
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("data") or err)
            elif err:
                detail = str(err)
            if detail:
                break
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        if part.get("error"):
            detail = str(part["error"])
            break
    if not detail and stderr_text.strip():
        detail = stderr_text.strip().splitlines()[-1]
    if not detail:
        detail = "no diagnostic output was written"
    redacted = _redact(detail, sensitive_values)[:500]
    return f"MiMo Code exited with status {status}: {redacted}"
