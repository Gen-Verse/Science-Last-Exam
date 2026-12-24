"""Claude 2.1.308 terminal status and cumulative usage."""

import json


def _events(text):
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def _assistant_errors(event):
    message = event.get("message")
    if not isinstance(message, dict):
        return
    content = message.get("content")
    if not isinstance(content, list):
        return
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            value = block.get("text")
            if isinstance(value, str) and value.lstrip().startswith("API Error:"):
                yield value.strip()


def _clean_diagnostic(value, sensitive_values):
    # Redact before truncation so a secret crossing the cutoff cannot leak a prefix.
    for secret in sorted(set(sensitive_values), key=len, reverse=True):
        if secret:
            value = value.replace(secret, "[REDACTED]")
    return " ".join(value.split())


def failed_stream_summary(text, exit_code, stderr="", *, sensitive_values=()):
    """Summarize a failed CLI stream without including its command or prompt."""
    result = None
    assistant_error = ""
    retry = None
    for event in _events(text):
        if event.get("type") == "result":
            result = event
        elif event.get("type") == "assistant":
            for value in _assistant_errors(event):
                assistant_error = value
        elif event.get("type") == "system" and event.get("subtype") == "api_retry":
            retry = event

    reason = result.get("result") if result else None
    if not isinstance(reason, str) or not reason.strip():
        reason = assistant_error
    if not reason and retry:
        reason = ", ".join(
            f"{key}={retry[key]}"
            for key in ("error", "status", "errorStatus")
            if retry.get(key) is not None
        )
    from_stderr = not reason
    if from_stderr:
        reason = stderr.strip() or "no terminal result was written"
    metadata = ""
    if result:
        metadata = ", ".join(
            f"{key}={result[key]}" for key in ("terminal_reason", "subtype") if key in result
        )

    reason = _clean_diagnostic(reason, sensitive_values)
    if from_stderr:
        reason = reason[-300:]
    metadata = _clean_diagnostic(metadata, sensitive_values)[:120]
    suffix = f" ({metadata})" if metadata else ""
    prefix = f"Claude Code exited with status {exit_code}: "
    budget = 500 - len(prefix) - len(suffix)
    if len(reason) > budget:
        reason = reason[: budget - 3] + "..."
    return prefix + reason + suffix


def terminal_result(text, exit_code):
    results = [event for event in _events(text) if event.get("type") == "result"]
    if exit_code != 0:
        raise RuntimeError(failed_stream_summary(text, exit_code))
    if not results:
        raise RuntimeError("Claude output is missing terminal result")
    result = results[-1]
    if result.get("is_error") is not False or result.get("terminal_reason") != "completed":
        raise RuntimeError(
            "Claude failed: " + str(result.get("terminal_reason", "missing terminal_reason"))
        )
    return result


def token_usage(result):
    usage = result.get("usage") or {}
    uncached = usage.get("input_tokens", 0)
    cached = usage.get("cache_read_input_tokens", 0)
    created = usage.get("cache_creation_input_tokens", 0)
    return {
        "input_tokens": uncached + cached + created,
        "output_tokens": usage.get("output_tokens", 0),
        "cached_tokens": cached,
        "cache_creation_tokens": created,
    }
