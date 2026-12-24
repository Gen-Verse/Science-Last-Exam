import json
from itertools import product

import pytest

from phai_eval.sdk.wire_codec import (
    CodecError,
    DeltaLegDecoder,
    DeltaLegEncoder,
    ImageRefTable,
    load_exchanges,
    materialize_chat_sse,
)


def wire(value):
    return json.loads(json.dumps(value))


@pytest.mark.parametrize("mk,sk", [("messages", "system"), ("input", "instructions")])
def test_exact_fields(mk, sk):
    encoder, decoder = DeltaLegEncoder(), DeltaLegDecoder()
    absent = object()
    variants = [absent, None, [], "value"]
    for seq, (messages, system, tools) in enumerate(product(variants, repeat=3), 1):
        fields = {mk: messages, sk: system, "tools": tools, "model": "m", "stream": False}
        request = {k: v for k, v in fields.items() if v is not absent}
        delta = encoder.encode(seq, request)
        assert decoder.decode(seq, wire({"request_delta": delta})) == request


def test_legacy_harness():
    decoder = DeltaLegDecoder()
    start = dict(protocol="openai-responses", messages=["start"], system="s", tools=[])
    assert decoder.decode(6, start) == {"input": ["start"], "instructions": "s", "tools": []}
    assert decoder.decode(7, {"messages": [], "settings": {"input": "plain"}}) == {"input": "plain"}
    again = dict(start, system={"same_as": 6}, tools={"same_as": 6})
    assert decoder.decode(8, again)["tools"] == []
    assert decoder.decode(9, {"prefix": 1, "messages": ["end"]}) == {"messages": ["start", "end"]}


def test_native_mixed_recordings():
    encoder = DeltaLegEncoder()
    raw, expected = [], []
    for seq in range(1, 6):
        request = {"messages": list(range(seq)), "tools": [], "system": "s"}
        metadata = {"timing": {"n": seq}, "role": "agent", "response": {"id": seq}}
        expected.append(dict(metadata, request=request))
        if seq in (1, 4):
            raw.append(dict(metadata, request=encoder.encode_full(seq, request)))
        else:
            raw.append(dict(metadata, request_delta=encoder.encode(seq, request)))
    assert load_exchanges(wire(raw)) == expected
    assert load_exchanges(expected) == expected
    assert "request" not in raw[1]


def _size(turns):
    encoder, decoder = DeltaLegEncoder(), DeltaLegDecoder()
    request = {"system": "s" * 1024, "tools": [{"name": "t" * 512}], "messages": []}
    size = 0
    for seq in range(1, turns + 1):
        request["messages"].append({"role": "user", "content": "x" * 512 + str(seq)})
        delta = encoder.encode(seq, request)
        if seq > 1:
            assert delta["system"] == delta["tools"] == {"same_as": seq - 1}
        assert delta["prefix"] == seq - 1
        line = json.dumps(delta)
        size += len(line.encode())
        assert decoder.decode(seq, json.loads(line)) == request
    return size


def test_append_scales_linearly():
    assert _size(200) / _size(50) < 5.0


@pytest.mark.parametrize(
    "history",
    [
        [["a", 1], ["b", 1, 2], ["a", 1, 2, 3]],
        [["a", 1], ["summary"], ["summary", 2]],
        [[True], [1], [1.0]],
    ],
)
def test_alternating_first_message_compaction_and_scalar_types(history):
    encoder, decoder = DeltaLegEncoder(), DeltaLegDecoder()
    for seq, messages in enumerate(history, 1):
        request = {"messages": messages}
        delta = encoder.encode(seq, request)
        assert json.dumps(decoder.decode(seq, wire(delta))) == json.dumps(request)
        if seq == 2:
            assert delta["prefix"] == 0


def _anthropic(payload):
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": payload, "custom": 3},
    }


