"""Small registry of native model wire protocols; no protocol conversion."""

import json
import re
from dataclasses import dataclass
from typing import ClassVar

REQUEST_ERROR_STATUSES = frozenset({400, 404, 422})
ERROR_CATEGORIES = {
    "rate_limit_error": "rate_limit",
    "rate_limit_exceeded": "rate_limit",
    "timeout": "timeout",
    "timeout_error": "timeout",
    "api_connection_error": "connection",
    "overloaded_error": "provider",
    "model_not_found": "incompatible",
    "invalid_request_error": "incompatible",
    "authentication_error": "authentication",
}


@dataclass(frozen=True)
class ModelProtocol:
    """Shared transport and error handling for native model protocols."""

    name: str
    request_path: ClassVar[str]
    protected_fields: ClassVar[frozenset[str]]
    header_templates: ClassVar[tuple[tuple[str, str], ...]]
    forbidden_suffix: ClassVar[str] = ""
    extra_body_paths: ClassVar[tuple[str, ...]]
    auth_without_key: ClassVar[bool]
    usage_merge_mode: ClassVar[str]
    stream_stop_event: ClassVar[str | None]
    # The SSE data payload that ends a stream, as opposed to the JSON event that
    # reports how it ended. Seeing it means the whole body arrived, even when the
    # consumer stops reading there; usage availability still follows
    # ``stream_stop_event``, which this never stands in for.
    stream_done_marker: ClassVar[str | None] = None
    required_usage_fields: ClassVar[frozenset[str]]
    rejects_malformed_events: ClassVar[bool]
    unsupported_request_fields: ClassVar[frozenset[str]]

    def url(self, base_url, model=None):
        if self.forbidden_suffix and base_url.rstrip("/").endswith(self.forbidden_suffix):
            raise ValueError(f"{self.name} base_url is the API root; drop {self.forbidden_suffix}")
        return base_url.rstrip("/") + self.request_path

    def headers(self, api_key):
        key = "not-required" if api_key is None else api_key
        return {name: value.replace("{api_key}", key) for name, value in self.header_templates}

    def error_category(self, status, code):
        if status in (401, 403):
            return "authentication"
        if status == 404:
            return "incompatible"
        if status == 429:
            return "rate_limit"
        if status >= 500:
            return "provider"
        if status in REQUEST_ERROR_STATUSES:
            category = ERROR_CATEGORIES.get(code)
            return (
                category
                if category in {"timeout", "connection", "rate_limit", "provider"}
                else "incompatible"
            )
        return ERROR_CATEGORIES.get(code, "provider")

    @staticmethod
    def error_details(data, status):
        """Read structured metadata without overriding authoritative HTTP failures."""
        error = None
        if isinstance(data, dict):
            error = data if data.get("object") == "error" else data.get("error")
            if error is None and "detail" in data:
                detail = data["detail"]
                if isinstance(detail, list):
                    detail = "; ".join(
                        row["msg"]
                        for row in detail
                        if isinstance(row, dict) and isinstance(row.get("msg"), str)
                    )
                error = detail
        code = None
        message = None
        parsed_error = False
        if isinstance(error, dict):
            message = error.get("message")
            code = error.get("type") or error.get("code")
            parsed_error = isinstance(message, str) and bool(message.strip())
            for key in ("status", "status_code", "code"):
                value = error.get(key)
                if isinstance(value, (int, str)) and len(str(value)) == 3 and str(value).isdigit():
                    if 400 <= int(value) <= 599:
                        parsed_error = True
                        if status < 400 or (
                            status in REQUEST_ERROR_STATUSES
                            and (int(value) == 429 or int(value) >= 500)
                        ):
                            status = int(value)
                        break
        elif isinstance(error, str):
            message = error
            parsed_error = bool(error.strip())
        if not isinstance(code, str) or code.isdigit():
            code = None
        parsed_error = parsed_error or bool(code)
        return parsed_error, status, code, message

    def probe_body(self, private, *, tool=False, text_max_tokens=512, tool_max_tokens=8192):
        """Preserve role settings with a bounded reply and an optional tool request."""
        extra = private.get("extra_body", {})
        configured_fields = [field for field in self.output_token_fields if field in extra]
        if len(configured_fields) > 1:
            raise ValueError("set only one of max_tokens and max_completion_tokens")
        token_field = configured_fields[0] if configured_fields else self.output_token_fields[-1]
        thinking = extra.get("thinking")
        budget = thinking.get("budget_tokens") if isinstance(thinking, dict) else None
        if isinstance(thinking, dict) and thinking.get("type") == "disabled":
            budget = None
        if budget is not None and (type(budget) is not int or budget < 0):
            raise ValueError("thinking.budget_tokens must be a nonnegative integer")
        default_limit = tool_max_tokens if tool else text_max_tokens
        limit = max(default_limit, budget + 2048) if budget is not None else default_limit
        # A smaller role limit is a provider constraint the probe must respect; a larger one is not
        # needed to prove readiness and would only let a slow reasoning model run into the deadline.
        role_limit = extra.get(token_field, private.get("max_output_tokens") or limit)
        if type(role_limit) is not int or role_limit <= 0:
            raise ValueError(f"{token_field} must be a positive integer")
        limit = min(role_limit, limit)
        if budget is not None and limit <= budget:
            raise ValueError(f"thinking.budget_tokens must be less than {token_field}")
        body = {
            **extra,
            "model": private["name"],
            "messages": [
                {
                    "role": "user",
                    "content": "Call phai_probe with an empty JSON object."
                    if tool
                    else "Reply OK.",
                }
            ],
            token_field: limit,
            "stream": False,
        }
        if tool:
            body.update(
                {
                    "tools": [
                        {
                            "type": "function",
                            "function": {
                                "name": "phai_probe",
                                "description": "Confirm tool-call support.",
                                "parameters": {
                                    "type": "object",
                                    "properties": {},
                                    "additionalProperties": False,
                                },
                            },
                        }
                    ],
                    "tool_choice": self.probe_tool_choice,
                }
            )
        return body

    def usage(self, data):
        values = {}
        for path, alias in self.usage_paths.items():
            value = data
            for key in path:
                value = value.get(key) if isinstance(value, dict) else None
            if type(value) is int and value >= 0:
                values[alias] = value
        return self.normalize_usage(values)

    def remote_probe(self, model):
        """Serialize only public probe metadata; the remote file supplies its API key."""
        return {
            "provider": self.name,
            "request_path": self.request_path,
            "headers": self.headers("{api_key}"),
            "forbidden_suffix": self.forbidden_suffix,
            "body": self.probe_body({"name": model}, text_max_tokens=16),
            "response_selector": self.response_selector,
        }


