"""Attribute a timed-out task to the stream's throughput or to the model's own pace.

A timeout alone does not say whose fault it was. The same wall clock runs out when
a provider decodes at 40 tok/s as when a model needs more steps than the budget
allows, and only the first is worth retrying: the second would produce the same
answer again. The recorded stream timing is what separates them.

Two rules follow from that, and they are not symmetric:

- A task that answered inside its budget keeps its score however slowly it
  streamed. Slowness that cost nothing measurable is visible here as
  ``completed_slow_count`` and never as a retry.
- A task that *ended on a timeout* is split by the speed the stream actually
  reached. Below the floor it is infrastructure pollution (``slow_stream_timeout``,
  retryable); at or above it the budget was the model's to spend
  (``normal_speed_timeout``, not retryable).

Harbor makes the second rule necessary rather than cosmetic: when
``AgentTimeoutError`` interrupts a trial the verifier still grades the workspace
it was left, and often writes ``reward = 0.0``. Without a rule outranking that
reward, a provider that streamed at 40 tok/s is recorded as a model that scored
zero. This is the same shape as the relay evidence rule (ADR 0061) and sits with
it among the infrastructure rules in ``classify``.

Every read here is defensive. Timing summaries are written by the stream
recorders; every Run from before them has none, and a receipt without timing
keeps exactly the classification it always had.

A native package shares one Run-scoped relay, so that relay's counters describe
the Run and not any one task -- the exclusion ``relay_evidence_check`` makes for
the same reason. A native task's own evidence is therefore its harness-reported
``stream_timing``; the Run-scoped relay timing is used only for the Run summary,
where it is the whole population and its percentiles are exact. Bundled native
trials reach this module one at a time through ``classify``, so a trial carrying
its own ``stream_timing`` is attributed like any other receipt.
"""

from math import isfinite

from phai_eval.contracts.base.benchmark_types import is_native

# The stream-speed floor. Below either bound a timeout is the transport's, not
# the model's: no deployment this platform evaluates against decodes an answer
# this slowly or waits this long for its first token when it is healthy.
DEFAULT_MIN_DECODE_TPS = 100.0
DEFAULT_MAX_TTFT_MS = 60_000.0

SLOW_STREAM_TIMEOUT = "slow_stream_timeout"
NORMAL_SPEED_TIMEOUT = "normal_speed_timeout"

# What a Harbor receipt looks like when the agent's clock, not its answer, ended
# the trial. `timeout_unknown_phase` and `read_timeout` are transport diagnostics
# the relay records; both already classify as call failures, so naming them here
# only attributes them, never promotes them.
_HARBOR_TIMEOUT_EXCEPTIONS = frozenset({"AgentTimeoutError", "TimeoutError"})
_HARBOR_TIMEOUT_FAILURES = frozenset(
    {"agent_timeout", "provider_timeout", "read_timeout", "timeout_unknown_phase"}
)
# Native packages declare their own failure vocabulary; `error.type` carries the
# client exception the package saw.
_NATIVE_TIMEOUT_FAILURES = frozenset({"agent_timeout", "provider_timeout"})
_NATIVE_TIMEOUT_ERRORS = frozenset(
    {"TimeoutError", "ReadTimeout", "PoolTimeout", "ConnectTimeout", "APITimeoutError"}
)

COUNTERS = ("total_requests", "completed_requests", "streamed_requests", "image_bytes_total")
# The summary renames `image_requests`: every Run surface calls these multimodal.
MM_REQUESTS = "image_requests"
RATES = ("decode_tps_p50", "decode_tps_p10", "e2e_tps_mean", "ttft_p50_ms", "ttft_p95_ms")
# Diagnostics a retry plan shows beside the reason, so the operator sees the
# measurement the decision was made on rather than having to trust the label.
DIAGNOSTICS = ("decode_tps_p50", "decode_tps_p10", "ttft_p95_ms")
# Every count a Run or a subset reports: how many answered slowly but in time,
# and how the timeouts split once attributed.
TIMEOUT_COUNTS = (
    "completed_slow_count",
    "timeouts_total",
    "timeouts_slow_stream",
    "timeouts_normal_speed",
)
SUBSET_FIELDS = (*TIMEOUT_COUNTS, "decode_tps_p50")


