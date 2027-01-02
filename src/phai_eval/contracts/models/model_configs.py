"""Public model roles, independent of transport, credentials and execution."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from phai_eval.contracts.base.benchmark_types import benchmark_type
from phai_eval.contracts.base.layout import MODEL_ROLE as ROLE
from phai_eval.contracts.base.strict import Strict
from phai_eval.contracts.models.model_protocols import GeminiProtocol, get_protocol

_DEFER_EXTRA_BODY = ContextVar("defer_extra_body_check", default=False)


@contextmanager
def deferred_extra_body_check() -> Iterator[None]:
    """Let an enclosing Config check extra_body once, against the effective protocol.

    Codex rewrites provider from upstream_api after Models are built, so checking at
    construction against the declared provider would reject fields the effective
    protocol allows (ADR 0066 section 2). The owner must call protocol_fields() itself.
    """
    token = _DEFER_EXTRA_BODY.set(True)
    try:
        yield
    finally:
        _DEFER_EXTRA_BODY.reset(token)


class Model(Strict):
    """OpenAI-compatible model endpoint; secrets only via auth_env."""

    base_url: str
    name: str
    provider: Literal["openai-chat", "openai-responses", "anthropic-messages", "google-gemini"] = (
        "openai-chat"
    )
    context_window: int | None = Field(default=None, gt=0, strict=True)
    max_output_tokens: int | None = Field(default=None, gt=0, strict=True)
    tool_search: bool | None = Field(default=None, strict=True)
    auth_env: str | None = None
    extra_body: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def protocol_fields(self):
        """Validate the endpoint root and fields owned by the selected protocol."""
        protocol = get_protocol(self.provider)
        protocol.url(self.base_url)
        if isinstance(protocol, GeminiProtocol) and not protocol.valid_model_id(self.name):
            raise ValueError("invalid Gemini model ID")
        if _DEFER_EXTRA_BODY.get():
            return self
        self.check_extra_body()
        return self

    def check_extra_body(self):
        """Reject extra_body keys the effective protocol owns."""
        if set(self.extra_body) & get_protocol(self.provider).protected_fields:
            raise ValueError("model extra_body cannot override fixed request fields")

    @field_validator("base_url")
    @classmethod
    def url(cls, value):
        """HTTP(S) base URL without credentials, query or fragment."""
        from urllib.parse import urlsplit

        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "model base_url must use HTTP or HTTPS, without credentials, query or fragment"
            )
        return value


# Per-role fields that say where and with which credential a model is reached, not
# what the model is. A retry may change only these (ADR 0032): the same checkpoint
# served from another worker keeps every identity and sampling field.
TRANSPORT_FIELDS = frozenset({"base_url", "auth_env"})


def models_from(config):
    """Normalize legacy [model] to agent without changing stored legacy configs."""
    model, models = config.get("model"), config.get("models")
    if model is not None and models is not None:
        raise ValueError("use [model] or [models], not both")
    if models is not None:
        if not models or ("agent" not in models and self_check_mode(config) is None):
            raise ValueError("[models] requires agent")
        if any(not ROLE.fullmatch(role) for role in models):
            raise ValueError("model role must be a safe name")
        return models
    return {"agent": model} if model is not None else {}


def self_check_mode(config):
    """Identify a check by its package-owned agent, including Harbor defaults."""
    harness = config.get("harness") or {}
    declaration = harness.get("self_check")
    if declaration is None:
        if benchmark_type(harness).package:
            return None
        declaration = {}
    if harness.get("agent") == declaration.get("empty_agent", "nop"):
        return "empty"
    if not declaration.get("no_reference") and harness.get("agent") == declaration.get(
        "reference_agent", "oracle"
    ):
        return "reference"
    return None


def required_model_roles(config, mode=None):
    """Union resolved declarations, applying the package's per-mode check policy."""
    required = set()
    for section in ("harness", "benchmark"):
        required.update(((config.get(section) or {}).get("roles") or {}).get("required", []))
    required = required or {"agent"}
    if mode is None:
        return required
    if mode not in {"reference", "empty"}:
        raise ValueError(f"unknown self-check mode: {mode}")
    declaration = (config.get("harness") or {}).get("self_check") or {}
    override = declaration.get(f"{mode}_roles")
    if override is not None:
        return set(override)
    return required - {"agent"} if mode == "reference" else set()


def judge_required(config):
    """Whether the ordinary run's declarations require a judge for verification."""
    return "judge" in required_model_roles(config)


def validate_model_roles(config, *, require_models=False):
    """Reject missing or unknown roles once the Harness declaration is resolved."""
    models = models_from(config)
    if not models and not require_models:  # Publishable recipes may leave models unset.
        return
    mode = self_check_mode(config)
    required = required_model_roles(config, mode)
    allowed = required | required_model_roles(config)
    missing, unknown = required - set(models), set(models) - allowed
    context = f" ({mode} self-check mode)" if mode else ""
    if missing:
        raise ValueError("missing model roles: " + ", ".join(sorted(missing)) + context)
    if unknown:
        raise ValueError("unknown model roles: " + ", ".join(sorted(unknown)) + context)
    if "judge" in models and models["judge"].get("provider", "openai-chat") != "openai-chat":
        raise ValueError("judge provider must be openai-chat")
