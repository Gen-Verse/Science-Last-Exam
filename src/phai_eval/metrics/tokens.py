"""Choose relay or harness evidence once per execution, never sum both."""

from phai_eval.contracts.scoring.headline import finite_number as number

TOKEN_FIELDS = {
    "tokens_in": ("prompt", "n_input_tokens"),
    "tokens_cached": ("cached", "n_cache_tokens"),
    "tokens_out": ("completion", "n_output_tokens"),
    "tokens_reasoning": ("reasoning", "n_reasoning_tokens"),
}


def _counter(value):
    return value if number(value) and value >= 0 else None


def task_tokens(receipt):
    """Prefer relay accounting once, falling back to Harbor; absent counters stay null.

    A relay measures all requests in this execution, which can exceed Harbor's
    agent-only accounting. Never sum these two observations or fill partial relay
    counters with values from the differently scoped Harbor observation.
    """
    agent = (receipt.get("result") or {}).get("agent_result") or {}
    relay = receipt.get("model_relay") or {}
    usage = relay.get("usage")
    relay_values = {
        field: _counter(usage.get(names[0])) if isinstance(usage, dict) else None
        for field, names in TOKEN_FIELDS.items()
    }
    if relay.get("usage_available") is not False and any(
        value is not None for value in relay_values.values()
    ):
        values, source = relay_values, "relay"
    else:
        values = {field: _counter(agent.get(names[1])) for field, names in TOKEN_FIELDS.items()}
        source = "harness" if any(value is not None for value in values.values()) else None
        if source is None:
            native = receipt.get("native_usage") or {}
            values = {
                field: _counter(native.get(names[0])) for field, names in TOKEN_FIELDS.items()
            }
            source = "harness" if any(value is not None for value in values.values()) else None
    return {**values, "cost_usd": _counter(agent.get("cost_usd")), "source": source}


FIELDS = ("prompt", "completion", "cached", "reasoning", "total")
HARBOR = {"prompt": "n_input_tokens", "cached": "n_cache_tokens", "completion": "n_output_tokens"}


def _counters(usage):
    result = {key: max(0, usage.get(key, 0)) if number(usage.get(key)) else 0 for key in FIELDS}
    if not number(usage.get("total")):
        result["total"] = result["prompt"] + result["completion"]
    return result


def _relay(relay):
    usage = relay.get("usage")
    if not isinstance(usage, dict) or relay.get("usage_available") is False:
        return None
    # Historical or externally supplied receipts can predate the availability flag.
    if relay.get("usage_available") is True or any(number(usage.get(k)) for k in FIELDS):
        return _counters(usage)
    return None


def token_totals(detail):
    """Run-level native relays supersede task counters; Harbor falls back per task."""
    parts, sources = [], set()
    for relay in (detail.get("model_relays") or {}).values():
        counters = _relay(relay)
        if counters is not None:
            parts.append(counters)
    if parts:
        sources.add("relay")
    else:
        for receipt in detail.get("results", []):
            counters = _relay(receipt.get("model_relay") or {})
            if counters is not None:
                sources.add("relay")
            else:
                observed = task_tokens(receipt)
                usage = {
                    key: observed[field]
                    for key, field in {
                        "prompt": "tokens_in",
                        "completion": "tokens_out",
                        "cached": "tokens_cached",
                        "reasoning": "tokens_reasoning",
                    }.items()
                }
                if not any(number(value) for value in usage.values()):
                    continue
                counters = _counters(usage)
                sources.add("harness")
            parts.append(counters)
    result = {key: sum(part[key] for part in parts) for key in FIELDS}
    # The v1 field has one source: harness means some totals required a harness fallback.
    result["source"] = "harness" if "harness" in sources else "relay" if sources else None
    judge = [
        counters
        for receipt in detail.get("results", [])
        if (counters := _relay(receipt.get("judge_relay") or {})) is not None
    ]
    if any(
        "judge_relay" in receipt and receipt["judge_relay"].get("status") == "used"
        for receipt in detail.get("results", [])
    ):
        result["judge"] = {key: sum(part[key] for part in judge) for key in FIELDS}
        result["judge"]["source"] = "relay" if judge else None
    return result
