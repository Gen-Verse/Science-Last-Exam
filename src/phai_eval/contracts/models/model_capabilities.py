"""Translate public model capabilities into runtime-owned parameter vocabularies."""

import re
from copy import deepcopy
from pathlib import Path

from phai_eval.contracts.base.benchmark_types import benchmark_type
from phai_eval.contracts.models.model_configs import models_from
from phai_eval.contracts.models.model_names import openai_litellm_model_name
from phai_eval.contracts.packages.evaluation_parameters import (
    builtin_family,
    resolve_harness_parameters,
)
from phai_eval.contracts.packages.harness_manifest import TOKEN_LIMITS, read_harness_manifest

_CAPABILITIES = (*TOKEN_LIMITS, "tool_search")
_OUTPUT_LIMITS = ("max_tokens", "max_completion_tokens", "max_output_tokens")
_CODEX_PROTOCOLS = {"openai-chat": "chat", "openai-responses": "responses"}


_UNSUPPORTED_NOTES = {
    ("codex", "max_output_tokens"): (
        "; Codex does not accept or map max_output_tokens, so setting it has no effect"
        " on Codex runs (the model's own output limit applies)"
    ),
}


def capabilities_resolved(config):
    """A released recipe/component must resolve before selecting its runtime vocabulary."""
    harness = config.get("harness", {})
    selected = any(harness.get(key) for key in ("path", "agent", "entry"))
    remote = config.get("recipe") or harness.get("address") or harness.get("digest")
    return selected or not remote


def runtime_family(harness):
    path = harness.get("path")
    manifest = Path(path) / "phai-harness.toml" if path else None
    declaration = read_harness_manifest(manifest) if manifest and manifest.is_file() else harness
    family = (declaration.get("model") or {}).get("capabilities")
    if family:
        return family
    if any(harness.get(key) for key in ("path", "address", "digest")):
        return None
    if benchmark_type(harness).package:
        return None
    return builtin_family(harness.get("agent", "terminus-2"))


def resolve_codex_protocol(provider, upstream):
    """An authored Codex route wins; otherwise use provider or Codex's default."""
    if upstream is not None and upstream not in ("chat", "responses"):
        raise ValueError("Codex upstream_api must be chat or responses")
    if upstream is None:
        if provider is not None and provider not in _CODEX_PROTOCOLS:
            raise ValueError("Codex model.provider must be openai-chat or openai-responses")
        upstream = _CODEX_PROTOCOLS.get(provider, "responses")
    return "openai-" + upstream, upstream


def protocol_warning(role, provider, upstream, effective):
    if provider is not None and upstream is not None and provider != effective:
        return (
            f"model role {role}: provider {provider} does not match Codex upstream_api "
            f"{upstream}; readiness uses {effective}"
        )
    return None


def _set_missing(values, explicit, path, value):
    target, authored = values, explicit
    for part in path[:-1]:
        if part in authored and not isinstance(authored[part], dict):
            return False
        authored = authored.get(part, {})
        if not isinstance(target.get(part), dict):
            target[part] = {}
        target = target[part]
    if path[-1] in authored:
        return False
    target[path[-1]] = value
    return True


class _Mapping:
    def __init__(self, harness, models, kwargs, prefix):
        self.models, self.prefix = models, prefix
        self.values = (
            deepcopy(kwargs) if kwargs is not None else resolve_harness_parameters(harness)
        )
        self.explicit = harness.get("kwargs", {})
        self.origins = {}

    def put(self, path, field, *, value=None, role="agent", origin=None):
        value = self.models.get(role, {}).get(field) if value is None else value
        if value is None:
            return
        parts = (path,) if isinstance(path, str) else path
        if _set_missing(self.values, self.explicit, parts, value):
            prefix = self.prefix if self.prefix == "model" else f"{self.prefix}.{role}"
            self.origins[".".join(parts)] = origin or f"{prefix}.{field}"


def _has_output_limit(values):
    return isinstance(values, dict) and any(key in values for key in _OUTPUT_LIMITS)


def _token_limits(mapping):
    for field in TOKEN_LIMITS:
        mapping.put(field, field)
    return set(TOKEN_LIMITS)


def _claude(mapping):
    supported = _token_limits(mapping)
    mapping.put("tool_search", "tool_search")
    return supported | {"tool_search"}