def test_native_first_image_and_literal_references():
    encoder = DeltaLegEncoder()
    part = _anthropic("YQ==")
    first = {"messages": [part], "system": {"same_as": 0}}
    second = {"messages": [part, part], "tools": {"same_as": 1}}
    raw = [{"request": encoder.encode_full(1, first)}, {"request_delta": encoder.encode(2, second)}]
    assert json.dumps(raw).count("YQ==") == 1
    assert load_exchanges(wire(raw)) == [{"request": first}, {"request": second}]


def test_sliding_cache_control_across_legs():
    enc, dec = ImageRefTable(), ImageRefTable()
    harness, upstream = DeltaLegEncoder(enc), DeltaLegEncoder(enc)
    left, right = DeltaLegDecoder(dec), DeltaLegDecoder(dec)
    payloads = [letter * (4 * round(1.8 * 1024**2 / 4)) for letter in "AB"]
    lines = []
    for seq in range(1, 5):
        parts = [_anthropic(p) for p in payloads]
        parts[seq % 2]["cache_control"] = {"type": "ephemeral"}
        a = {"messages": [{"role": "user", "content": parts}]}
        urls = [
            {
                "type": "image_url",
                "image_url": {"url": "data:image/jpeg;base64," + p, "detail": "high"},
                "custom": seq,
            }
            for p in payloads
        ]
        b = {"messages": [{"role": "user", "content": urls}]}
        line = json.dumps([harness.encode(seq, a), upstream.encode(seq, b)])
        lines.append(line)
        first, second = json.loads(line)
        assert left.decode(seq, first) == a
        assert right.decode(seq, second) == b
    for payload in payloads:
        assert "".join(lines).count(payload) == 1


@pytest.mark.parametrize("key", ["image_url", "url", "image"])
def test_image_prefix_and_streaming_sink(key):
    prefix = "data:image/PNG;base64,"
    part = {"type": "input_image", key: prefix + "YQ==", "detail": "low"}
    original = [
        _anthropic("YQ=="),
        part,
        {"type": "text", "url": part[key]},
        {"type": "image_url", "image_url": "https://example.org/image"},
    ]
    encoded = ImageRefTable().encode(1, original)
    assert encoded[0]["source"]["data"] == {
        "$phai_wire_codec": "img_def",
        "prefix": "",
        "id": 1,
        "data": "YQ==",
    }
    assert encoded[1][key] == {"$phai_wire_codec": "img_ref", "prefix": prefix, "id": 1}
    assert encoded[2:] == original[2:]
    assert ImageRefTable().decode(encoded) == original
    seen, ref = [], object()

    def sink(data):
        seen.append(data)
        return ref

    result = ImageRefTable(sink).decode(encoded)
    assert seen == ["YQ=="]
    assert result[0]["source"]["data"] is result[1][key] is ref


def test_direct_image_data():
    part = {"type": "image", "data": "YQ==", "custom": 1}
    original = [part, _anthropic(part["data"]), part]
    encoded = ImageRefTable().encode(1, original)
    assert encoded[0]["data"]["$phai_wire_codec"] == "img_def"
    assert encoded[2]["data"]["$phai_wire_codec"] == "img_ref"
    assert json.dumps(encoded).count(part["data"]) == 1
    assert ImageRefTable().decode(wire(encoded)) == original


def test_unpaired_surrogate_image():
    original = [_anthropic("\ud800"), _anthropic("\ud801"), _anthropic("\ud800")]
    encoded = ImageRefTable().encode(1, original)
    assert ImageRefTable().decode(wire(encoded)) == original


def test_undefined_and_conflicting_images():
    images = ImageRefTable()
    definition, reference = images.encode(2, [_anthropic("YQ==")] * 2)
    assert images.encode(1, _anthropic("YQ==")) == _anthropic("YQ==")
    decoder = ImageRefTable()
    with pytest.raises(CodecError, match="undefined"):
        decoder.decode(reference)
    decoder.decode(definition)
    definition["source"]["data"]["data"] = "Yg=="
    with pytest.raises(CodecError, match="conflicting"):
        decoder.decode(definition)


