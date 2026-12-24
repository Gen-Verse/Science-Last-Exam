"""Bounded Chat SSE decoding and in-process agent protocol translation.

Only format conversion runs in LiteLLM. The caller owns HTTP and receipt
accounting; ``reported_usage`` contains provider data, never token estimates.
"""

import copy
import json
from collections.abc import AsyncIterable, AsyncIterator


class ChatStreamError(ValueError):
    """Invalid or truncated upstream SSE (without provider payload in the message)."""


class ChatStreamLimitError(ChatStreamError):
    """An upstream event exceeded the configured resource budget."""

    def __init__(self, limit: str, maximum: int):
        self.limit = limit
        self.maximum = maximum
        super().__init__(f"Chat SSE {limit} exceeds {maximum}")


class SSEDecoder:
    """Incremental byte framing; limits include comments and unknown fields.

    Event size counts wire bytes excluding the terminating blank line. Count
    includes nonempty comment-only events and [DONE]. Unterminated events fail
    at EOF instead of silently dropping upstream output.
    """

    def __init__(self, *, max_event_bytes: int = 1024 * 1024, max_events: int = 100_000):
        if max_event_bytes < 1 or max_events < 1:
            raise ValueError("SSE limits must be positive")
        self.max_event_bytes, self.max_events = max_event_bytes, max_events
        self.event_count = 0
        self._size = 0
        self._line = bytearray()
        self._data = []
        self._after_cr = False

    def feed(self, block: bytes):
        for byte in block:
            if self._after_cr:
                self._after_cr = False
                if byte == 10:
                    if self._size:
                        self._add_size(1)
                    continue
            if byte in (10, 13):
                self._after_cr = byte == 13
                if self._line:
                    self._add_size(1)
                    self._consume_line()
                elif self._size:
                    self.event_count += 1
                    if self.event_count > self.max_events:
                        raise ChatStreamLimitError("event count", self.max_events)
                    data = b"\n".join(self._data) if self._data else None
                    self._size, self._data = 0, []
                    if data is not None:
                        yield data
            else:
                self._add_size(1)
                self._line.append(byte)

    def _add_size(self, size):
        self._size += size
        if self._size > self.max_event_bytes:
            raise ChatStreamLimitError("event size", self.max_event_bytes)

    def _consume_line(self):
        line = bytes(self._line)
        self._line.clear()
        field, separator, value = line.partition(b":")
        if field == b"data":
            self._data.append(value.removeprefix(b" ") if separator else b"")

    def finish(self):
        if self._size:
            raise ChatStreamError("Unterminated Chat SSE event")


