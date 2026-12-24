"""Streamed Chat Completions for native packages: one attempt, one deadline.

Why stream at all: a whole-response call cannot say when generation started, so
TTFT and decode speed are unobservable, and a provider that trickles tokens
holds the connection open with nothing to show for it.

Fairness invariant: the whole single-attempt stream lifecycle — opening the
request, the headers, and every chunk up to ``data: [DONE]`` — runs inside one
``asyncio.timeout(request_timeout)``, so a stream that sends one token every
few seconds still fails at ``request_timeout`` wall-clock seconds, exactly as
the pre-streaming whole-response timeout did. The deadline is entered *inside*
``OutageHold.call_async``, so waiting out a platform outage hold never spends
the request's own budget. The socket read timeout (capped at
``MAX_READ_TIMEOUT_SEC``) bounds per-chunk socket silence to fail a stalled TCP
connection, while ``asyncio.timeout(request_timeout)`` bounds the whole stream's
wall-clock duration.

The assembled document is the provider's Chat Completions response shape, so a
caller that recorded a whole response before records the same thing now.
"""

import asyncio
import copy
import json

import httpx

from phai_eval.sdk.chat_stream import ChatStreamError, SSEDecoder

CONNECT_TIMEOUT_SEC = 30.0
WRITE_TIMEOUT_SEC = 60.0
POOL_TIMEOUT_SEC = 60.0
# Cap per-chunk socket silence; asyncio.timeout(request_timeout) bounds the whole stream.
MAX_READ_TIMEOUT_SEC = 600.0
# One SSE event per generated token, so the event budget must clear any real
# response's token limit: the assembled document is what the caller returns.
MAX_STREAM_EVENTS = 1_000_000
_DELTA_TEXT_KEYS = ("content", "reasoning_content", "reasoning", "refusal")


class IncompleteStreamError(ValueError):
    """The SSE stream ended without its completion evidence, or reported an error."""


def streaming_payload(body):
    """The payload actually sent: streaming with usage, the caller's dict intact."""
    payload = dict(body)
    payload["stream"] = True
    options = payload.get("stream_options")
    payload["stream_options"] = (
        {**options, "include_usage": True} if isinstance(options, dict) else {"include_usage": True}
    )
    return payload


def socket_timeout(request_timeout):
    """Per-operation socket guard; None leaves the client's own configuration."""
    if request_timeout is None:
        return None
    return httpx.Timeout(
        connect=CONNECT_TIMEOUT_SEC,
        read=min(float(request_timeout), MAX_READ_TIMEOUT_SEC),
        write=WRITE_TIMEOUT_SEC,
        pool=POOL_TIMEOUT_SEC,
    )


class _Choice:
    def __init__(self):
        self.role = None
        self.text = {key: [] for key in _DELTA_TEXT_KEYS}
        self.tool_calls = {}
        self.finish_reason = None

    def message(self):
        message = {"role": self.role or "assistant"}
        for key in _DELTA_TEXT_KEYS:
            parts = self.text[key]
            if key == "content":
                if parts:
                    message["content"] = "".join(parts)
                elif (
                    self.finish_reason in {"length", "stop"}
                    and (self.text["reasoning_content"] or self.text["reasoning"])
                    and not self.tool_calls
                    and not self.text["refusal"]
                ):
                    # Reasoning-only completions (e.g. SGLang <think> hitting max_tokens)
                    # match non-streaming JSON by emitting empty text instead of None;
                    # non-completion reasons like content_filter stay None.
                    message["content"] = ""
                else:
                    message["content"] = None
            elif parts:
                message[key] = "".join(parts)
        if self.tool_calls:
            message["tool_calls"] = [
                call for _, call in sorted(self.tool_calls.items(), key=lambda item: item[0])
            ]
        return message


