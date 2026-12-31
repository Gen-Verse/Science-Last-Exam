"""Parse ZCode CLI JSON summary and rollout JSONL into ATIF trajectories and failure summaries."""

from __future__ import annotations

import json

from phai_eval.sdk.atif import build_atif_trajectory


def _redact(text, secrets=()):
    for value in secrets:
        if value:
            text = text.replace(value, "[REDACTED]")
    return text


def parse_summary_json(raw_text):
    """Parse ZCode `--json` stdout summary object, tolerating leading non-JSON lines."""
    text = raw_text.strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def parse_rollout_jsonl(raw_text):
    """Parse ZCode `model-io-*.jsonl` rollout records."""
    records = []
    for line in raw_text.split("\n"):
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            records.append(item)
    return records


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
        "input_tokens": inp,
        "output_tokens": out,
        "cached_tokens": cached if type(cached) is int else 0,
        "reasoning_tokens": reasoning if type(reasoning) is int else 0,
    }


def _collect_tool_outputs(records):
    """Map toolCallId -> rendered tool output from subsequent turn request messages."""
    outputs = {}
    for record in records:
        req = record.get("request")
        if not isinstance(req, dict):
            continue
        messages = req.get("messages")
        if not isinstance(messages, list):
            continue
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "tool":
                continue
            call_id = msg.get("toolCallId") or msg.get("tool_call_id")
            if not call_id or str(call_id) in outputs:
                continue
            content = msg.get("content")
            if isinstance(content, str):
                rendered = content
            elif content is None:
                rendered = ""
            else:
                rendered = json.dumps(content, ensure_ascii=False)
            outputs[str(call_id)] = rendered
    return outputs


def _normalize_tool_calls(raw_calls):
    calls = []
    for index, call in enumerate(raw_calls or (), 1):
        if not isinstance(call, dict):
            continue
        call_id = str(call.get("id") or f"call_{index}")
        name = str(call.get("name") or "tool")
        raw_input = call.get("input")
        if isinstance(raw_input, dict):
            args = raw_input
        elif isinstance(raw_input, str):
            try:
                parsed = json.loads(raw_input)
                args = parsed if isinstance(parsed, dict) else {"raw": raw_input}
            except ValueError:
                args = {"raw": raw_input}
        elif raw_input is None:
            args = {}
        else:
            args = {"raw": raw_input}
        calls.append({"tool_call_id": call_id, "function_name": name, "arguments": args})
    return calls


def build_zcode_trajectory(
    stdout_text,
    *,
    instruction,
    model_name,
    version,
    rollout_text="",
    session_id=None,
):
    """Convert ZCode CLI stdout summary + rollout JSONL into an ATIF-v1.6 trajectory + usage."""
    summary = parse_summary_json(stdout_text)
    records = parse_rollout_jsonl(rollout_text)
    steps = [{"source": "user", "message": instruction}]
    detected_session = session_id or (
        summary.get("sessionId") if isinstance(summary.get("sessionId"), str) else None
    )

    tool_outputs = _collect_tool_outputs(records)
    rollout_totals = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "reasoning_tokens": 0,
    }
    has_rollout_usage = False

    for record in records:
        if not detected_session and isinstance(record.get("sessionId"), str):
            detected_session = record["sessionId"]
        resp = record.get("response")
        if not isinstance(resp, dict):
            continue
        text = resp.get("text") if isinstance(resp.get("text"), str) else ""
        reasoning = resp.get("reasoningText") if isinstance(resp.get("reasoningText"), str) else ""
        calls = _normalize_tool_calls(resp.get("toolCalls"))
        step_usage = _parse_usage(resp.get("usage"))
        if step_usage is not None:
            rollout_totals["input_tokens"] += step_usage["input_tokens"]
            rollout_totals["output_tokens"] += step_usage["output_tokens"]
            rollout_totals["cached_tokens"] += step_usage["cached_tokens"]
            rollout_totals["reasoning_tokens"] += step_usage["reasoning_tokens"]
            has_rollout_usage = True

        if not (text or reasoning or calls):
            continue
        step = {
            "source": "agent",
            "model_name": model_name,
            "message": text,
            "reasoning_content": reasoning or None,
        }
        if isinstance(record.get("completedAt"), str) and record["completedAt"]:
            step["timestamp"] = record["completedAt"]
        if calls:
            step["tool_calls"] = calls
            obs_results = [
                {
                    "source_call_id": call["tool_call_id"],
                    "content": tool_outputs[call["tool_call_id"]],
                }
                for call in calls
                if call["tool_call_id"] in tool_outputs
            ]
            if obs_results:
                step["observation"] = {"results": obs_results}
        if step_usage is not None:
            metrics = {
                "prompt_tokens": step_usage["input_tokens"],
                "completion_tokens": step_usage["output_tokens"],
                "cached_tokens": step_usage["cached_tokens"],
            }
            if step_usage["reasoning_tokens"]:
                metrics["extra"] = {"reasoning_tokens": step_usage["reasoning_tokens"]}
            step["metrics"] = metrics
        steps.append(step)

    if len(steps) == 1 and isinstance(summary.get("response"), str) and summary["response"]:
        steps.append({"source": "agent", "model_name": model_name, "message": summary["response"]})

    summary_usage = _parse_usage(summary.get("usage"))
    usage = summary_usage or (rollout_totals if has_rollout_usage else None)
    final_metrics = None
    if usage is not None:
        final_metrics = {
            "total_prompt_tokens": usage["input_tokens"],
            "total_completion_tokens": usage["output_tokens"],
            "total_cached_tokens": usage["cached_tokens"],
        }
        if usage["reasoning_tokens"]:
            final_metrics["extra"] = {"reasoning_tokens": usage["reasoning_tokens"]}

    trajectory = build_atif_trajectory(
        session_id=detected_session or "zcode-cli-session",
        agent_name="zcode-cli",
        agent_version=version,
        model_name=model_name,
        steps=steps,
        final_metrics=final_metrics,
        extra={
            "original_format": "zcode-cli-rollout" if records else "zcode-cli-json",
            "rollout_turns": len(records),
        },
    )
    return trajectory, usage


def failed_stream_summary(stdout_text, status, stderr_text="", *, sensitive_values=()):
    summary = parse_summary_json(stdout_text)
    detail = ""
    for key in ("error", "message"):
        val = summary.get(key)
        if val:
            detail = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
            break
    if not detail and stderr_text.strip():
        detail = stderr_text.strip().splitlines()[-1]
    if not detail:
        detail = "no diagnostic output was written"
    return _redact(f"ZCode CLI exited with status {status}: {detail[:500]}", sensitive_values)
