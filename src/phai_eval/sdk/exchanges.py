"""Standard-library, sample-scoped capture of Chat Completions wire JSON."""

import contextlib
import contextvars
import copy
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from phai_eval.sdk.atomic import atomic_json
from phai_eval.sdk.stream_timing import TimingSummary, image_stats, timing
from phai_eval.sdk.wire_codec import DeltaLegEncoder, load_exchanges

_TIMING_FIELDS = {"role", "started_at", "ended_at", "first_token_at", "timing", "error"}
_CURRENT = contextvars.ContextVar("native_exchange_recorder", default=None)


def current_recorder():
    """Return only the recorder activated in the current sample's context."""
    return _CURRENT.get()


def task_key(identifier):
    """Keep visible ASCII filenames up to 128 bytes; digest all other task IDs."""
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", identifier) and identifier != "private":
        return identifier
    return hashlib.sha256(identifier.encode()).hexdigest()


def _sample_paths(output, identifier, sample_index, *, capture_enabled=True):
    if type(sample_index) is not int or sample_index < 1:
        raise ValueError("sample_index must be a positive integer")
    relative = f"trajectories/{task_key(identifier)}/sample-{sample_index}.json"
    public = Path(output) / relative
    kind = "recording" if capture_enabled else "timing"
    return relative, public.with_name(f".{public.stem}.{kind}.json")


def _capture_enabled(override):
    return os.environ.get("PHAI_CAPTURE") != "off" if override is None else override


def recorded_trajectory(output, identifier, sample_index, *, capture_enabled=None):
    """Return the sample link when its recording exists, without loading history."""
    relative, recording = _sample_paths(output, identifier, sample_index)
    return relative if _capture_enabled(capture_enabled) and recording.is_file() else None


def _tokens(response, name):
    usage = response.get("usage") if isinstance(response, dict) else None
    value = usage.get(name) if isinstance(usage, dict) else None
    return value if type(value) is int else None


def task_stream_timing(output, identifier):
    """Aggregate one task's recorded agent calls across all of its samples.

    Legacy recordings carry no ``timing``; they are counted as requests whose
    metrics are unavailable rather than skipped, so the request totals still
    describe the task.
    """
    directory = Path(output) / "trajectories" / task_key(identifier)
    summary = TimingSummary()
    if directory.parent.is_symlink() or directory.is_symlink():
        return summary.receipt()
    seen = set()
    # A recording sorts before the timing file for the same sample.
    for recording in sorted(directory.glob(".sample-*.*.json")):
        match = re.fullmatch(r"\.sample-([0-9]+)\.(recording|timing)\.json", recording.name)
        if not match or match[1] in seen or recording.is_symlink() or not recording.is_file():
            continue
        try:
            exchanges = json.loads(recording.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(exchanges, list):
            continue
        seen.add(match[1])
        for exchange in exchanges:
            if not isinstance(exchange, dict) or exchange.get("role", "agent") != "agent":
                continue
            row = exchange.get("timing")
            summary.add(
                row if isinstance(row, dict) else {},
                complete="error" not in exchange,
            )
    return summary.receipt()


class ExchangeRecorder:
    """Append and atomically publish each completed call before returning to a package."""

    def __init__(self, output, identifier, sample_index, *, capture_enabled=None):
        self.capture_enabled = _capture_enabled(capture_enabled)
        self.relative, self.path = _sample_paths(
            output, identifier, sample_index, capture_enabled=self.capture_enabled
        )
        self._lock = threading.Lock()
        self._encoder = DeltaLegEncoder()
        self.exchanges = []
        if not self.path.exists():
            return
        raw = json.loads(self.path.read_text())
        if not isinstance(raw, list):
            raise ValueError("invalid exchange recording")
        # Replay through the same encoder so legacy images get definitions
        # before a new delta can reference them. Only finish publishes changes.
        items = load_exchanges(raw) if self.capture_enabled else raw
        for item in items:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("started_at"), str)
                or not isinstance(item.get("ended_at"), str)
                or (self.capture_enabled and not ("response" in item or "error" in item))
                or (not self.capture_enabled and not item.keys() <= _TIMING_FIELDS)
            ):
                raise ValueError("invalid exchange recording")
            if self.capture_enabled:
                item.pop("seq", None)
                self._encode(item, item.pop("request"))
            self.exchanges.append(item)

    def _encode(self, record, request):
        if self.exchanges:
            record["request_delta"] = self._encoder.encode(len(self.exchanges) + 1, request)
        else:
            record["request"] = self._encoder.encode_full(1, request)

    @property
    def trajectory(self):
        return self.relative if self.capture_enabled and self.exchanges else None

    @contextlib.contextmanager
    def activate(self):
        token = _CURRENT.set(self)
        try:
            yield self
        finally:
            _CURRENT.reset(token)

    @contextlib.contextmanager
    def call(self, request, *, role="agent"):
        """Capture a body (never headers); assign the received JSON to call.response."""
        call = self.begin(request, role=role)
        try:
            yield call
        except BaseException as exc:
            self.finish(call, error=exc)
            raise
        else:
            self.finish(call)

    def begin(self, request, *, role="agent"):
        """Open a call whose response arrives after the caller's own scope ends.

        A streamed response is only assembled once its body closes, which can
        be after the transport returned; ``call`` is this plus the scope.
        """
        return _Call(request, role)

    def finish(self, call, *, error=None):
        """Publish one call's record; the first finish for a call is the only one."""
        with self._lock:
            self._finish(call, error)

    def _finish(self, call, error):
        if call.finished:
            return
        call.finished = True
        record = {"started_at": call.started_at}
        if error is not None:
            record["error"] = {
                "type": type(error).__name__,
                "status": getattr(error, "status_code", None)
                or getattr(getattr(error, "response", None), "status_code", None),
            }
        elif self.capture_enabled:
            record["response"] = call.response
        record["ended_at"] = datetime.now(timezone.utc).isoformat()  # noqa: UP017
        record["role"] = call.role
        record["timing"] = call.timing()
        record["first_token_at"] = call.first_token_at
        if self.capture_enabled:
            self._encode(record, call.request)
        self.exchanges.append(record)
        atomic_json(self.path, self.exchanges)


class _Call:
    """One recorded call: its sent body, received JSON and generation timing.

    The recorder owns the clock, so a producer only reports that the first
    generated token arrived (``first_token``); TTFT is then measured from the
    same start as ``e2e_ms`` instead of from a second, independent stopwatch.
    """

    def __init__(self, request, role="agent"):
        self.request = copy.deepcopy(request)
        self.role = role
        self.response = None
        self.stream = False
        self.finished = False
        self.first_token_at = None
        self.started_at = datetime.now(timezone.utc).isoformat()  # noqa: UP017
        self._started = time.monotonic()
        self._first = None

    def first_token(self):
        """Stamp the arrival of the first non-empty generated delta, once."""
        if self._first is None:
            self._first = time.monotonic()
            self.first_token_at = datetime.now(timezone.utc).isoformat()  # noqa: UP017

    def timing(self):
        ended = time.monotonic()
        if not self.stream:
            self.first_token_at = None
        count, size = image_stats(self.request)
        return timing(
            stream=self.stream,
            ttft_ms=None if self._first is None else (self._first - self._started) * 1000.0,
            decode_ms=None if self._first is None else (ended - self._first) * 1000.0,
            e2e_ms=(ended - self._started) * 1000.0,
            prompt_tokens=_tokens(self.response, "prompt_tokens"),
            completion_tokens=_tokens(self.response, "completion_tokens"),
            image_count=count,
            image_bytes=size,
        )