_CHAT_FIELDS = frozenset({"messages", "model", "n", "stream", "max_tokens", "temperature"})


class ChatProtocol(ModelProtocol):
    """Chat Completions request/response semantics."""

    output_token_fields = ("max_completion_tokens", "max_tokens")
    probe_tool_choice = "auto"
    request_path = "/chat/completions"
    protected_fields = _CHAT_FIELDS
    header_templates = (("Authorization", "Bearer {api_key}"),)
    extra_body_paths = ("/chat/completions", "/completions")
    auth_without_key = False
    usage_merge_mode = "replace"
    stream_stop_event = None
    # Chat has no terminal JSON event, only this sentinel. Clients stop reading
    # at it and close, so the relay must recognize it to tell a finished stream
    # from a cut one.
    stream_done_marker = "[DONE]"
    required_usage_fields = frozenset()
    rejects_malformed_events = False
    unsupported_request_fields = frozenset()

    response_selector = {
        "path": ["choices", 0, "message"],
        "fields": ["content", "reasoning_content"],
    }
    usage_paths = {
        ("usage", *path): alias
        for path, alias in {
            ("prompt_tokens",): "prompt",
            ("completion_tokens",): "completion",
            ("total_tokens",): "total",
            ("prompt_tokens_details", "cached_tokens"): "cached",
            ("completion_tokens_details", "reasoning_tokens"): "reasoning",
            ("prompt_cache_hit_tokens",): "deepseek_cached",
        }.items()
    }

    @staticmethod
    def valid_completion(data):
        choices = data.get("choices") if isinstance(data, dict) else None
        return (
            isinstance(choices, list)
            and bool(choices)
            and isinstance(choices[0], dict)
            and isinstance(choices[0].get("message"), dict)
        )

    @staticmethod
    def normalize_usage(values):
        result = dict(values)
        fallback = result.pop("deepseek_cached", None)
        if fallback is not None:
            result.setdefault("cached", fallback)
        return result

    @staticmethod
    def text(data):
        return data["choices"][0]["message"].get("content") or ""

    @staticmethod
    def validate_text(data):
        choice = data["choices"][0]
        message = choice["message"]
        content = message.get("content")
        has_content = isinstance(content, str) and bool(content.strip())
        if not has_content and choice.get("finish_reason") not in (
            None,
            "stop",
            "length",
        ):
            raise ValueError("reasoning did not complete normally")
        text = any(
            isinstance(message.get(field), str) and bool(message[field].strip())
            for field in ("content", "reasoning", "reasoning_content")
        )
        details = message.get("reasoning_details")
        if not text and not (
            isinstance(details, list) and any(isinstance(d, dict) and d for d in details)
        ):
            raise ValueError("missing text")

    @staticmethod
    def validate_tool(data):
        """A probe function call must include valid JSON object arguments."""
        if ChatProtocol.valid_completion(data) and not data["choices"][0]["message"].get(
            "tool_calls"
        ):
            raise ValueError("model answered without calling the probe tool")
        try:
            calls = data["choices"][0]["message"]["tool_calls"]
            if not isinstance(calls, list) or len(calls) != 1:
                raise ValueError("missing or ambiguous tool call")
            call = calls[0]
            function = call["function"]
            if call.get("type") != "function" or function["name"] != "phai_probe":
                raise ValueError("wrong function")
            arguments = function["arguments"]
            if not isinstance(arguments, str):
                raise ValueError("invalid function arguments")
            decoded = json.loads(arguments)
            json.dumps(
                decoded, allow_nan=False
            )  # Reject non-JSON NaN/Infinity accepted by Python's parser.
            if not isinstance(decoded, dict):
                raise ValueError("invalid function arguments")
        except (AttributeError, KeyError, IndexError, TypeError, ValueError) as exc:
            raise ValueError("model response has no valid phai_probe tool call") from exc