def number(value):
    """A finite numeric scalar, or None for anything else -- including ``bool``."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    value = float(value)
    return value if isfinite(value) else None


def _timing(value):
    return value if isinstance(value, dict) else None


def task_timing(receipt):
    """The stream timing this one task recorded, or None when it recorded none."""
    if not isinstance(receipt, dict):
        return None
    if is_native(receipt):
        return _timing(receipt.get("stream_timing"))
    return _timing((receipt.get("model_relay") or {}).get("timing"))


def has_evidence(timing):
    """Whether a timing summary carries a speed-attribution observation.

    Recorders emit zero integer counters (including ``streamed_requests: 0``)
    and ``None`` rates when no stream speed was measured; those summaries say
    nothing about speed and must leave timeouts unattributed rather than
    labeling them ``normal_speed_timeout``.
    """
    if not isinstance(timing, dict):
        return False
    total = number(timing.get("total_requests"))
    completed = number(timing.get("completed_requests"))
    return bool(
        (completed == 0 and total is not None and total > 0)
        or number(timing.get("decode_tps_p50")) is not None
        or number(timing.get("ttft_p95_ms")) is not None
    )


def slow_stream(timing):
    """Whether this timing fails the stream-speed floor.

    Three independent ways to fail it: nothing ever completed, the median decode
    rate sat below the floor, or the tail wait for a first token exceeded the
    ceiling. A missing measurement is not a failure -- only a measured one is.
    """
    total = number(timing.get("total_requests"))
    completed = number(timing.get("completed_requests"))
    decode = number(timing.get("decode_tps_p50"))
    ttft = number(timing.get("ttft_p95_ms"))
    return bool(
        (completed == 0 and total is not None and total > 0)
        or (decode is not None and decode < DEFAULT_MIN_DECODE_TPS)
        or (ttft is not None and ttft > DEFAULT_MAX_TTFT_MS)
    )


def timed_out(receipt):
    """Whether the clock, rather than an answer or another fault, ended this task."""
    if not isinstance(receipt, dict):
        return False
    if is_native(receipt):
        # A scored native task finished and was graded; a residual timeout
        # error from an earlier retried attempt must never demote it.
        if receipt.get("native_status") == "scored" or (
            receipt.get("native_status") is None and receipt.get("status") == "scored"
        ):
            return False
        error = receipt.get("error")
        error_type = error.get("type") if isinstance(error, dict) else None
        return (
            receipt.get("failure_category") in _NATIVE_TIMEOUT_FAILURES
            or error_type in _NATIVE_TIMEOUT_ERRORS
        )
    exception = ((receipt.get("result") or {}).get("exception_info") or {}).get("exception_type")
    return (
        exception in _HARBOR_TIMEOUT_EXCEPTIONS
        or receipt.get("agent_exception_type") in _HARBOR_TIMEOUT_EXCEPTIONS
        or receipt.get("execution_outcome") == "agent_timeout"
        or receipt.get("failure_category") in _HARBOR_TIMEOUT_FAILURES
    )


def timeout_attribution(receipt):
    """Why a timed-out task ran out of time, with the measurement that decided it.

    None when the task did not time out, or timed out without recording any
    timing: an unmeasured timeout is left unattributed rather than guessed at.
    """
    timing = task_timing(receipt)
    if not timed_out(receipt) or timing is None or not has_evidence(timing):
        return None
    reason = SLOW_STREAM_TIMEOUT if slow_stream(timing) else NORMAL_SPEED_TIMEOUT
    measured = {key: value for key in DIAGNOSTICS if (value := number(timing.get(key))) is not None}
    for key in ("completed_requests", "total_requests"):
        if (value := number(timing.get(key))) is not None:
            measured[key] = int(value)
    return {"reason": reason, **measured}


def is_slow_stream_timeout(receipt):
    """The classifier's question: did the transport, not the model, spend the budget?"""
    attribution = timeout_attribution(receipt)
    return attribution is not None and attribution["reason"] == SLOW_STREAM_TIMEOUT


def completed_slow(receipt):
    """A task that answered inside its budget at a decode rate below the floor.

    Reported, never retried: the measurement that matters is whether the answer
    arrived, and it did.
    """
    timing = task_timing(receipt)
    if timed_out(receipt) or timing is None or not has_evidence(timing):
        return False
    decode = number(timing.get("decode_tps_p50"))
    return decode is not None and decode < DEFAULT_MIN_DECODE_TPS


def _weight(timing):
    """How many requests a summary's percentiles describe."""
    for key in ("completed_requests", "total_requests"):
        value = number(timing.get(key))
        if value is not None and value > 0:
            return value
    return 1.0


