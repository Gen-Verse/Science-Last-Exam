"""Evidence that a Harbor agent never obtained usable platform model access."""

DEFAULT_AGENT_START_MAX_RETRIES = 2

# Upstream answers the platform's own account caused, never the agent's prompt:
# the provider declined to serve the request before producing any completion.
BLOCKED_UPSTREAM_STATUSES = frozenset({"401", "402"})

# Statuses a provider also returns for transient reasons count as blocked only
# when the provider itself named a billing or credential cause. Keep this to
# codes observed in a receipt: a code a provider sends with 429 would make an
# ordinary rate limit read as a block.
BLOCKED_PROVIDER_CODES = frozenset({"auth_unavailable", "billing_error"})


def _blocked_statuses(relay):
    """Status keys whose failures this relay's evidence attributes to billing or auth."""
    statuses = set(BLOCKED_UPSTREAM_STATUSES)
    for row in relay.get("upstream_failures") or []:
        if isinstance(row, dict) and row.get("provider_code") in BLOCKED_PROVIDER_CODES:
            statuses.add(str(row.get("status")))
    return statuses


def blocked_upstream_requests(receipt):
    """How many upstream answers a billing or auth block explains; missing is zero.

    ``upstream_status_counts`` records one key per answered request, so a
    provider that refuses on credentials or payment is visible even when the
    agent went on to raise its own exception.
    """
    relay = receipt.get("model_relay") or {}
    counts = relay.get("upstream_status_counts")
    if relay.get("status") != "used" or not isinstance(counts, dict):
        return 0
    blocked = _blocked_statuses(relay)
    return sum(
        count
        for status, count in counts.items()
        if str(status) in blocked and type(count) is int and count > 0
    )


def last_upstream_failure_blocked(receipt):
    """The most recent provider failure this relay recorded was a block.

    ``upstream_failures`` is appended in order and bounded to the latest rows,
    so its tail is the last provider answer the trial saw fail. An agent whose
    own exception follows that row was still holding a blocked model.

    A recovery leaves no row of its own, so this cannot see one. Callers pair
    it with an agent exception, which excludes a trial that recovered and
    finished; a trial that recovered and then failed for its own reason is
    read as blocked. That direction withholds an interrupted trial from the
    mean rather than scoring the workspace a block left behind.
    """
    relay = receipt.get("model_relay") or {}
    if relay.get("status") != "used":
        return False
    rows = [row for row in relay.get("upstream_failures") or [] if isinstance(row, dict)]
    if not rows:
        return False
    return (
        str(rows[-1].get("status")) in BLOCKED_UPSTREAM_STATUSES
        or rows[-1].get("provider_code") in BLOCKED_PROVIDER_CODES
    )


def all_upstream_requests_blocked(receipt):
    """Every request this trial forwarded came back as a billing or auth block.

    ``forwarded_requests`` counts sends and ``upstream_status_counts`` counts
    answers. Requiring the two to agree rules out a transport failure, a
    rate-limit re-send, and a request still in flight when the receipt was
    written: in each of those the agent's own access is not what the statuses
    describe. A translation failure stops a request before the forwarded leg,
    so it would leave the same counts behind without proving the same cause.
    """
    relay = receipt.get("model_relay") or {}
    counts = relay.get("upstream_status_counts")
    forwarded = relay.get("forwarded_requests")
    if relay.get("status") != "used" or type(forwarded) is not int or forwarded <= 0:
        return False
    if not isinstance(counts, dict) or not counts:
        return False
    if any(type(count) is not int for count in counts.values()):
        return False
    if sum(counts.values()) != forwarded:
        return False
    if any((relay.get("translation_failure_counts") or {}).values()):
        return False
    blocked = _blocked_statuses(relay)
    return all(str(status) in blocked for status in counts)


def agent_did_not_start(receipt):
    """Require an agent exception and explicit relay evidence; missing is unknown.

    Token usage is optional and can be zero even after a request. The relay's
    forwarded_requests counts sends before awaiting upstream, including failures
    and cancellation. Replay keeps generation and formal trial evidence separate.

    A forwarded request only disproves a start when the provider answered it.
    An agent whose every request was refused for billing or credentials reached
    the relay but never reached a model, so it is held to the same conclusion.
    """
    if receipt.get("generation") is not None:
        return agent_did_not_start(receipt["generation"]) or agent_did_not_start(
            receipt.get("replay") or {}
        )
    exception = ((receipt.get("result") or {}).get("exception_info") or {}).get("exception_type")
    agent_exception = receipt.get("agent_exception_type")
    if receipt.get("failed_phase") == "agent_setup":
        agent_exception = exception
    relay = receipt.get("model_relay") or {}
    calls = relay.get("forwarded_requests")
    rejected = relay.get("rejected_requests")
    # Only relays with an agent protocol count translations; a request stopped
    # there never reaches the forwarded Chat leg.
    translated = relay.get("translated_requests", 0)
    if not (
        exception
        and agent_exception
        and relay.get("status") == "used"
        and type(rejected) is int
        and rejected == 0
    ):
        return False
    if type(calls) is int and calls == 0:
        return type(translated) is int and translated == 0
    return all_upstream_requests_blocked(receipt)


def capture_complete(receipt):
    """Whether this trial left a whole model-call capture (ADR 0059, ADR 0060).

    The relay writes both keys only when it attempted a capture, and raises
    ``capture_truncated`` when it stopped recording early: a capture directory
    it could not create, or a write that failed. A trial with neither key
    captured nothing, so an absent counter is never read as a complete capture
    of zero calls. A single record whose body hit the memory limit is marked in
    the capture file itself, which only the offline exporter reads.
    """
    relay = receipt.get("model_relay") or {}
    calls = relay.get("capture_calls")
    return type(calls) is int and calls > 0 and not relay.get("capture_truncated")


def setup_failure(result):
    """``agent_setup`` when the trial failed while installing or preparing its agent.

    Harbor skips the agent run and the verifier after a setup failure, so the
    model was never asked; such a task is an environment failure, not a score.
    ``result`` is a result document (``result.json``), not the Harbor model.
    """
    info = result.get("exception_info")
    if (info or {}).get("exception_type") == "ServiceStartError":
        return "environment_setup"
    if info is None or result.get("agent_setup") is None:
        return None
    return "agent_setup" if result.get("agent_execution") is None else None
