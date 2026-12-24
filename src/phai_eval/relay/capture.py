"""Per-call evidence, timed at the upstream HTTP boundary."""

import json
import os
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from time import time

from phai_eval.sdk.chat_stream import ChatStreamError, SSEDecoder
from phai_eval.sdk.hooks import HOOK_HISTORY_LIMIT, HookEvidence
from phai_eval.sdk.stream_timing import CallTiming, TimingSummary, image_stats
from phai_eval.sdk.wire_codec import (
    DeltaLegEncoder,
    ImageRefTable,
    json_equal,
    materialize_chat_sse,
)

MODEL_CAPTURE_FILE = ".phai-model-capture.jsonl"
_BODY_LIMIT = 256 * 1024 * 1024


def _now():
    return datetime.now(UTC).isoformat()


class _Outcomes:
    def __init__(self):
        self.forwarded = self.rejected = self.blocked = self.translated = 0
        self.translation_failures = Counter()
        self.statuses = Counter()
        self.failures = deque(maxlen=HOOK_HISTORY_LIMIT)
        self.failure_counts = Counter()
        self.connection_failure = False

    def receipt(self):
        return {
            "status": "used",
            "forwarded_requests": self.forwarded,
            "rejected_requests": self.rejected,
            "blocked_requests": self.blocked,
            "translated_requests": self.translated,
            "translation_failure_counts": dict(self.translation_failures),
            "upstream_status_counts": dict(self.statuses),
            "upstream_failure_counts": dict(self.failure_counts),
            "final_failure_counts": dict(self.failure_counts),
            "upstream_failures": list(self.failures),
            "connection_failure": self.connection_failure,
        }


class ModelRelayCapture:
    """A single writer can be shared by listeners on different interfaces."""

    def __init__(self, path: Path | str | None, source, *, enabled: bool = True):
        self.path = Path(path) if enabled and path is not None else None
        images = ImageRefTable()
        self._harness = DeltaLegEncoder(images)
        self._upstream = DeltaLegEncoder(images)
        self.source = source
        self._lock = Lock()
        self._seq = 0
        self._inflight = set()
        self._outcomes = defaultdict(_Outcomes)
        self.hooks = HookEvidence()
        self._summary = defaultdict(TimingSummary)
        self._role_calls = Counter()
        self._usage = defaultdict(Counter)
        self._calls = 0
        self.truncated = False
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                self.truncated = True

    def _summaries(self, role):
        yield self._outcomes[None]
        if role is not None:
            yield self._outcomes[role]

    def reject(self, role, *, blocked=False):
        with self._lock:
            for counts in self._summaries(role):
                counts.rejected += 1
                counts.blocked += int(blocked)

    def translation(self, role, failure=None):
        with self._lock:
            for counts in self._summaries(role):
                if failure:
                    counts.translation_failures[failure] += 1
                else:
                    counts.translated += 1

    def register_role(self, role):
        with self._lock:
            self._outcomes.setdefault(role, _Outcomes())

    def role_receipt(self, role):
        with self._lock:
            if role not in self._outcomes:
                return None
            summary = {
                **self._outcomes[role].receipt(),
                "usage": dict(self._usage.get(role, {})),
                "usage_available": bool(self._usage.get(role)),
                "timing": self._summary[role].receipt(),
            }
            if self.path is not None:
                summary.update(
                    capture_calls=self._role_calls[role], capture_truncated=self.truncated
                )
            return summary

    def begin(self, role, endpoint, agent, body, protocol, request, dropped):
        with self._lock:
            for counts in self._summaries(role):
                counts.forwarded += 1
            self._seq += 1
            call = _Call(self._seq, role, endpoint, agent, protocol, dropped)
            # Allocate both legs under the sequence lock, before either listener can
            # start another call. Completion order must never choose a delta base.
            if self.path is not None and not self.truncated:
                self._inflight.add(call.seq)
                try:
                    call.harness.update(self._harness.encode(call.seq, body))
                    if agent != protocol or not json_equal(body, request):
                        call.upstream["request_delta"] = self._upstream.encode(call.seq, request)
                    call.recording = True
                except Exception:  # noqa: BLE001 - optional evidence cannot interrupt a call
                    self._truncate("internal_error")
        # Capture and lock contention are not provider time.
        count, size = image_stats(request)
        call.timing = CallTiming(protocol.name, image_count=count, image_bytes=size)
        return call

    def finalize(self, call, complete, *, transport_error=None, connection_failure=False):
        complete = complete or call.terminated
        row = call.record(complete)
        failure = None
        if transport_error or (call.status is not None and not 200 <= call.status < 300):
            failure = self.source.redact_json(call.failure(transport_error))
        with self._lock:
            for counts in self._summaries(call.role):
                if call.status is not None:
                    counts.statuses[str(call.status)] += 1
                if call.status is not None or transport_error:
                    counts.connection_failure = connection_failure
                if failure:
                    counts.failures.append(failure)
                    counts.failure_counts[str(failure["status"])] += 1
            self._summary[None].add(row["timing"], complete=complete)
            self._summary[call.role].add(row["timing"], complete=complete)
            self._usage[call.role].update(call.usage)
            if self.truncated:
                return
            if self.path is not None:
                try:
                    self._append(self.source.redact_json(row))
                    self._inflight.discard(call.seq)
                except Exception:  # noqa: BLE001 - keep accounting after a recording failure
                    self._truncate("io_error")
                    return
                self._calls += 1
                self._role_calls[call.role] += 1

    def _append(self, row):
        line = json.dumps(row, ensure_ascii=False).encode() + b"\n"
        flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW
        with os.fdopen(os.open(self.path, flags, 0o600), "ab", buffering=0) as out:
            written = out.write(line)
            if written != len(line):
                out.truncate(out.tell() - written)
                raise OSError("short capture write")

    def _truncate(self, reason):
        self.truncated = True
        # All outstanding calls are dropped. Later completions already on disk
        # may depend on the earliest one, even if it was the first call.
        cutoff = min(self._inflight, default=self._seq + 1)
        self._inflight.clear()
        try:
            self._append({"truncated_at": cutoff, "reason": reason})
        except Exception:  # noqa: BLE001 - the marker can fail for the same reason
            pass

    def receipt(self):
        with self._lock:
            return {
                **self._outcomes[None].receipt(),
                **self.source.redact_json(self.hooks.receipt()),
                "calls": self._calls,
                "usage": {role: dict(usage) for role, usage in self._usage.items()},
                "stream_timing": self._summary[None].receipt(),
                "truncated": self.truncated,
            }


