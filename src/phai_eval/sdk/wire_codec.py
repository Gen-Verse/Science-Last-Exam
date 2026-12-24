"""Trial-scoped request deltas and conservative Chat stream materialization.

Serialize encoder calls under the recorder lock. Share an image table between
legs, processing harness before upstream. Replay records in sequence order.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable

_TAG = "$phai_wire_codec"
_URI = re.compile(r"(data:[^;,]*;base64,)(.*)", re.DOTALL)
_IMAGE_TYPES = ("image", "input_image", "output_image", "image_url")


class CodecError(ValueError):
    """A capture cannot be expanded without inventing data."""


class CodecGap(CodecError):
    """A delta depends on missing history."""


def _images(value, transform):
    if isinstance(value, list):
        return [_images(item, transform) for item in value]
    if not isinstance(value, dict):
        return value
    result = {k: _images(v, transform) for k, v in value.items()}
    if result.get("type") in _IMAGE_TYPES:
        if "data" in result:
            result["data"] = transform(result["data"], False)
        source = result.get("source")
        if isinstance(source, dict) and "data" in source:
            source["data"] = transform(source["data"], False)
        for key in ("image_url", "url", "image"):
            field = result.get(key)
            if isinstance(field, dict) and "url" in field:
                field["url"] = transform(field["url"], True)
            elif key in result:
                result[key] = transform(field, True)
    return result


class ImageRefTable:
    """One per trial and direction. A sink returns the exporter's opaque ImageRef."""

    def __init__(self, sink: Callable[[str], object] | None = None):
        self._ids: dict[bytes, tuple[int, int]] = {}
        self._values: dict[int, object] = {}
        self._sink = sink

    def encode(self, seq: int, value):
        def replace(field, uri):
            if not isinstance(field, str):
                return field
            prefix, data = "", field
            if uri:
                match = _URI.fullmatch(field)
                if not match:
                    return field
                prefix, data = match.groups()
            # ADR 0013: the content key excludes the protocol-specific wrapper.
            key = hashlib.sha256(data.encode("utf-8", "surrogatepass")).digest()
            known = self._ids.get(key)
            if known is None:
                identifier = len(self._ids) + 1
                self._ids[key] = identifier, seq
                return {_TAG: "img_def", "id": identifier, "prefix": prefix, "data": data}
            identifier, defined = known
            if seq < defined:
                return field
            return {_TAG: "img_ref", "id": identifier, "prefix": prefix}

        return _images(value, replace)

    def decode(self, value):
        def restore(field, uri):
            if not isinstance(field, dict) or _TAG not in field:
                return field
            identifier, prefix = field.get("id"), field.get("prefix")
            if type(identifier) is not int or not isinstance(prefix, str):
                raise CodecError("invalid image id or prefix")
            if field[_TAG] == "img_def":
                if identifier in self._values:
                    raise CodecError(f"conflicting image definition {identifier}")
                data = field.get("data")
                if not isinstance(data, str):
                    raise CodecError("missing image payload")
                self._values[identifier] = data if self._sink is None else self._sink(data)
            elif field[_TAG] != "img_ref":
                raise CodecError("invalid image marker")
            if identifier not in self._values:
                raise CodecError(f"undefined image id {identifier}")
            stored = self._values[identifier]
            return prefix + stored if self._sink is None else stored

        return _images(value, restore)


def _as_reference(field, uri):
    if isinstance(field, dict) and field.get(_TAG) == "img_def":
        return {_TAG: "img_ref", "id": field["id"], "prefix": field["prefix"]}
    return field


def _is_reference(value):
    return isinstance(value, dict) and value.keys() == {"same_as"}


def _split(request):
    settings = request.copy()
    mk = next((k for k in ("messages", "input") if isinstance(settings.get(k), list)), None)
    sk = next((k for k in ("system", "instructions") if k in settings), None)
    # A literal with the reference shape belongs in settings.
    if sk and _is_reference(settings[sk]):
        sk = None
    tools_present = "tools" in settings and not _is_reference(settings["tools"])
    return {
        "messages_key": mk,
        "system_key": sk,
        "tools_present": tools_present,
        "messages": settings.pop(mk, []),
        "system": settings.pop(sk, None),
        "tools": settings.pop("tools") if tools_present else None,
        "settings": settings,
    }