class ChatCompletionAssembler:
    """Assemble streamed deltas into one Chat Completions response document.

    ``on_first_token`` fires on the first delta that carries generated output.
    An empty role-only prelude chunk is not generated output: counting it would
    report the provider's acknowledgement as its time to first token.
    """

    def __init__(self, *, model=None, on_first_token=None, **limits):
        self._decoder = SSEDecoder(**limits)
        self._on_first_token = on_first_token
        self._first_token = False
        self._model = model
        self._object = None
        self.done = False
        self.id = None
        self.created = None
        self.system_fingerprint = None
        self.usage = None
        self.choices = {}

    def feed(self, block):
        """Frame and fold one block of decoded response bytes."""
        for data in self._decoder.feed(block):
            if data == b"[DONE]":
                self.done = True
                continue
            try:
                event = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeError) as exc:
                raise ChatStreamError("Invalid Chat SSE JSON") from exc
            if not isinstance(event, dict):
                raise ChatStreamError("Chat SSE JSON must be an object")
            self._event(event)

    def _event(self, event):
        if event.get("error") is not None:
            raise IncompleteStreamError("provider returned an error event")
        self.id = event.get("id") or self.id
        self._model = event.get("model") or self._model
        kind = event.get("object")
        if isinstance(kind, str) and kind:
            # The provider names its own object; a chunk is the streamed form
            # of the whole response this assembles.
            self._object = kind.removesuffix(".chunk")
        self.created = event.get("created") or self.created
        self.system_fingerprint = event.get("system_fingerprint") or self.system_fingerprint
        if isinstance(event.get("usage"), dict):
            self.usage = event["usage"]
        for payload in event.get("choices") or []:
            if isinstance(payload, dict):
                self._choice(payload)

    def _choice(self, payload):
        index = payload.get("index", 0)
        choice = self.choices.setdefault(index if type(index) is int else 0, _Choice())
        if payload.get("finish_reason") is not None:
            choice.finish_reason = payload["finish_reason"]
        delta = payload.get("delta")
        if not isinstance(delta, dict):
            return
        if isinstance(delta.get("role"), str):
            choice.role = delta["role"]
        generated = False
        for key in _DELTA_TEXT_KEYS:
            value = delta.get(key)
            if isinstance(value, str) and value:
                choice.text[key].append(value)
                generated = True
        if self._tool_calls(choice, delta.get("tool_calls")):
            generated = True
        if generated and not self._first_token:
            self._first_token = True
            if self._on_first_token is not None:
                self._on_first_token()

    def _tool_calls(self, choice, deltas):
        if not isinstance(deltas, list) or not deltas:
            return False
        for delta in deltas:
            if not isinstance(delta, dict):
                continue
            index = delta.get("index")
            call = choice.tool_calls.setdefault(
                index if type(index) is int else len(choice.tool_calls),
                {"id": None, "type": "function", "function": {"name": None, "arguments": ""}},
            )
            if delta.get("id"):
                call["id"] = delta["id"]
            if delta.get("type"):
                call["type"] = delta["type"]
            function = delta.get("function")
            if isinstance(function, dict):
                if function.get("name"):
                    call["function"]["name"] = function["name"]
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    call["function"]["arguments"] += arguments
        return True

    def finish(self):
        """Return the assembled document, or raise if the stream was cut short."""
        self._decoder.finish()
        if not self.done:
            raise IncompleteStreamError("Chat SSE ended without data: [DONE]")
        if not self.choices or all(
            choice.finish_reason is None for choice in self.choices.values()
        ):
            raise IncompleteStreamError("Chat SSE ended without a finish_reason")
        return {
            "id": self.id,
            **({"object": self._object} if self._object is not None else {}),
            "created": self.created,
            "model": self._model,
            "choices": [
                {
                    "index": index,
                    "finish_reason": choice.finish_reason,
                    "message": choice.message(),
                }
                for index, choice in sorted(self.choices.items())
            ],
            **(
                {"system_fingerprint": self.system_fingerprint}
                if self.system_fingerprint is not None
                else {}
            ),
            "usage": self.usage,
        }


async def stream_chat_completion(
    client,
    url,
    body,
    *,
    headers=None,
    request_timeout=None,
    hold=None,
    call=None,
    model=None,
    on_bytes=None,
    **limits,
):
    """Stream one Chat Completions call and return the assembled response.

    ``call`` is an ``ExchangeRecorder`` call: it receives the payload actually
    sent, the assembled response and the first token's arrival. ``hold`` is an
    ``OutageHold``, whose waits stay outside ``request_timeout``; it may run
    this attempt more than once, so every attempt reopens its own stream.
    """
    payload = streaming_payload(body)
    if call is not None:
        call.request = copy.deepcopy(payload)

    async def once():
        if call is not None:
            call.stream = True
        async with asyncio.timeout(request_timeout):
            timeout = socket_timeout(request_timeout)
            async with client.stream(
                "POST",
                url,
                headers=headers,
                json=payload,
                **({} if timeout is None else {"timeout": timeout}),
            ) as response:
                if response.is_error:
                    raw = await response.aread()
                    if on_bytes is not None:
                        on_bytes(raw)
                    response.raise_for_status()
                if "text/event-stream" not in response.headers.get("content-type", "").lower():
                    raw = await response.aread()
                    if on_bytes is not None:
                        on_bytes(raw)
                    data = json.loads(raw.decode("utf-8", "replace"))
                    if call is not None:
                        # A whole-response answer has no first token to measure.
                        call.stream = False
                        call.response = data
                    return data
                assembler = ChatCompletionAssembler(
                    model=model,
                    on_first_token=None if call is None else call.first_token,
                    **{"max_events": MAX_STREAM_EVENTS, **limits},
                )
                async for block in response.aiter_bytes():
                    if on_bytes is not None:
                        on_bytes(block)
                    assembler.feed(block)
                data = assembler.finish()
                if call is not None:
                    call.response = data
                return data

    return await (once() if hold is None else hold.call_async(once))