class _Call:
    def __init__(self, seq, role, endpoint, agent, protocol, dropped):
        self.protocol = protocol
        self.started_at = _now()
        self.seq, self.role = seq, role
        self.harness = {"endpoint": endpoint, "protocol": agent.name}
        self.upstream = {"endpoint": protocol.request_path, "protocol": protocol.name}
        self.recording = False
        self.dropped = dropped
        self.stream = False
        self.terminated = False
        self.status = None
        self.provider_code = None
        self.usage = {}
        self.body = bytearray()
        self.decoder = SSEDecoder()
        self.timing: CallTiming

    def _observe(self, raw):
        if (
            self.stream
            and self.protocol.stream_done_marker
            and raw.strip() == self.protocol.stream_done_marker.encode()
        ):
            self.terminated = True
            return
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            return
        if isinstance(data, dict) and self.status and self.status >= 400:
            response = data.get("response")
            nested = response.get("error") if isinstance(response, dict) else None
            for error in (data.get("error"), nested, data):
                if isinstance(error, dict):
                    code = error.get("code") or error.get("type")
                    if isinstance(code, str):
                        self.provider_code = code
                        break
        usage = self.protocol.usage(data)
        if self.protocol.usage_merge_mode == "accumulate":
            self.usage.update(usage)
            if "prompt" in self.usage and "completion" in self.usage:
                self.usage["total"] = self.usage["prompt"] + self.usage["completion"]
        elif usage:
            self.usage = usage

    def feed(self, block):
        if self.stream:
            self.timing.feed(block)
            if self.decoder is not None:
                try:
                    for event in self.decoder.feed(block):
                        self._observe(event)
                except ChatStreamError:
                    self.decoder = None
            if not self.recording:
                return
        if len(self.body) + len(block) > _BODY_LIMIT:
            self.upstream["body_truncated"] = True
        elif not self.upstream.get("body_truncated"):
            self.body.extend(block)

    def failure(self, transport_error):
        return {
            "status": self.status if self.status and self.status >= 300 else 502,
            "path": self.protocol.request_path,
            "at": time(),
            "provider_code": self.provider_code,
            "transport_error": transport_error,
        }

    def record(self, complete):
        if not self.stream and complete:
            self._observe(self.body)
        timing = self.timing.finish(
            stream=self.stream,
            prompt_tokens=self.usage.get("prompt"),
            completion_tokens=self.usage.get("completion"),
        )
        if self.recording:
            body = self.body.decode("utf8", "replace")
            try:
                body, kind = materialize_chat_sse(
                    body,
                    protocol=self.protocol.name,
                    stream=self.stream,
                    complete=complete,
                    status=self.status,
                    body_truncated=self.upstream.get("body_truncated", False),
                )
            except Exception:  # noqa: BLE001 - retain raw evidence on an assembler fault
                kind = None
            self.upstream.update(
                status=self.status, stream=self.stream, complete=complete, body=body
            )
            if kind:
                self.upstream["body_format"] = kind
        return {
            "seq": self.seq,
            "role": self.role,
            "started_at": self.started_at,
            "ended_at": _now(),
            "harness": self.harness,
            "upstream": self.upstream,
            "usage": self.usage,
            "first_token_at": self.timing.first_token_at,
            "timing": timing,
            "translation_dropped": self.dropped,
        }