def _codex(mapping):
    mapping.put(("config", "model_context_window"), "context_window")
    config = mapping.values.get("config") or {}
    window = config.get("model_context_window") if isinstance(config, dict) else None
    if type(window) is int:
        explicit = mapping.explicit.get("config") or {}
        origin = (
            "harness.kwargs.config.model_context_window"
            if isinstance(explicit, dict) and "model_context_window" in explicit
            else mapping.origins.get("config.model_context_window")
        )
        if origin:
            mapping.put(
                ("config", "model_auto_compact_token_limit"),
                "context_window",
                value=window * 9 // 10,
                origin=origin,
            )
    provider = mapping.models.get("agent", {}).get("provider")
    _, upstream = resolve_codex_protocol(provider, mapping.explicit.get("upstream_api"))
    mapping.put("upstream_api", "provider", value=upstream)
    return {"context_window"}


def _terminus(mapping):
    mapping.put(("model_info", "max_input_tokens"), "context_window")
    mapping.put(("model_info", "max_output_tokens"), "max_output_tokens")
    if not _has_output_limit(mapping.explicit.get("llm_call_kwargs")):
        mapping.put(("llm_call_kwargs", "max_tokens"), "max_output_tokens")
    return {"context_window", "max_output_tokens"}


def _mini(mapping):
    model = mapping.models.get("agent", {})
    name = openai_litellm_model_name(model.get("name", ""))
    if not mapping.explicit.get("litellm_model_registry_file"):
        mapping.put(("litellm_model_registry", name, "max_input_tokens"), "context_window")
        mapping.put(("litellm_model_registry", name, "max_output_tokens"), "max_output_tokens")
    config = mapping.explicit.get("config") or {}
    call = config.get("model", {}).get("model_kwargs", {}) if isinstance(config, dict) else {}
    if not _has_output_limit(call) and not _has_output_limit(mapping.explicit):
        mapping.put("max_tokens", "max_output_tokens")
    return {"context_window", "max_output_tokens"}


def _tau2(mapping):
    for role, suffix in (("agent", "agent"), ("user_simulator", "user")):
        if not _has_output_limit(mapping.explicit.get("llm_args_" + suffix)):
            mapping.put(("llm_args_" + suffix, "max_tokens"), "max_output_tokens", role=role)
    return {"max_output_tokens"}


_MAPPERS = {
    "claude": _claude,
    "codex": _codex,
    "terminus": _terminus,
    "mini": _mini,
    "tau2": _tau2,
    "token-limits": _token_limits,
}


def resolve_capabilities(harness, models, *, kwargs=None, model_prefix="models"):
    """Return effective kwargs, mapped leaf origins and unsupported-capability warnings.

    Package defaults are below model capabilities; authored kwargs are above them.
    Mapping never changes the input or invents an unspecified token limit.
    """
    family = runtime_family(harness)
    mapping = _Mapping(harness, models, kwargs, model_prefix)
    supported = _MAPPERS[family](mapping) if family in _MAPPERS else set()
    warnings = [
        f"model role {role}: {field} is unsupported by {family or 'this harness'}"
        + _UNSUPPORTED_NOTES.get((family, field), "")
        for role, model in models.items()
        for field in _CAPABILITIES
        if model.get(field) is not None and field not in supported
    ]
    return mapping.values, mapping.origins, warnings


def capability_warnings(config):
    """Advisories shared by submit-time output and persisted effective config."""
    if not capabilities_resolved(config):
        return []
    models = models_from(config)
    harness = config.get("harness", {})
    _, _, warnings = resolve_capabilities(harness, models)
    family = runtime_family(harness)
    for role, model in models.items():
        name = model.get("name", "").rsplit("/", 1)[-1].lower()
        reasoning = name.startswith(("gpt-", "claude-")) or re.match(r"^o\d+(?:-|$)", name)
        provider = model.get("provider", "openai-chat")
        if role == "agent" and family == "codex":
            upstream = harness.get("kwargs", {}).get("upstream_api")
            provider, _ = resolve_codex_protocol(model.get("provider"), upstream)
            warning = protocol_warning(role, model.get("provider"), upstream, provider)
            if warning:
                warnings.append(warning)
        chat = provider == "openai-chat"
        if reasoning and chat:
            warnings.append(
                f"model role {role} ({model['name']}) on a Chat route: reasoning is dropped; "
                "scores are not comparable with native reasoning routes"
            )
    return warnings
