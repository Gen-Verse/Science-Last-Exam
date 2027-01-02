"""Read inert Harness declarations and validate their model bindings."""

import tomllib
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, JsonValue, model_validator

from phai_eval.contracts.base.benchmark_types import benchmark_type, reject_removed_kind
from phai_eval.contracts.base.file_signature import cached_file, copy_declaration
from phai_eval.contracts.base.layout import MODEL_ROLE
from phai_eval.contracts.base.strict import Strict
from phai_eval.contracts.packages.evaluation_parameters import _raw_manifest, read_parameters
from phai_eval.contracts.scoring.benchmark_metrics import SuccessDefinition, resolve_success
from phai_eval.contracts.scoring.headline import validate_headline
from phai_eval.contracts.scoring.metric_contract import is_v1, validate_contract

HARNESS_DECLARATION_KEYS = {
    "schema_version",
    "kind",
    "version",
    "agent",
    "runtime",
    "kwargs",
    "upstream",
    "roles",
    "entry",
    "capabilities",
    "evaluation",
    "replay",
    "model",
    "self_check",
    "reasoning_evidence",
    "metrics",
    "headline",
}


class HarnessMetrics(Strict):
    """Package defaults for the benchmark's success rule."""

    success: SuccessDefinition


class ReasoningEvidence(Strict):
    """Package-owned evidence expectation, conditional on effective kwargs."""

    kind: Literal["encrypted_content"]
    model_prefixes: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1)
    when_kwargs: dict[str, JsonValue] = Field(default_factory=dict)


CapabilityFamily = Literal["claude", "codex", "tau2", "mini", "terminus", "token-limits"]
TOKEN_LIMITS = ("context_window", "max_output_tokens")