class ResponsesProtocol(ChatProtocol):
    """Native Responses requests, tool calls, text and reasoning readiness."""

    request_path = "/responses"
    output_token_fields = ("max_output_tokens",)
    protected_fields = frozenset({"model", "input", "stream", "tools", "tool_choice"})
    extra_body_paths = ("/responses",)
    stream_stop_event = "response.completed"
    response_selector = {"path": ["output"], "blocks": True, "fields": ["content", "summary"]}
    usage_paths = {
        (*prefix, "usage", *path): alias
        for prefix in ((), ("response",))
        for path, alias in {
            ("input_tokens",): "prompt",
            ("output_tokens",): "completion",
            ("total_tokens",): "total",
            ("input_tokens_details", "cached_tokens"): "cached",
            ("output_tokens_details", "reasoning_tokens"): "reasoning",
        }.items()
    }

    def probe_body(self, private, *, tool=False, **kwargs):
        body = super().probe_body(private, tool=tool, **kwargs)
        body["input"] = body.pop("messages")
        if tool:
            body["tools"] = [{"type": "function", **body["tools"][0]["function"]}]
        return body

    @staticmethod
    def valid_completion(data):
        return (
            isinstance(data, dict)
            and isinstance(data.get("output"), list)
            and data.get("status") in {"completed", "incomplete"}
        )

    @staticmethod
    def text(data):
        return "".join(
            block["text"]
            for item in data.get("output", [])
            if isinstance(item, dict)
            for block in item.get("content", [])
            if isinstance(block, dict)
            and block.get("type") == "output_text"
            and isinstance(block.get("text"), str)
        )

    def validate_text(self, data):
        if self.valid_completion(data):
            if self.text(data).strip():
                return
            if any(
                isinstance(item, dict)
                and item.get("type") == "reasoning"
                and (item.get("summary") or item.get("encrypted_content"))
                for item in data["output"]
            ):
                return
        raise ValueError("missing text")

    @staticmethod
    def validate_tool(data):
        calls = [
            item
            for item in data.get("output", [])
            if isinstance(item, dict) and item.get("type") == "function_call"
        ]
        ChatProtocol.validate_tool(
            {
                "choices": [
                    {
                        "message": {
                            "tool_calls": [{"type": "function", "function": call} for call in calls]
                        }
                    }
                ]
            }
        )