@pytest.mark.parametrize("order", [(2, 1, 4), (1, 5, 2, 3, 6)])
def test_reversed_claim_and_abandoned_upstream(order):
    encoder, decoder = DeltaLegEncoder(), DeltaLegDecoder()
    records = {}
    highest = None
    for seq in order:
        request = {"messages": ["a", seq], "tools": [], "system": "s"}
        delta = encoder.encode(seq, request)
        if highest is not None and seq < highest:
            assert delta["base_seq"] is None and delta["prefix"] == 0
            assert delta["system"] == "s" and delta["tools"] == []
        else:
            assert delta["base_seq"] == highest
            highest = seq
        assert encoder.last_seq == highest
        records[seq] = delta, request
    for seq in sorted(records):
        delta, request = records[seq]
        assert decoder.decode(seq, delta) == request


@pytest.mark.parametrize("prefix", [-1, 2, True])
def test_invalid_delta(prefix):
    encoder, decoder = DeltaLegEncoder(), DeltaLegDecoder()
    first = encoder.encode(1, {"messages": ["m"]})
    delta = encoder.encode(2, {"messages": ["m", "n"]})
    with pytest.raises(CodecError, match="missing predecessor"):
        decoder.decode(2, delta)
    decoder.decode(1, first)
    with pytest.raises(CodecError, match="base_seq"):
        decoder.decode(2, dict(delta, base_seq=2))
    with pytest.raises(CodecError, match="prefix"):
        decoder.decode(2, dict(delta, prefix=prefix))
    with pytest.raises(CodecError, match="missing tools predecessor"):
        decoder.decode(2, dict(delta, tools={"same_as": 0}))


@pytest.mark.parametrize(
    "key,invalid",
    [
        ("messages_key", []),
        ("messages_key", "instructions"),
        ("system_key", {}),
        ("system_key", "input"),
        ("tools_present", 1),
        ("tools_present", None),
        ("settings", []),
        ("settings", None),
    ],
)
def test_invalid_or_missing_delta_field(key, invalid):
    delta = DeltaLegEncoder().encode(1, {"messages": [], "tools": []})
    delta[key] = invalid
    decoder = DeltaLegDecoder()
    with pytest.raises(CodecError, match=key):
        decoder.decode(1, delta)
    del delta[key]
    with pytest.raises(CodecError, match=key):
        decoder.decode(1, delta)
    assert decoder.last_seq is None


_OK = dict(protocol="openai-chat", stream=True, complete=True, status=200)
_META = dict(id="id", model="m", created=123, object="chat.completion.chunk")
_USAGE = {"prompt_tokens": 3, "completion_tokens": 200, "total_tokens": 203}


def _chunk(delta, stop=None):
    return dict(_META, choices=[{"index": 0, "delta": delta, "finish_reason": stop}])


def _body(*chunks):
    lines = ("data: " + json.dumps(c, ensure_ascii=False) + "\r\n\r\n" for c in chunks)
    return "".join(lines) + "data: [DONE]\r\n\r\n"


def _standard(reasoning):
    chunks = [_chunk({"role": "assistant"})]
    tag = "think"
    content = f"<{tag}>r</{tag}>\u0085\u2028" + "text" * 50
    message = {"role": "assistant", "content": content}
    if reasoning:
        chunks.extend(_chunk({reasoning: s}) for s in ("r", "2"))
        message[reasoning] = "r2"
    chunks.extend(_chunk({"content": s}) for s in content)
    for i in (1, 0):
        call = {
            "index": i,
            "type": "function",
            "id": str(i),
            "function": {"name": "f", "arguments": '{"x":'},
        }
        chunks.append(_chunk({"tool_calls": [call]}))
        chunks.append(_chunk({"tool_calls": [{"index": i, "function": {"arguments": "1}"}}]}))
    message["tool_calls"] = [
        {"id": str(i), "type": "function", "function": {"name": "f", "arguments": '{"x":1}'}}
        for i in (0, 1)
    ]
    chunks.extend([_chunk({}, "tool_calls"), dict(_META, choices=[], usage=_USAGE)])
    choice = dict(index=0, message=message, finish_reason="tool_calls")
    return _body(*chunks), dict(
        _META, object=_META["object"].removesuffix(".chunk"), choices=[choice], usage=_USAGE
    )


