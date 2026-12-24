"""Render sample recordings without requiring a Harbor installation."""

import logging
import re

from phai_eval.sdk.atomic import atomic_json
from phai_eval.sdk.primitives import read_regular_json
from phai_eval.sdk.wire_codec import load_exchanges


def _text(message):
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "".join(
        part["text"]
        for part in content or ()
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    )


def _step(steps, message, timestamp, extra):
    role = message["role"]
    source = {"assistant": "agent", "developer": "system", "tool": "user"}.get(role, role)
    if source not in {"user", "system", "agent"}:
        raise ValueError("invalid message role")
    steps.append(
        {
            "step_id": len(steps) + 1,
            "source": source,
            "timestamp": timestamp,
            "message": _text(message),
            "extra": extra,
        }
    )


def build_trajectory(exchanges, name, version):
    history, steps = [], []
    agent = {"name": name, "version": version}
    for exchange in load_exchanges(exchanges):
        if exchange.get("role", "agent") != "agent":
            continue
        request = exchange["request"]
        messages = request["messages"]
        # Match by position so genuinely repeated prompts survive.
        overlap = 0
        for old, new in zip(history, messages, strict=False):
            if old != new:
                break
            overlap += 1
        for message in messages[overlap:]:
            _step(steps, message, exchange["started_at"], {"request_message": message})
        response = exchange.get("response") or {}
        choices = response.get("choices") or []
        reply = choices[0]["message"] if choices else {}
        history = [*messages, reply] if choices else list(messages)
        extra = {key: value for key, value in exchange.items() if key != "request"}
        extra["request_settings"] = {
            key: value for key, value in request.items() if key != "messages"
        }
        _step(steps, {**reply, "role": "assistant"}, exchange["ended_at"], extra)
        if model := request.get("model"):
            agent.setdefault("model_name", model)
            steps[-1]["model_name"] = model
        if reasoning := reply.get("reasoning_content") or reply.get("reasoning"):
            steps[-1]["reasoning_content"] = reasoning
        if usage := response.get("usage"):
            steps[-1]["metrics"] = {
                key: usage[key]
                for key in ("prompt_tokens", "completion_tokens")
                if type(usage.get(key)) is int
            }
    if not steps:
        raise ValueError("no agent exchanges")
    return {
        "schema_version": "ATIF-v1.8",
        "agent": agent,
        "steps": steps,
        "final_metrics": {"total_steps": len(steps)},
    }


def convert_exchanges(output, source, name, version):
    for raw in output.glob("trajectories/*/.sample-*.recording.json"):
        match = re.fullmatch(r"\.(sample-[1-9][0-9]*)\.recording\.json", raw.name)
        if (
            not match
            or raw.is_symlink()
            or raw.parent.is_symlink()
            or raw.parent.parent.is_symlink()
        ):
            continue
        try:
            exchanges = source.redact_json(read_regular_json(raw))
            trajectory = build_trajectory(exchanges, name, version)
            atomic_json(raw.with_name(match[1] + ".json"), trajectory)
        except Exception:  # noqa: BLE001 - a broken sample cannot discard other evidence
            logging.getLogger(__name__).warning("Could not publish a native sample trajectory")