class MessagesProtocol(ModelProtocol):
    """Native Messages semantics, including cache-aware input usage."""

    output_token_fields = ("max_tokens",)
    probe_tool_choice = {"type": "auto"}
    request_path = "/v1/messages"
    protected_fields = _CHAT_FIELDS | {"system", "tools", "tool_choice", "thinking"}
    header_templates = (("x-api-key", "{api_key}"), ("anthropic-version", "2023-06-01"))
    forbidden_suffix = "/v1"
    extra_body_paths = ("/v1/messages",)
    auth_without_key = True
    usage_merge_mode = "accumulate"
    stream_stop_event = "message_stop"
    required_usage_fields = frozenset({"input", "completion"})
    rejects_malformed_events = True
    unsupported_request_fields = frozenset({"n"})

    response_selector = {
        "path": ["content"],
        "blocks": True,
        "fields": ["text", "thinking"],
    }
    usage_paths = {
        (*prefix, key): alias
        for prefix in (("usage",), ("message", "usage"))
        for key, alias in {
            "input_tokens": "input",
            "output_tokens": "completion",
            "cache_read_input_tokens": "cache_read",
            "cache_creation_input_tokens": "cache_creation",
        }.items()
    }

    @staticmethod
    def valid_completion(data):
        return (
            isinstance(data, dict)
            and data.get("type") == "message"
            and isinstance(data.get("content"), list)
        )

    @staticmethod
    def normalize_usage(values):
        result = {key: values[key] for key in ("completion", "cache_creation") if key in values}
        if "cache_read" in values:
            result["cached"] = values["cache_read"]
        if any(key in values for key in ("input", "cache_read", "cache_creation")):
            result["prompt"] = sum(
                values.get(key, 0) for key in ("input", "cache_read", "cache_creation")
            )
        if "prompt" in result and "completion" in result:
            result["total"] = result["prompt"] + result["completion"]
        return result

    @staticmethod
    def text(data):
        return "".join(
            block["text"]
            for block in data.get("content", [])
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )

    def validate_text(self, data):
        if not self.valid_completion(data):
            raise ValueError("missing text")
        if any(
            isinstance(block, dict)
            and block.get("type") in {"text", "thinking"}
            and isinstance(block.get(block["type"]), str)
            and block[block["type"]].strip()
            for block in data["content"]
        ):
            return
        raise ValueError("missing text")

    @staticmethod
    def validate_tool(data):
        calls = [
            b
            for b in data.get("content", [])
            if isinstance(b, dict) and b.get("type") == "tool_use"
        ]
        if not calls:
            raise ValueError("model answered without calling the probe tool")
        if (
            len(calls) != 1
            or calls[0].get("name") != "phai_probe"
            or not isinstance(calls[0].get("input"), dict)
        ):
            raise ValueError("model response has no valid phai_probe tool call")
        json.dumps(calls[0]["input"], allow_nan=False)

    def probe_body(self, private, *, tool=False, **kwargs):
        body = super().probe_body(private, tool=tool, **kwargs)
        if tool:
            function = body["tools"][0]["function"]
            body["tools"] = [
                {
                    "name": function["name"],
                    "description": function["description"],
                    "input_schema": function["parameters"],
                }
            ]
        return body