class HarnessModel(Strict):
    """Wire protocols supported by a package and its native connection binding."""

    protocols: list[
        Literal["openai-chat", "openai-responses", "anthropic-messages", "google-gemini"]
    ] = Field(min_length=1)
    capabilities: CapabilityFamily | None = None
    connection: Literal["openai", "anthropic", "gemini"]
    agent_protocol: (
        Literal["openai-chat", "openai-responses", "anthropic-messages", "google-gemini"] | None
    ) = None
    hooks: (
        Annotated[str, Field(pattern=r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*$")] | None
    ) = None

    @model_validator(mode="after")
    def supported_binding(self):
        if self.hooks is not None and self.agent_protocol is None:
            raise ValueError("model.hooks requires model.agent_protocol")
        if len(self.protocols) != len(set(self.protocols)):
            raise ValueError("model.protocols must be unique")
        if self.connection == "openai" and (
            {"anthropic-messages", "google-gemini"} & set(self.protocols)
        ):
            raise ValueError("openai model connection supports only openai-chat/openai-responses")
        if self.connection == "gemini" and set(self.protocols) != {"google-gemini"}:
            raise ValueError("gemini model connection supports only google-gemini")
        if self.connection == "anthropic" and "google-gemini" in self.protocols:
            raise ValueError(
                "anthropic model connection supports only anthropic-messages/openai-chat"
            )
        if self.agent_protocol is not None:
            expected = {
                "anthropic-messages": "anthropic",
                "google-gemini": "gemini",
            }.get(self.agent_protocol, "openai")
            if self.connection != expected:
                raise ValueError("model.agent_protocol must match the model connection")
        return self


class HarnessSelfCheck(Strict):
    """Package-owned agents and shared scoring files for task self-checks."""

    reference_agent: str = Field(default="oracle", min_length=1)
    empty_agent: str = Field(default="nop", min_length=1)
    scoring_paths: list[str] | None = None
    task_data: list[str] | None = None
    no_reference: str | None = Field(default=None, min_length=1)
    reference_roles: list[Annotated[str, Field(pattern=MODEL_ROLE.pattern)]] | None = None
    empty_roles: list[Annotated[str, Field(pattern=MODEL_ROLE.pattern)]] | None = None

    @model_validator(mode="after")
    def valid_paths(self):
        for field in ("reference_roles", "empty_roles"):
            roles = getattr(self, field)
            if roles is not None and len(roles) != len(set(roles)):
                raise ValueError(f"self_check.{field} must be unique")
        for field, boundary in (("scoring_paths", "package"), ("task_data", "benchmark")):
            for value in getattr(self, field) or []:
                path = Path(value)
                if not value or path.is_absolute() or ".." in path.parts or "\\" in value:
                    raise ValueError(f"self_check.{field} must stay inside the {boundary}")
        if self.reference_agent == self.empty_agent:
            raise ValueError("self-check reference and empty agents must differ")
        return self


def discover_harnesses(root):
    """Read the packages present in a checkout or portable export."""
    return {
        package: read_harness_manifest(manifest)
        for package in sorted(Path(root).iterdir())
        if (manifest := package / "phai-harness.toml").is_file()
    }


def _model_declaration(parameters, declaration):
    binding = HarnessModel.model_validate(declaration["model"])
    if binding.agent_protocol is not None:
        if benchmark_type(declaration).package:
            raise ValueError("model.agent_protocol requires Harbor kind")
        # Persist the binding for consumers that only receive the resolved declaration.
        if binding.capabilities is None and parameters.is_file():
            schema = read_parameters(parameters)
            if all(schema.get(key, {}).get("type") == "integer" for key in TOKEN_LIMITS):
                binding.capabilities = "token-limits"
    return binding.model_dump(exclude_none=True)


def read_harness_manifest(path):
    """Validate declaration structure before a loader merges user overrides."""
    if not isinstance(path, Path):
        path = Path(path)
    return copy_declaration(_validated_manifest(path, path.with_name("parameters.toml")))


@cached_file
def _validated_manifest(path, parameters):
    try:
        declaration = _raw_manifest(path).copy()
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"{path}: invalid TOML: {error}") from error
    reject_removed_kind(declaration.get("kind"))
    if declaration.get("schema_version") != 1 or set(declaration) - HARNESS_DECLARATION_KEYS:
        raise ValueError(f"{path}: unsupported harness declaration; expected schema_version=1")
    if "self_check" in declaration:
        declaration["self_check"] = HarnessSelfCheck.model_validate(
            declaration["self_check"]
        ).model_dump(exclude_none=True)
    if "headline" in declaration:
        declaration["headline"] = validate_headline(declaration["headline"])
    if "model" in declaration:
        declaration["model"] = _model_declaration(parameters, declaration)
    if "reasoning_evidence" in declaration:
        declaration["reasoning_evidence"] = ReasoningEvidence.model_validate(
            declaration["reasoning_evidence"]
        ).model_dump()
    if "metrics" in declaration:
        if is_v1(declaration["metrics"]):
            if "headline" in declaration:
                raise ValueError("cannot mix v0 headline with v1 metrics")
            declaration["metrics"] = validate_contract(declaration["metrics"])
        else:
            metrics = HarnessMetrics.model_validate(declaration["metrics"]).model_dump(
                exclude_none=True
            )
            declaration["metrics"] = {"success": resolve_success(metrics)}
    return declaration


def package_success_default(package):
    """Read an inert success default from immutable native package bytes."""
    path = Path(package) / "phai-harness.toml" if package is not None else None
    declaration = read_harness_manifest(path) if path and path.is_file() else {}
    return declaration.get("metrics", {}).get("success")


def package_model_binding(package):
    """Return declared protocols, with the original Chat binding for old packages."""
    path = Path(package) / "phai-harness.toml" if package is not None else None
    declaration = read_harness_manifest(path) if path and path.is_file() else {}
    return HarnessModel.model_validate(
        declaration.get("model", {"protocols": ["openai-chat"], "connection": "openai"})
    )


def harness_model_binding(harness):
    """Prefer immutable package bytes, otherwise use an already resolved declaration."""
    package = Path(harness["path"]) if harness.get("path") else None
    if package is not None and (package / "phai-harness.toml").is_file():
        return package_model_binding(package)
    return HarnessModel.model_validate(
        harness.get("model") or {"protocols": ["openai-chat"], "connection": "openai"}
    )
