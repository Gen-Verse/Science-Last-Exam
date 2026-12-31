"""Per-call streaming timing and multimodal request accounting.

Shared by both model paths so one definition answers "how fast did this model
generate": native packages record it on their exchange recordings, and the
Harbor relay records it on every captured model call and in its receipt.

Why here and not under ``harness``: the relay (a loose ``execution`` module)
must not import the native ``harness`` package, which already imports it.

First-token detection reads the decoded SSE of whichever protocol the upstream
speaks and keeps no generated text: an event is tested and dropped, and the
scanner switches itself off once the first non-empty generated delta arrives,
so a long stream is parsed only up to its first token. An empty role-only
prelude chunk is not a token (``ttft_ms`` would otherwise measure the provider
acknowledging the request rather than generating).
"""

from __future__ import annotations

import json
import time
from collections import deque
from datetime import datetime, timezone

# Percentiles need their samples, so the per-call metrics are kept; the window
# bounds a long trial's memory while the counters below stay exact.
TIMING_SAMPLE_LIMIT = 4096
# One SSE event is parsed only while looking for the first token. A larger
# event is skipped rather than buffered: missing a token costs one ``ttft_ms``.
EVENT_LIMIT = 1024 * 1024
_IMAGE_MARKER = b"image"


def _now():
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def _b64_bytes(text, start):
    """Decoded length of base64 from ``start``, without copying the payload."""
    length = len(text) - start
    if length <= 0:
        return 0
    padding = 0
    for char in reversed(text[-2:]):
        if char != "=":
            break
        padding += 1
    return max(length * 3 // 4 - padding, 0)


def _data_url_bytes(url):
    """An inline ``data:`` image is bytes the request carried; a link is not."""
    if not url.startswith("data:"):
        return 0
    marker = url.find(";base64,")
    return 0 if marker < 0 else _b64_bytes(url, marker + 8)


def _image_part_bytes(part):
    """Estimated bytes of one image content part, or None when it is not one."""
    kind = part.get("type")
    if not isinstance(kind, str):
        return None
    if kind in {"image_url", "input_image"}:
        url = part.get("image_url")
        if isinstance(url, dict):
            url = url.get("url")
        if isinstance(url, str):
            return _data_url_bytes(url)
        # A Responses image may be an uploaded file instead of inline bytes.
        return 0 if part.get("file_id") or part.get("file_url") else None
    if kind == "image":
        source = part.get("source")
        if not isinstance(source, dict):
            return None
        data = source.get("data")
        if isinstance(data, str):
            return _b64_bytes(data, 0)
        url = source.get("url")
        return _data_url_bytes(url) if isinstance(url, str) else 0
    return None


def image_stats(payload, *, max_nodes=200_000, max_depth=32):
    """Count image parts and their bytes across the three request protocols.

    OpenAI ``image_url``, Anthropic ``image`` and Responses ``input_image`` all
    appear as content parts at protocol-specific depths, so the request is
    walked rather than indexed by one protocol's message shape. The walk never
    mutates or copies the payload: a base64 string is measured by its length.
    """
    if not isinstance(payload, (dict, list)):
        return 0, 0
    count, total, nodes = 0, 0, 0
    stack = [(payload, 0)]
    while stack:
        node, depth = stack.pop()
        nodes += 1
        if nodes > max_nodes:
            break
        if isinstance(node, dict):
            size = _image_part_bytes(node)
            if size is not None:
                count += 1
                total += size
                continue
            values = node.values()
        else:
            values = node
        if depth >= max_depth:
            continue
        for value in values:
            if isinstance(value, (dict, list)):
                stack.append((value, depth + 1))
    return count, total


def body_image_stats(content):
    """Image accounting for a request body still on the wire.

    The substring check keeps a text-only request from being parsed a second
    time; only a body that mentions an image is decoded.
    """
    try:
        if isinstance(content, (bytes, bytearray, memoryview)):
            raw = bytes(content)
            if _IMAGE_MARKER not in raw:
                return 0, 0
            return image_stats(json.loads(raw))
        if isinstance(content, str):
            if "image" not in content:
                return 0, 0
            return image_stats(json.loads(content))
        return image_stats(content)
    except (ValueError, TypeError, RecursionError):
        return 0, 0


def _chat_token(event):
    choices = event.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            continue
        if any(delta.get(key) for key in ("content", "reasoning_content", "reasoning", "refusal")):
            return True
        if delta.get("tool_calls") or delta.get("reasoning_details"):
            return True
    return False


def _messages_token(event):
    kind = event.get("type")
    if kind == "content_block_delta":
        delta = event.get("delta")
        if not isinstance(delta, dict):
            return False
        return any(delta.get(key) for key in ("text", "thinking", "partial_json", "signature"))
    if kind == "content_block_start":
        block = event.get("content_block")
        if not isinstance(block, dict):
            return False
        return any(block.get(key) for key in ("text", "thinking", "name", "input"))
    return False


def _responses_token(event):
    kind = event.get("type")
    if not isinstance(kind, str):
        return False
    if kind.endswith(".delta"):
        return bool(event.get("delta"))
    if kind == "response.output_item.added":
        item = event.get("item")
        return isinstance(item, dict) and bool(item.get("name") or item.get("arguments"))
    return False


def _gemini_token(event):
    candidates = event.get("candidates")
    if not isinstance(candidates, list):
        return False
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        content = candidate.get("content")
        if not isinstance(content, dict):
            continue
        parts = content.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if isinstance(part, dict) and (part.get("text") or part.get("functionCall")):
                return True
    return False


_TOKEN_TESTS = {
    "openai-chat": _chat_token,
    "anthropic-messages": _messages_token,
    "openai-responses": _responses_token,
    "google-gemini": _gemini_token,
}


class FirstTokenScanner:
    """Report the first decoded SSE event that carries generated output.

    Framing is whole blocks split on line ends rather than a byte loop: this
    runs on every response until its first token, so it stays off the hot path.
    """

    def __init__(self, protocol="openai-chat"):
        self._token = _TOKEN_TESTS.get(protocol, _chat_token)
        self._partial = b""
        self._skip = False
        self._data = []
        self._size = 0
        self.found = False

    def feed(self, block):
        """Return True on the block that carried the first generated token."""
        if self.found or not block:
            return False
        lines = (self._partial + bytes(block)).split(b"\n")
        self._partial = lines.pop()
        for line in lines:
            if self._skip:
                # The tail of a line already dropped for exceeding the limit.
                self._skip = False
                continue
            if self._line(line.rstrip(b"\r")):
                return True
        if len(self._partial) > EVENT_LIMIT:
            self._partial, self._skip = b"", True
        return False

    def _line(self, line):
        if not line:
            return bool(self._data) and self._event()
        if line.startswith(b"data:") and self._size < EVENT_LIMIT:
            payload = line[5:]
            self._data.append(payload[1:] if payload.startswith(b" ") else payload)
            self._size += len(payload)
        return False

    def _event(self):
        data, self._data, self._size = b"\n".join(self._data), [], 0
        if data == b"[DONE]":
            return False
        try:
            event = json.loads(data)
        except ValueError:
            return False
        if isinstance(event, dict) and self._token(event):
            self.found = True
            return True
        return False


def _count(value):
    """A token count only when the provider reported a real one."""
    return value if type(value) is int and value >= 0 else None


def timing(
    *,
    stream,
    e2e_ms,
    ttft_ms=None,
    decode_ms=None,
    prompt_tokens=None,
    completion_tokens=None,
    image_count=0,
    image_bytes=0,
):
    """The per-call timing dict every recorded model call carries.

    Token counts come from a provider's own usage report, so they are taken
    only when they are counts: a malformed one leaves the rates unknown rather
    than failing the call that reported it.
    """
    prompt_tokens, completion_tokens = _count(prompt_tokens), _count(completion_tokens)
    decode_tps = None
    if stream and decode_ms and decode_ms > 0 and completion_tokens:
        # The first token's arrival is TTFT, so decode speed measures the
        # tokens that followed it; a one-token answer has no interval of its own.
        tokens = completion_tokens - 1 if completion_tokens > 1 else completion_tokens
        decode_tps = tokens / (decode_ms / 1000.0)
    return {
        "stream": bool(stream),
        "ttft_ms": ttft_ms if stream else None,
        "decode_ms": decode_ms if stream else None,
        "e2e_ms": e2e_ms,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "decode_tps": decode_tps,
        "e2e_tps": (
            completion_tokens / (e2e_ms / 1000.0)
            if e2e_ms and e2e_ms > 0 and completion_tokens
            else None
        ),
        "image_count": image_count,
        "image_bytes": image_bytes,
    }


class CallTiming:
    """Measure one upstream call: send, first generated token, completion."""

    def __init__(
        self,
        protocol="openai-chat",
        *,
        image_count=0,
        image_bytes=0,
        clock=time.monotonic,
        now=_now,
    ):
        self._clock, self._now = clock, now
        self._scanner = FirstTokenScanner(protocol)
        self._started = clock()
        self._first = None
        self.image_count, self.image_bytes = image_count, image_bytes
        self.first_token_at = None

    def disable(self):
        """Stop looking for a token: this response is not an event stream."""
        self._scanner = None

    def feed(self, block):
        """Observe decoded response bytes; accounting never interrupts forwarding."""
        if self._first is not None or self._scanner is None:
            return
        try:
            if self._scanner.feed(block):
                self.mark_first_token()
        except Exception:  # noqa: BLE001 - a broken scan costs this call's ttft only
            self._scanner = None

    def mark_first_token(self):
        if self._first is None:
            self._first = self._clock()
            self.first_token_at = self._now()

    def finish(self, *, stream, prompt_tokens=None, completion_tokens=None):
        ended = self._clock()
        if not stream:
            # A whole-response answer has no first token of its own.
            self.first_token_at = None
        ttft = None if self._first is None else (self._first - self._started) * 1000.0
        return timing(
            stream=stream,
            ttft_ms=ttft,
            decode_ms=None if self._first is None else (ended - self._first) * 1000.0,
            e2e_ms=(ended - self._started) * 1000.0,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            image_count=self.image_count,
            image_bytes=self.image_bytes,
        )


def _percentile(values, fraction):
    if not values:
        return None
    data = sorted(values)
    if len(data) == 1:
        return float(data[0])
    position = (len(data) - 1) * fraction
    low = int(position)
    high = min(low + 1, len(data) - 1)
    return float(data[low] + (data[high] - data[low]) * (position - low))


class _Bucket:
    def __init__(self, limit):
        self.total = 0
        self.completed = 0
        self.streamed = 0
        self.image_requests = 0
        self.image_bytes = 0
        self.ttft = deque(maxlen=limit)
        self.decode_tps = deque(maxlen=limit)
        self.e2e_tps = deque(maxlen=limit)

    def add(self, row, *, complete):
        self.total += 1
        self.completed += bool(complete)
        self.streamed += bool(row.get("stream"))
        images = _count(row.get("image_count")) or 0
        if images > 0:
            self.image_requests += 1
        self.image_bytes += _count(row.get("image_bytes")) or 0
        for values, key in (
            (self.ttft, "ttft_ms"),
            (self.decode_tps, "decode_tps"),
            (self.e2e_tps, "e2e_tps"),
        ):
            value = row.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                values.append(float(value))

    def summary(self):
        return {
            "total_requests": self.total,
            "completed_requests": self.completed,
            "streamed_requests": self.streamed,
            "image_requests": self.image_requests,
            "image_bytes_total": self.image_bytes,
            "ttft_p50_ms": _percentile(self.ttft, 0.5),
            "ttft_p95_ms": _percentile(self.ttft, 0.95),
            "decode_tps_p50": _percentile(self.decode_tps, 0.5),
            "decode_tps_p10": _percentile(self.decode_tps, 0.1),
            "e2e_tps_mean": (sum(self.e2e_tps) / len(self.e2e_tps)) if self.e2e_tps else None,
        }


class TimingSummary:
    """Aggregate per-call timing, split by whether the request carried images.

    Counts are exact; the percentile samples are a bounded window, so a trial
    with more calls than ``limit`` reports percentiles over its most recent
    ones instead of growing without limit.
    """

    def __init__(self, *, limit=TIMING_SAMPLE_LIMIT):
        self._all = _Bucket(limit)
        self._text = _Bucket(limit)
        self._multimodal = _Bucket(limit)

    def add(self, row, *, complete=True):
        if not isinstance(row, dict):
            return
        self._all.add(row, complete=complete)
        images = _count(row.get("image_count")) or 0
        target = self._multimodal if images > 0 else self._text
        target.add(row, complete=complete)

    def receipt(self):
        """The aggregated summary; the same metric keys at all three levels."""
        return {
            **self._all.summary(),
            "text": self._text.summary(),
            "multimodal": self._multimodal.summary(),
        }


def summarize(rows):
    """Aggregate ``(timing, complete)`` pairs, as a receipt reader rebuilds them."""
    summary = TimingSummary()
    for row, complete in rows:
        summary.add(row, complete=complete)
    return summary.receipt()