class GeminiProtocol(ModelProtocol):
    """Native Google Gemini Developer API (generateContent / streamGenerateContent)."""

    output_token_fields = ("maxOutputTokens",)
    probe_tool_choice = None
    request_path = "/v1beta/models"
    protected_fields = frozenset({"contents", "tools", "systemInstruction", "system_instruction"})
    header_templates = (("x-goog-api-key", "{api_key}"),)
    forbidden_suffix = "/v1beta"
    extra_body_paths = (":generateContent", ":streamGenerateContent")
    auth_without_key = False
    usage_merge_mode = "replace"
    stream_stop_event = None
    required_usage_fields = frozenset()
    rejects_malformed_events = False
    unsupported_request_fields = frozenset({"n"})

    response_selector = {
        "path": ["candidates", 0, "content", "parts"],
        "blocks": True,
        "fields": ["text"],
    }
    usage_paths = {
        ("usageMetadata", key): alias
        for key, alias in {
            "promptTokenCount": "prompt",
            "candidatesTokenCount": "candidates",
            "thoughtsTokenCount": "reasoning",
            "cachedContentTokenCount": "cached",
            "totalTokenCount": "total",
        }.items()
    }

    def url(self, base_url, model=None):
        root = super().url(base_url)
        if model:
            return f"{root}/{model}:generateContent"
        return root

    @staticmethod
    def valid_model_id(model_id: str) -> bool:
        return all(
            segment not in {".", ".."} and re.fullmatch(r"[A-Za-z0-9._-]+", segment)
            for segment in model_id.split("/")
        )

    @classmethod
    def matches_path(cls, path):
        """Return (model_id, action) for a Gemini Developer API generation path, else None."""
        prefix = "/v1beta/models/"
        if not path.startswith(prefix):
            return None
        rest = path.removeprefix(prefix)
        for action in cls.extra_body_paths:
            if rest.endswith(action):
                model_id = rest.removesuffix(action)
                if cls.valid_model_id(model_id):
                    return model_id, action
        return None

    @staticmethod
    def normalize_usage(values):
        result = {}
        if "prompt" in values:
            result["prompt"] = values["prompt"]
        if "cached" in values:
            result["cached"] = values["cached"]
        if "reasoning" in values:
            result["reasoning"] = values["reasoning"]
        if "candidates" in values or "reasoning" in values:
            # Count output once including thinking tokens; keep reasoning separately.
            result["completion"] = values.get("candidates", 0) + values.get("reasoning", 0)
        if "total" in values:
            result["total"] = values["total"]
        elif "prompt" in result and "completion" in result:
            result["total"] = result["prompt"] + result["completion"]
        return result

    @staticmethod
    def valid_completion(data):
        candidates = data.get("candidates") if isinstance(data, dict) else None
        return (
            isinstance(candidates, list)
            and bool(candidates)
            and isinstance(candidates[0], dict)
            and isinstance(candidates[0].get("content"), dict)
            and isinstance(candidates[0]["content"].get("parts"), list)
        )

    @staticmethod
    def text(data):
        if not GeminiProtocol.valid_completion(data):
            return ""
        return "".join(
            part["text"]
            for part in data["candidates"][0]["content"]["parts"]
            if isinstance(part, dict)
            and isinstance(part.get("text"), str)
            and not part.get("thought")
        )

    def validate_text(self, data):
        if not self.valid_completion(data):
            raise ValueError("missing text")
        if any(
            isinstance(part, dict)
            and isinstance(part.get("text"), str)
            and bool(part["text"].strip())
            for part in data["candidates"][0]["content"]["parts"]
        ):
            return
        raise ValueError("missing text")

    @staticmethod
    def validate_tool(data):
        if not GeminiProtocol.valid_completion(data):
            raise ValueError("model response has no valid phai_probe tool call")
        calls = [
            part["functionCall"]
            for part in data["candidates"][0]["content"]["parts"]
            if isinstance(part, dict) and isinstance(part.get("functionCall"), dict)
        ]
        if not calls:
            raise ValueError("model answered without calling the probe tool")
        if (
            len(calls) != 1
            or calls[0].get("name") != "phai_probe"
            or not isinstance(calls[0].get("args", {}), dict)
        ):
            raise ValueError("model response has no valid phai_probe tool call")
        json.dumps(calls[0].get("args", {}), allow_nan=False)

    def probe_body(self, private, *, tool=False, text_max_tokens=512, tool_max_tokens=8192):
        extra = private.get("extra_body", {})
        default_limit = tool_max_tokens if tool else text_max_tokens
        role_limit = private.get("max_output_tokens") or default_limit
        if type(role_limit) is not int or role_limit <= 0:
            raise ValueError("maxOutputTokens must be a positive integer")
        limit = min(role_limit, default_limit)
        gen_cfg = dict(extra.get("generationConfig", {}))
        gen_cfg["maxOutputTokens"] = limit
        body = {
            **extra,
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": "Call phai_probe with an empty JSON object."
                            if tool
                            else "Reply OK."
                        }
                    ],
                }
            ],
            "generationConfig": gen_cfg,
        }
        if tool:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": "phai_probe",
                            "description": "Confirm tool-call support.",
                            "parameters": {"type": "OBJECT", "properties": {}},
                        }
                    ]
                }
            ]
        return body


_PROTOCOLS = {
    "openai-chat": ChatProtocol("openai-chat"),
    "openai-responses": ResponsesProtocol("openai-responses"),
    "anthropic-messages": MessagesProtocol("anthropic-messages"),
    "google-gemini": GeminiProtocol("google-gemini"),
}


def get_protocol(provider="openai-chat"):
    """Resolve only explicitly supported providers; default preserves Chat behavior."""
    try:
        return _PROTOCOLS[provider]
    except KeyError:
        raise ValueError(f"unsupported model provider: {provider}") from None


def get_agent_protocol(provider, agent_protocol=None):
    """Resolve the opted-in wire protocol, allowing only explicit Chat conversion."""
    upstream = get_protocol(provider)
    if agent_protocol is None:
        return upstream
    agent = get_protocol(agent_protocol)
    if agent_protocol == "google-gemini":
        if provider != "google-gemini":
            raise ValueError(f"agent_protocol={agent_protocol} cannot use provider={provider}")
        return agent
    if provider not in (agent_protocol, "openai-chat"):
        raise ValueError(f"agent_protocol={agent_protocol} cannot use provider={provider}")
    return agent
