"""Failure diagnostics from Codex exec's mixed JSONL and stderr output."""

import json


def failed_stream_summary(text, exit_code, *, sensitive_values=()):
    """Prefer terminal failure, then top-level error, stderr, and error items."""
    errors = {"turn.failed": "", "error": "", "item": ""}
    stderr_lines = []
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            # Harbor tees 2>&1: non-JSON lines in codex.txt include CLI stderr.
            stderr_lines.append(line)
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        error = event.get("error") if kind == "turn.failed" else event
        if kind in {"item.started", "item.updated", "item.completed"}:
            error = event.get("item")
            if not isinstance(error, dict) or error.get("type") != "error":
                continue
            kind = "item"
        elif kind not in {"turn.failed", "error"}:
            continue
        message = error.get("message") if isinstance(error, dict) else None
        if isinstance(message, str) and message.strip():
            errors[kind] = message.strip()

    reason = errors["turn.failed"] or errors["error"]
    fallback = not reason
    if fallback:
        # Startup metadata notices are error items too. Prefer concrete stderr
        # when no terminal/top-level error exists, retaining items if stderr is empty.
        reason = (
            "\n".join(stderr_lines).strip() or errors["item"] or "no terminal event was written"
        )
    # Redact before either tail or length truncation, including embedded secrets.
    for value in sorted(set(sensitive_values), key=len, reverse=True):
        if value:
            reason = reason.replace(value, "[REDACTED]")
    reason = " ".join(reason.split())
    if fallback:
        reason = reason[-300:]
    prefix = f"Codex CLI exited with status {exit_code}: "
    budget = 500 - len(prefix)
    if len(reason) > budget:
        reason = reason[: budget - 3] + "..."
    return prefix + reason