def _accumulate(timings):
    """Sum the counters and estimate the Run's rates from the per-part ones.

    Counts add exactly. Percentiles do not: a per-request percentile cannot be
    recovered from per-part summaries, so each rate is the request-weighted mean
    of the parts that measured it -- an estimate, and the only one these inputs
    support. With a single part (a Run-scoped relay) it is that part's own exact
    value.
    """
    counters = dict.fromkeys((*COUNTERS, MM_REQUESTS), 0)
    for timing in timings:
        for field in counters:
            value = number(timing.get(field))
            if value is not None and value > 0:
                counters[field] += int(value)
    rates = {}
    for key in RATES:
        weighted = [
            (value, _weight(timing))
            for timing in timings
            if (value := number(timing.get(key))) is not None
        ]
        total = sum(weight for _, weight in weighted)
        rates[key] = (
            round(sum(value * weight for value, weight in weighted) / total, 3) if total else None
        )
    return {
        "total_requests": counters["total_requests"],
        "completed_requests": counters["completed_requests"],
        "streamed_requests": counters["streamed_requests"],
        "mm_requests": counters[MM_REQUESTS],
        "image_bytes_total": counters["image_bytes_total"],
        **rates,
    }


def run_timings(detail):
    """Every timing summary for this Run, and which recorder supplied them.

    Run-scoped relays supersede per-task counters, as token totals do: the same
    requests reach both, so reading each would count them twice. ``harness``
    means at least one part came from a package's own recorder rather than the
    relay, the same meaning the token source has.
    """
    detail = detail if isinstance(detail, dict) else {}
    relays = [
        timing
        for relay in (detail.get("model_relays") or {}).values()
        if isinstance(relay, dict) and (timing := _timing(relay.get("timing"))) is not None
    ]
    if relays:
        return relays, "relay"
    timings, sources = [], set()
    for receipt in detail.get("results") or []:
        if not isinstance(receipt, dict):
            continue
        timing = task_timing(receipt)
        if timing is None:
            continue
        timings.append(timing)
        sources.add("harness" if is_native(receipt) else "relay")
    source = "harness" if "harness" in sources else "relay" if sources else None
    return timings, source


def _attribution_key(receipt):
    """The counter a task belongs in, or None when it is neither timed out nor slow."""
    attribution = timeout_attribution(receipt)
    if attribution is not None:
        return (
            "timeouts_slow_stream"
            if attribution["reason"] == SLOW_STREAM_TIMEOUT
            else "timeouts_normal_speed"
        )
    return None


def summarize_run_stream(detail, score_rows=()):
    """One Run's stream speed and the timeout split it explains, overall and per subset.

    ``timeouts_total`` counts every timed-out task, including ones that recorded
    no timing; those are in neither attributed bucket, so a remainder is an
    honest "timed out, unmeasured" rather than a guess. ``completed_slow_count``
    needs the score rows, because only a row says whether a task that answered
    slowly was also scored.
    """
    detail = detail if isinstance(detail, dict) else {}
    scored = {
        row.get("task_id")
        for row in score_rows or ()
        if isinstance(row, dict) and row.get("category") == "scored"
    }
    timings, source = run_timings(detail)
    counts = {key: 0 for key in TIMEOUT_COUNTS}
    subsets, subset_timings = {}, {}
    for receipt in detail.get("results") or []:
        if not isinstance(receipt, dict):
            continue
        subset = receipt.get("subset")
        scopes = [counts]
        if subset is not None:
            scopes.append(subsets.setdefault(subset, {key: 0 for key in TIMEOUT_COUNTS}))
            timing = task_timing(receipt)
            if timing is not None:
                subset_timings.setdefault(subset, []).append(timing)
        keys = []
        if timed_out(receipt):
            keys = ["timeouts_total", *filter(None, [_attribution_key(receipt)])]
        elif receipt.get("task_id") in scored and completed_slow(receipt):
            keys = ["completed_slow_count"]
        for scope in scopes:
            for key in keys:
                scope[key] += 1
    # The floor travels with the numbers it judged: a notification card sits in
    # the `notify` layer and cannot import this module, and a stored snapshot
    # outlives any later change to the default.
    summary = {
        "source": source,
        **_accumulate(timings),
        **counts,
        "min_decode_tps": DEFAULT_MIN_DECODE_TPS,
    }
    if subsets:
        summary["by_subset"] = {
            name: {
                **scope,
                "decode_tps_p50": _accumulate(subset_timings.get(name, []))["decode_tps_p50"],
            }
            for name, scope in sorted(subsets.items())
        }
    return summary