@pytest.mark.parametrize("reasoning", ["reasoning", "reasoning_content", None])
def test_standard_chat(reasoning):
    raw, expected = _standard(reasoning)
    body, kind = materialize_chat_sse(raw, **_OK)
    assert kind == "assembled_json"
    assert json.loads(body) == expected
    assert len(body.encode()) <= 0.1 * len(raw.encode())


def test_mixed_reasoning():
    raw = _body(_chunk({"reasoning": "a"}), _chunk({"reasoning_content": "b"}, "stop"))
    assert materialize_chat_sse(raw, **_OK) == (raw, None)


@pytest.mark.parametrize(
    "change",
    [
        {"protocol": "openai-responses"},
        {"protocol": "anthropic-messages"},
        {"status": 199},
        {"status": 300},
        {"status": None},
        {"body_truncated": True},
        {"stream": 1},
        {"complete": False},
    ],
)
def test_response_flags(change):
    raw = _body(_chunk({"content": "ok"}, "stop"))
    assert materialize_chat_sse(raw, **(_OK | change)) == (raw, None)


@pytest.mark.parametrize("key", ["matched_stop", "stop_reason"])
@pytest.mark.parametrize("value", [0, "end", None])
def test_provider_stop(key, value):
    first, last = _chunk({"content": "ok"}), _chunk({}, "stop")
    first["choices"][0][key] = None
    last["choices"][0][key] = value
    body, kind = materialize_chat_sse(_body(first, last), **_OK)
    assert kind == "assembled_json"
    assert json.loads(body)["choices"][0].get(key) == value


@pytest.mark.parametrize("key", ["matched_stop", "stop_reason"])
@pytest.mark.parametrize(
    "early,final", [(0, None), ("end", None), (None, False), (None, 1.5), (None, [])]
)
def test_invalid_provider_stop(key, early, final):
    first, last = _chunk({"content": "ok"}), _chunk({}, "stop")
    first["choices"][0][key] = early
    last["choices"][0][key] = final
    raw = _body(first, last)
    assert materialize_chat_sse(raw, **_OK) == (raw, None)


def test_nonstandard_sse():
    event = _chunk({"content": "ok"}, "stop")
    choice = event["choices"][0]
    raw = _body(event)
    assert materialize_chat_sse(raw, **_OK)[1] == "assembled_json"
    for invalid in [
        _body(dict(event, choices=[choice, dict(choice, index=1)])),
        _body(dict(event, choices=[dict(choice, index=1)])),
        _body(dict(event, choices=[dict(choice, custom_ext=1)])),
        _body(dict(event, extra=1)),
        _body(_chunk({"extra": True}, "stop")),
        _body(_chunk({"reasoning": "a", "reasoning_content": "b"}, "stop")),
        _body(
            _chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "a",
                            "type": "function",
                            "function": {"name": "f", "arguments": "{"},
                        }
                    ]
                },
                "tool_calls",
            )
        ),
        _body(_chunk({"content": "partial"})),
        raw.split("[DONE]")[0],
        raw[:-6],
        raw + raw,
        "data: []\n" + raw,
        "data: {\n" + raw,
        "event: error\n" + raw,
        "data: [DONE]\n",
    ]:
        assert materialize_chat_sse(invalid, **_OK) == (invalid, None)