def json_equal(a, b):
    """Python equates true, 1 and 1.0, which are distinct wire values."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(json_equal(x, y) for x, y in zip(a, b, strict=True))
    return a == b


class DeltaLegEncoder:
    def __init__(self, images: ImageRefTable | None = None):
        self.images = images or ImageRefTable()
        self.last_seq: int | None = None
        self._previous: dict = {}

    def encode_full(self, seq: int, request: dict) -> dict:
        """Seed Native history with a full request including its image definitions."""
        full = self.images.encode(seq, request)
        if self.last_seq is None or seq > self.last_seq:
            self._advance(seq, _split(full))
        return full

    def encode(self, seq: int, request: dict) -> dict:
        current = self.images.encode(seq, _split(request))
        delta = dict(current, base_seq=None, prefix=0)
        if self.last_seq is not None and seq <= self.last_seq:
            # Sorted replay must skip this checkpoint as a future base, too.
            delta["detached"] = True
            return delta
        if self.last_seq is not None:
            delta["base_seq"] = self.last_seq
            prefix = 0
            for old, new in zip(self._previous["messages"], current["messages"], strict=False):
                if not json_equal(old, new):
                    break
                prefix += 1
            delta.update(prefix=prefix, messages=current["messages"][prefix:])
            for key in ("system", "tools"):
                if current[key] is not None and json_equal(self._previous[key], current[key]):
                    delta[key] = {"same_as": self.last_seq}
        self._advance(seq, current)
        return delta

    def _advance(self, seq, current):
        self.last_seq = seq
        self._previous = _images(
            {k: current[k] for k in ("messages", "system", "tools")}, _as_reference
        )


def _join(parts):
    request = dict(parts["settings"])
    mk, sk = parts["messages_key"], parts["system_key"]
    if mk is not None:
        request[mk] = parts["messages"]
    if sk is not None:
        request[sk] = parts["system"]
    if parts["tools_present"]:
        request["tools"] = parts["tools"]
    return request


def _legacy_keys(parts, protocol):
    # Legacy split left scalar input in settings and normalized the list slot to [].
    settings = parts["settings"] if isinstance(parts["settings"], dict) else {}
    responses = protocol == "openai-responses" or (
        protocol is None and ("input" in settings or "instructions" in settings)
    )
    mk, sk = ("input", "instructions") if responses else ("messages", "system")
    parts.update(
        settings=settings,
        messages_key=None if mk in settings else mk,
        system_key=sk if parts["system"] is not None else None,
        tools_present=parts["tools"] is not None,
    )


def _validate_fields(delta, seq):
    for key, allowed in (
        ("messages_key", ("messages", "input")),
        ("system_key", ("system", "instructions")),
    ):
        if key not in delta or (delta[key] is not None and delta[key] not in allowed):
            raise CodecError(f"seq {seq} invalid {key}")
    if not isinstance(delta.get("tools_present"), bool):
        raise CodecError(f"seq {seq} invalid tools_present")
    if not isinstance(delta.get("settings"), dict):
        raise CodecError(f"seq {seq} invalid settings")


class DeltaLegDecoder:
    def __init__(self, images: ImageRefTable | None = None):
        self.images = images or ImageRefTable()
        self.last_seq: int | None = None
        self._previous: dict = {}
        self._legacy: dict = {}

    def _field(self, parts, key, seq, legacy):
        value = parts.get(key)
        if _is_reference(value):
            target = value["same_as"]
            if type(target) is int and target < seq:
                if legacy and (target, key) in self._legacy:
                    return self._legacy[target, key]
                if not legacy and target == parts["base_seq"] and self._previous[key] is not None:
                    return self._previous[key]
            raise CodecError(f"seq {seq} missing {key} predecessor {target}")
        if legacy and value is not None:
            self._legacy[seq, key] = value
        return value

    def decode(self, seq: int, record: dict) -> dict:
        """Accept a harness leg, upstream envelope or bare delta; treat outputs as immutable."""
        return _join(self.decode_parts(seq, record))

    def _prefix(self, seq, base, prefix):
        if base is not None:
            if type(base) is not int or base >= seq:
                raise CodecError(f"seq {seq} invalid base_seq {base}")
            if base != self.last_seq:
                raise CodecGap(f"seq {seq} missing predecessor {base}")
        previous = self._previous["messages"] if base is not None else []
        if type(prefix) is int and prefix > len(previous):
            raise CodecGap(f"seq {seq} invalid prefix {prefix} exceeds {len(previous)} recorded")
        if type(prefix) is not int or prefix < 0:
            raise CodecError(f"seq {seq} invalid prefix {prefix}")
        return previous[:prefix]

    def decode_parts(self, seq: int, record: dict) -> dict:
        """Expose the harness layout without joining and re-splitting legacy settings."""
        if "request" in record and "request_delta" in record:
            raise CodecError(f"seq {seq} ambiguous request")
        if "request" in record:
            request = self.images.decode(record["request"])
            if not isinstance(request, dict):
                raise CodecError(f"seq {seq} invalid full request")
            parts = _split(request)
            if self.last_seq is None or seq > self.last_seq:
                self.last_seq, self._previous = seq, parts
            return parts
        delta = record.get("request_delta", record)
        if not isinstance(delta, dict):
            raise CodecError(f"seq {seq} invalid delta")
        legacy = "base_seq" not in delta
        if legacy and "request_delta" in record:
            raise CodecError(f"seq {seq} missing base_seq")
        if not legacy:
            _validate_fields(delta, seq)
        base = delta.get("base_seq", self.last_seq)
        head = self._prefix(seq, base, delta.get("prefix", 0))
        if not isinstance(delta.get("messages"), list):
            raise CodecError(f"seq {seq} invalid messages")
        # Definition order is part of the codec, independent of envelope key order.
        parts = self.images.decode(
            {k: delta.get(k) for k in ("messages", "system", "tools", "settings")}
        )
        parts["base_seq"] = base
        parts["messages"] = head + parts["messages"]
        for key in ("system", "tools"):
            parts[key] = self._field(parts, key, seq, legacy)
        if legacy:
            _legacy_keys(parts, delta.get("protocol"))
        else:
            for key in ("messages_key", "system_key", "tools_present"):
                parts[key] = delta[key]
        if not delta.get("detached") and (self.last_seq is None or seq > self.last_seq):
            self.last_seq, self._previous = seq, parts
        return parts


def load_exchanges(raw_exchanges: list[dict]) -> list[dict]:
    """Native recordings use one-based array positions when seq is implicit."""
    if not isinstance(raw_exchanges, list):
        raise CodecError("invalid exchange recording")
    decoder = DeltaLegDecoder()
    expanded = []
    for position, raw in enumerate(raw_exchanges, 1):
        if not isinstance(raw, dict) or ("request" in raw) == ("request_delta" in raw):
            raise CodecError(f"invalid exchange at position {position}")
        seq = raw.get("seq", position)
        if type(seq) is not int:
            raise CodecError(f"invalid seq at position {position}")
        item = raw.copy()
        item["request"] = decoder.decode(seq, raw)
        item.pop("request_delta", None)
        expanded.append(item)
    return expanded


def _require(ok):
    if not ok:
        raise ValueError("outside Chat stream whitelist")


def _object(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _parse(text):
    value = json.loads(text, object_pairs_hook=_object, parse_constant=lambda _: _require(False))
    _require(isinstance(value, dict))
    return value


def _events(body):
    # Stage 1 parses each data line separately. splitlines would cut U+0085 in answers.
    done = False
    for line in body.split("\n"):
        line = line.strip()
        if not line or line.startswith(":"):
            continue
        _require(not done and line.startswith("data:"))
        payload = line[5:].strip()
        if payload == "[DONE]":
            done = True
        else:
            yield _parse(payload)
    _require(done)


def _consistent(dest, key, value):
    if value is not None:
        _require(key not in dest or dest[key] == value)
        dest[key] = value


def _tool_piece(calls, piece):
    _require(isinstance(piece, dict) and piece.keys() <= {"index", "id", "type", "function"})
    index = piece["index"]
    _require(type(index) is int and index >= 0)
    slot = calls.setdefault(index, {"type": "function", "function": {"arguments": []}})
    _consistent(slot, "type", piece.get("type"))
    _consistent(slot, "id", piece.get("id"))
    fn = piece["function"]
    _require(isinstance(fn, dict) and fn.keys() <= {"name", "arguments"})
    _consistent(slot["function"], "name", fn.get("name"))
    if fn.get("arguments") is not None:
        _require(isinstance(fn["arguments"], str))
        slot["function"]["arguments"].append(fn["arguments"])


def _tools(calls):
    result = []
    for index in range(len(calls)):
        call = calls[index]
        fn = call["function"]
        _require(isinstance(call["id"], str) and call["id"])
        _require(isinstance(fn["name"], str) and fn["name"])
        fn["arguments"] = "".join(fn["arguments"])
        _parse(fn["arguments"])
        result.append(call)
    return result


_METADATA = {"id", "model", "created", "system_fingerprint", "service_tier"}
_REASONING = {"reasoning", "reasoning_content"}
_STOP_KEYS = ("matched_stop", "stop_reason")


def _choice(event, response):
    _require(event.keys() <= _METADATA | {"choices", "usage", "object"})
    if "object" in event:
        kind = event["object"]
        _require(isinstance(kind, str) and kind.split(".") == ["chat", "completion", "chunk"])
        response["object"] = kind.removesuffix(".chunk")
    for key in _METADATA & event.keys():
        value = event[key]
        if value is not None:
            _require(type(value) is int if key == "created" else isinstance(value, str))
            _consistent(response, key, value)
    if event.get("usage") is not None:
        _require(isinstance(event["usage"], dict))
        _consistent(response, "usage", event["usage"])
    choices = event["choices"]
    if choices == []:
        _require(event.get("usage") is not None)
        return None
    _require(isinstance(choices, list) and len(choices) == 1)
    choice = choices[0]
    _require(
        isinstance(choice, dict)
        and choice.keys() <= {"index", "finish_reason", "delta", "logprobs", *_STOP_KEYS}
    )
    _require(type(choice["index"]) is int and choice["index"] == 0)
    _require(choice.get("logprobs") is None)
    for key in _STOP_KEYS:
        if choice.get(key) is not None:
            _require(choice.get("finish_reason") is not None and type(choice[key]) in (int, str))
    return choice


def _assemble(body):
    response = {}
    text = {"content": []}
    reasoning = set()
    calls = {}
    final = None
    for event in _events(body):
        choice = _choice(event, response)
        if choice is None:
            _require(final is not None)
            continue
        _require(final is None)
        if choice.get("finish_reason") is not None:
            _require(isinstance(choice["finish_reason"], str) and choice["finish_reason"])
            final = {
                k: choice[k]
                for k in ("index", "finish_reason", *_STOP_KEYS)
                if choice.get(k) is not None
            }
        delta = choice["delta"]
        _require(
            isinstance(delta, dict)
            and delta.keys() <= {"role", "content", "tool_calls", *_REASONING}
        )
        _require(delta.get("role") in (None, "assistant"))
        reasoning.update(_REASONING & delta.keys())
        _require(len(reasoning) <= 1)
        for key in {"content", *reasoning}:
            if delta.get(key) is not None:
                _require(isinstance(delta[key], str))
                text.setdefault(key, []).append(delta[key])
        if delta.get("tool_calls") is not None:
            _require(isinstance(delta["tool_calls"], list))
            for piece in delta["tool_calls"]:
                _tool_piece(calls, piece)
    _require(final is not None)
    message = {"role": "assistant", **{k: "".join(v) for k, v in text.items()}}
    if calls:
        message["tool_calls"] = _tools(calls)
    response["choices"] = [dict(final, message=message)]
    return json.dumps(response, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def materialize_chat_sse(
    raw_body: str,
    *,
    protocol: str,
    stream: bool,
    complete: bool,
    status: int | None,
    body_truncated: bool = False,
) -> tuple[str, str | None]:
    try:
        if (
            protocol == "openai-chat"
            and stream is True
            and complete is True
            and type(status) is int
            and 200 <= status < 300
            and body_truncated is False
            and isinstance(raw_body, str)
        ):
            return _assemble(raw_body), "assembled_json"
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        pass
    return raw_body, None
