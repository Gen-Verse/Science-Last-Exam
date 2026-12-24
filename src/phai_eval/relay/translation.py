"""LiteLLM is a codec only. HTTP, credentials and usage stay with the relay."""

import copy
from contextlib import aclosing

from litellm import ModelResponse
from litellm.responses.litellm_completion_transformation.streaming_iterator import (
    LiteLLMCompletionStreamingIterator,
)
from litellm.responses.litellm_completion_transformation.transformation import (
    LiteLLMCompletionResponsesConfig as Responses,
)

from phai_eval.sdk.chat_stream import ChatCompletionStream


def _messages_adapter():
    try:
        from litellm.llms.anthropic.pass_through.adapters.transformation import AnthropicAdapter
    except ModuleNotFoundError:
        # Earlier frozen environments shipped the same API as experimental.
        from litellm.llms.anthropic.experimental_pass_through.adapters.transformation import (
            AnthropicAdapter,
        )
    return AnthropicAdapter()


class TranslationError(ValueError):
    """A request cannot be represented by the selected upstream protocol."""


def responses_tools(body):
    """Expose Lite tool definitions before any request policy filters them."""
    items = body.get("input")
    if not isinstance(items, list):
        return body
    messages, tools = [], []
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "additional_tools":
            messages.append(item)
            continue
        definitions = item.get("tools", item.get("additional_tools"))
        if not isinstance(definitions, list) or not definitions:
            raise TranslationError("Missing additional_tools definitions")
        for tool in definitions:
            if not isinstance(tool, dict) or tool.get("type") != "function":
                raise TranslationError("Unsupported additional_tools definition")
            function = tool.get("function", tool)
            if (
                not isinstance(function, dict)
                or not isinstance(function.get("name"), str)
                or not function["name"].strip()
                or not isinstance(function.get("parameters"), dict)
            ):
                raise TranslationError("Invalid additional_tools function schema")
            tools.append({**function, "type": "function"})
    if len(messages) == len(items):
        return body
    existing = body.get("tools")
    if existing is not None and not isinstance(existing, list):
        raise TranslationError("Invalid tools list")
    return {**body, "input": messages, "tools": [*(existing or []), *tools]}


def _instruction_text(message):
    """Return one message's instruction text, or None when it cannot be merged."""
    if set(message) - {"role", "content"}:
        # A name or any other field would be lost by the join; leave it alone.
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    parts = []
    for part in content:
        if not isinstance(part, dict) or part.get("type") != "text":
            return None
        if not isinstance(text := part.get("text"), str):
            return None
        parts.append(text)
    return "\n".join(parts)


def _merge_leading_system_messages(messages):
    # Strict chat templates accept a single instruction at index zero.
    texts = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {"system", "developer"}:
            break
        text = _instruction_text(message)
        if text is None:
            return None
        texts.append(text)
    if len(texts) < 2:
        return None
    merged = {"role": "system", "content": "\n\n".join(text for text in texts if text)}
    return [merged, *messages[len(texts) :]]


class _BridgeStream(ChatCompletionStream):
    async def _chunks(self):
        # A text or reasoning block between argument fragments splits a single
        # tool call in the agent codec. Preserve raw upstream order in capture.
        held = []
        in_tool = False
        async with aclosing(super()._chunks()) as chunks:
            async for chunk in chunks:
                if len(chunk.choices) == 1 and chunk.choices[0].finish_reason is None:
                    delta = chunk.choices[0].delta
                    if delta.tool_calls:
                        in_tool = True
                    elif in_tool:
                        held.append(chunk)
                        continue
                else:
                    for pending in held:
                        yield pending
                    held.clear()
                    in_tool = False
                yield chunk


class ChatBridge:
    def __init__(self, protocol, body, *, supports_system_message=True):
        self.model = body["model"]
        self.dropped = []
        options = copy.deepcopy(body)
        self.adapter = None
        if protocol == "anthropic-messages":
            self.prompt = body["messages"]
            self.adapter = _messages_adapter()
            self.request = self._messages(options)
        else:
            options = responses_tools(options)
            self.input = options.pop("input")
            self.prompt = (
                self.input
                if isinstance(self.input, list)
                else [{"role": "user", "content": self.input}]
            )
            self.request = self._responses(options)
        messages = self.request["messages"]
        if merged := _merge_leading_system_messages(messages):
            self.request["messages"] = merged
        if not supports_system_message:
            for message in self.request["messages"]:
                if message["role"] in {"system", "developer"}:
                    message["role"] = "user"

    def _messages(self, options):
        thinking = options.pop("thinking", None)
        output = options.pop("output_config", {})
        request, self.mapping = self.adapter.translate_completion_input_params_with_tool_mapping(
            options
        )
        if thinking is not None:
            kind = thinking.get("type") if isinstance(thinking, dict) else None
            if not isinstance(kind, str) or kind not in ("enabled", "adaptive", "disabled"):
                raise ValueError("Invalid thinking control")
            request["chat_template_kwargs"] = {"enable_thinking": kind != "disabled"}
            self.dropped.extend(f"thinking.{key}" for key in thinking if key != "type")
        if "effort" in output:
            request["reasoning_effort"] = output["effort"]
        self.dropped.extend(f"output_config.{key}" for key in output if key != "effort")
        return request

    def _responses(self, options):
        options.pop("model")
        stream = options.pop("stream", False)
        options.pop("client_metadata", None)
        for field, key in (("reasoning", "summary"), ("text", "verbosity")):
            if isinstance(options.get(field), dict) and key in options[field]:
                self.dropped.append(f"{field}.{key}")
                del options[field][key]
                if not options[field]:
                    del options[field]
        self.options = options
        return Responses.transform_responses_api_request_to_chat_completion_request(
            model=self.model, input=self.input, responses_api_request=options, stream=stream
        )

    def document(self, data):
        if self.adapter:
            result = self.adapter.translate_completion_output_params(
                ModelResponse(**data), tool_name_mapping=self.mapping
            )
        else:
            result = Responses.transform_chat_completion_response_to_responses_api_response(
                self.input, self.options, data
            )
        return result.model_dump(mode="json") if hasattr(result, "model_dump") else result

    async def _response_frames(self, chunks):
        events = LiteLLMCompletionStreamingIterator(
            model=self.model,
            litellm_custom_stream_wrapper=chunks,
            request_input=self.input,
            responses_api_request=self.options,
            custom_llm_provider="openai",
        )
        try:
            async for event in events:
                kind = getattr(event.type, "value", event.type)
                yield f"event: {kind}\ndata: {event.model_dump_json()}\n\n".encode()
        finally:
            if close := getattr(events, "aclose", None):
                await close()

    async def frames(self, blocks):
        chunks = _BridgeStream(blocks, model=self.model, prompt_messages=self.prompt)
        if self.adapter:
            stream = self.adapter.translate_completion_output_params_streaming(
                chunks, model=self.model, tool_name_mapping=self.mapping, is_async=True
            )
        else:
            stream = self._response_frames(chunks)
        async with aclosing(chunks), aclosing(stream):
            async for event in stream:
                if chunks.failure is not None:
                    raise chunks.failure
                yield event
            if chunks.failure is not None:
                raise chunks.failure