class ChatCompletionStream:
    """Yield LiteLLM chunks, then a terminal chunk and final client usage.

    ``prompt_messages`` are the original agent messages (Messages) or original
    input list (Responses), before translation/demotion, as used by the bridge's
    logging context. Wrap a string Responses input as a user message. These are
    needed for the same prompt estimate as the bridge. ``saw_finish_reason``
    and ``saw_done`` retain provider completion evidence independently of
    synthesized agent frames.
    """

    logging_obj = None  # Responses iterator's internal duck-typing contract.

    def __init__(
        self, source: AsyncIterable[bytes], *, model: str, prompt_messages: list, **limits
    ):
        self.source = source
        self._source_iterator = source.__aiter__()
        self.model, self.prompt_messages = model, copy.deepcopy(prompt_messages)
        self.decoder = SSEDecoder(**limits)
        self.reported_usage = None
        self.saw_finish_reason = False
        self.saw_done = False
        self.failure = None
        self._closed = False
        self._iterator = self._chunks()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await anext(self._iterator)

    async def _chunks(self):
        from litellm import stream_chunk_builder
        from litellm.llms.openai.chat.gpt_transformation import OpenAIChatCompletionStreamingHandler

        parser = OpenAIChatCompletionStreamingHandler(streaming_response=None, sync_stream=False)
        chunks, template, finish = [], None, None
        try:
            async for data in self._events():
                try:
                    payload = json.loads(data.decode("utf-8"))
                except (ValueError, UnicodeError) as exc:
                    raise ChatStreamError("Invalid Chat SSE JSON") from exc
                if not isinstance(payload, dict):
                    raise ChatStreamError("Chat SSE JSON must be an object")
                if isinstance(payload.get("usage"), dict):
                    self.reported_usage = copy.deepcopy(payload["usage"])
                chunk = parser.chunk_parser(payload)
                chunk.model = self.model
                if template is None and chunk.choices:
                    template = chunk.model_dump()
                for choice in chunk.choices:
                    if choice.finish_reason is not None:
                        self.saw_finish_reason = True
                        finish = choice.finish_reason
                        choice.finish_reason = None
                chunks.append(chunk.model_copy(deep=True))
                # Like the bridge, defer finish and usage until the content ends.
                chunk.usage = None
                if any(any(v for v in c.delta.model_dump().values()) for c in chunk.choices):
                    yield chunk
            if template is None:
                raise ChatStreamError("Chat SSE contains no choices")
            terminal = {
                **template,
                "choices": [
                    {
                        "index": 0,
                        "delta": {},
                        "finish_reason": finish or "stop",
                    }
                ],
                "usage": None,
            }
            if finish is not None:
                chunks.append(parser.chunk_parser(copy.deepcopy(terminal)))
            yield parser.chunk_parser(terminal)
            # The wrapper estimates from content chunks before adding a synthetic
            # finish. Keep that distinction, including LiteLLM's explicit-zero rule.
            complete = stream_chunk_builder(chunks=chunks, messages=self.prompt_messages)
            usage = complete.usage
            yield parser.chunk_parser({**template, "choices": [], "usage": usage.model_dump()})
        except Exception as exc:
            self.failure = exc
            raise

    async def _events(self):
        async for block in self._source_iterator:
            for data in self.decoder.feed(block):
                if data == b"[DONE]":
                    self.saw_done = True
                    return
                yield data
        self.decoder.finish()

    async def aclose(self):
        if self._closed:
            return
        self._closed = True
        try:
            await self._iterator.aclose()
        finally:
            try:
                close = getattr(self._source_iterator, "aclose", None)
                if close is not None:
                    await close()
            finally:
                if self.source is not self._source_iterator:
                    close = getattr(self.source, "aclose", None)
                    if close is not None:
                        await close()


async def agent_frames(
    chunks: ChatCompletionStream,
    *,
    agent_protocol: str,
    model: str,
    tool_name_mapping: dict | None = None,
    request_input=None,
    responses_api_request: dict | None = None,
) -> AsyncIterator[bytes]:
    """Translate chunks into wire SSE; close both iterators on exit/cancellation."""
    stream = None
    try:
        if agent_protocol == "anthropic-messages":
            from litellm.llms.anthropic.pass_through.adapters.transformation import AnthropicAdapter

            stream = AnthropicAdapter().translate_completion_output_params_streaming(
                chunks, model=model, tool_name_mapping=tool_name_mapping, is_async=True
            )
        elif agent_protocol == "openai-responses":
            from litellm.responses.litellm_completion_transformation.streaming_iterator import (
                LiteLLMCompletionStreamingIterator,
            )

            stream = LiteLLMCompletionStreamingIterator(
                model=model,
                litellm_custom_stream_wrapper=chunks,
                request_input=copy.deepcopy(request_input),
                responses_api_request=copy.deepcopy(responses_api_request or {}),
                custom_llm_provider="openai",
            )
        else:
            raise ValueError(f"Unsupported agent protocol: {agent_protocol}")
        async for event in stream:
            if chunks.failure is not None:
                raise chunks.failure
            if agent_protocol == "anthropic-messages":
                yield event
            else:
                yield f"event: {event.type}\ndata: {event.model_dump_json()}\n\n".encode()
        if chunks.failure is not None:
            raise chunks.failure
    finally:
        try:
            close = getattr(stream, "aclose", None)
            if close is not None:
                await close()
        finally:
            await chunks.aclose()
