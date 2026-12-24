"""Evidence that infrastructure, not the model, shaped a trial (PRD §5(b3), Phase 4).

Two layers, deliberately unequal. The relay layer reads the execute receipt and
is always available: when the relay recorded upstream failures *and* the agent
ended on an exception, the reward measures an interrupted run. The 2026-11-19
audit put that at 38 of 390 scored trials with relay evidence (~10%), so this
layer carries the Run warning.

The text layer greps the reconstructed conversation for the CR-30/31/33 families
and found 4 real hits in 388 trajectories (~1%); 25 of the raw ``502``/``503``
hits were port numbers and line numbers in code the agent wrote. It therefore
runs at export time over the messages a record actually carries, and its
findings go in the export manifest rather than the Run aggregate.

The relay layer now also decides a category: ``classify`` reads
``relay_evidence_check`` and takes such a trial away from ``scored``
(ADR 0061). The text layer still only reports, because its false-alarm rate is
what the 2026-11-19 audit measured it on.
"""

import re

from phai_eval.contracts.base.benchmark_types import is_native

INFRA_POLLUTION = "content_evidence_infra_pollution"

# Status families a provider or gateway answers with for its own reasons. Only
# consulted for receipts written before `upstream_failure_counts` existed, where
# `upstream_status_counts` is the whole record of what came back.
_FAILED_STATUS_PREFIXES = ("4", "5")


def _recorded_failures(relay):
    """Upstream failures this relay recorded, by status key; missing is none.

    ``upstream_failure_counts`` counts every failed answer, including transport
    errors keyed by exception name. An empty counter is a record that nothing
    failed, not a missing one, so it never falls back.
    """
    counts = relay.get("upstream_failure_counts")
    if isinstance(counts, dict):
        return {
            str(key): count for key, count in counts.items() if type(count) is int and count > 0
        }
    statuses = relay.get("upstream_status_counts")
    if not isinstance(statuses, dict):
        return {}
    return {
        str(key): count
        for key, count in statuses.items()
        if type(count) is int
        and count > 0
        and str(key).isdigit()
        and str(key).startswith(_FAILED_STATUS_PREFIXES)
    }


def _render(failures):
    return ", ".join(f"{status}x{count}" for status, count in sorted(failures.items()))


def relay_evidence_check(receipt):
    """Relay evidence that one trial's outcome is infrastructure's, not the model's.

    An agent that rode out a 503 and finished has no exception and keeps its
    score; the pair is what distinguishes the two. Native packages share one
    run-scoped relay, so its counters describe the Run and not this task
    (the same exclusion ``classify`` makes).
    """
    if is_native(receipt):
        return []
    failures = _recorded_failures(receipt.get("model_relay") or {})
    exception = receipt.get("agent_exception_type")
    if not failures or not exception:
        return []
    return [
        {
            "code": INFRA_POLLUTION,
            "source": "model_relay",
            "upstream_failures": failures,
            "agent_exception_type": exception,
            "detail": f"upstream {_render(failures)} then {exception}",
        }
    ]


def run_evidence_warnings(run):
    """Run-level warnings naming every trial that carries relay evidence.

    A trial here with a verifier reward is also classified ``call_failure`` by
    ``classify`` (ADR 0061); one without a reward was already not scored, and the
    warning only names it.
    """
    polluted = []
    for index, receipt in enumerate((run.get("detail") or {}).get("results") or []):
        if not isinstance(receipt, dict) or not receipt.get("is_effective", True):
            continue
        if relay_evidence_check(receipt):
            polluted.append(str(receipt.get("task_id") or f"result-{index}"))
    if not polluted:
        return []
    return [
        {
            "code": INFRA_POLLUTION,
            "trial_count": len(polluted),
            "trial_ids": polluted[:10],
            "message": (
                f"Infrastructure evidence on {len(polluted)} trial(s): the relay recorded "
                "upstream failures and the agent ended on an exception, so the reward measures "
                "an interrupted run rather than the model. Such a trial is classified "
                "call_failure and its reward stays out of the mean (ADR 0061)."
            ),
        }
    ]


# --- text evidence ----------------------------------------------------------

# `text` is matched as a lowercase substring, `sole` against the whole message,
# `statuses` through the guards below. Empty `roles` means every role.
PATTERNS = {
    "CR-31": {
        "roles": ("user",),
        "text": ("max_output_tokens", "output token limit", "content was filtered"),
    },
    "CR-33": {
        "roles": ("assistant",),
        "text": (
            "content_filter",
            "model service unreachable",
            "upstream connect error",
            "connection reset",
            "rate limit",
        ),
        "statuses": ("429", "500", "502", "503", "504"),
    },
    "CR-30": {
        "roles": (),
        "text": ("[cleared by context management]", "dummy_tool"),
        "sole": ("please continue.",),
    },
}

# What a gateway or provider writes next to the code it returned. Requiring one
# of these right after the number is what separates "503 Service Unavailable"
# from `if status == 503: raise RuntimeError`, which the audit found far more of.
_STATUS_REASON = (
    "service",
    "bad gateway",
    "gateway",
    "unavailable",
    "too many",
    "internal server",
    "server error",
    "upstream",
    "overloaded",
    "temporarily",
    "timeout",
    "unreachable",
)
# Context that makes the same digits a port, a line, a column or a version.
_NOT_A_STATUS = re.compile(
    r"[:.]$|\b(?:port|ports|line|lines|row|rows|column|col|offset|index)\s+$", re.IGNORECASE
)
_FENCE = re.compile(r"```")
_REASON_WINDOW = 24
_DETAIL_WINDOW = 48


def patterns_checked():
    """Every pattern the text scan looks for, named for the export manifest (A7)."""
    labels = []
    for check, spec in PATTERNS.items():
        labels += [f"{check}:{needle}" for needle in spec.get("text", ())]
        labels += [f"{check}:sole:{needle}" for needle in spec.get("sole", ())]
        labels += [f"{check}:status:{status}" for status in spec.get("statuses", ())]
    return labels


def _content(message):
    """Text of a Chat content field, or None when there is no text to scan."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    parts = [
        part["text"]
        for part in content
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
    ]
    return "\n".join(parts) if parts else None


def _mask_code(text):
    """Blank fenced code blocks, keeping length so the guards see true context.

    An unterminated fence masks the rest of the message: a half-written block is
    still code the agent typed, and withholding it costs a finding rather than
    inventing one.
    """
    parts, inside, position = [], False, 0
    for fence in _FENCE.finditer(text):
        chunk = text[position : fence.start()]
        parts.append(" " * len(chunk) if inside else chunk)
        parts.append("   ")
        inside = not inside
        position = fence.end()
    tail = text[position:]
    parts.append(" " * len(tail) if inside else tail)
    return "".join(parts)


def _status_evidence(text, status):
    """The gateway answer this status code is part of, or None when it is not one."""
    for match in re.finditer(rf"\b{status}\b", text):
        before = text[: match.start()]
        if _NOT_A_STATUS.search(before[-_REASON_WINDOW:]):
            continue
        after = text[match.end() : match.end() + _REASON_WINDOW].lower()
        if any(reason in after for reason in _STATUS_REASON):
            return text[match.start() : match.end() + _DETAIL_WINDOW].strip()
    return None


def text_evidence_check(messages):
    """CR-30/31/33 findings in one reconstructed conversation, in message order.

    The input is the message list the exporter built (``build_conversation``),
    never the raw capture lines: those carry SSE deltas and prefix dedup, so a
    grep over them misses turns that reconstruct fine.
    """
    findings = []
    for index, message in enumerate(messages or []):
        if not isinstance(message, dict):
            continue
        content = _content(message)
        if content is None:
            continue
        masked = _mask_code(content).lower()
        sole = content.strip().lower()
        for check, spec in PATTERNS.items():
            roles = spec.get("roles") or ()
            if roles and message.get("role") not in roles:
                continue
            for needle in spec.get("text", ()):
                if needle in masked:
                    findings.append({"check": check, "detail": needle, "message_index": index})
            for needle in spec.get("sole", ()):
                if sole == needle:
                    findings.append({"check": check, "detail": needle, "message_index": index})
            for status in spec.get("statuses", ()):
                detail = _status_evidence(masked, status)
                if detail is not None:
                    findings.append({"check": check, "detail": detail, "message_index": index})
    return findings
