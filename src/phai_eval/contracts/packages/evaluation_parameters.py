"""Read inert package parameter declarations without importing harness code."""

from __future__ import annotations

import copy
import math
import tomllib
from pathlib import Path

from phai_eval.contracts.base.benchmark_types import benchmark_type
from phai_eval.contracts.base.file_signature import cached_file, copy_declaration, declaration_path
from phai_eval.contracts.base.layout import input_dir
from phai_eval.contracts.packages.native_parameters import benchmark_parameters
from phai_eval.sdk.mini_swe_pins import MINI_PARAMETER_FILE

PINNED_MINI = "phai_eval.sdk.mini_swe_pins:PinnedMiniSweAgent"
BUILTIN_FAMILIES = {
    "terminus-2": "terminus",
    "mini": "mini",
    "mini-swe-agent": "mini",
    PINNED_MINI: "mini",
}
BUILTIN_PARAMETER_FILES = {
    name: MINI_PARAMETER_FILE
    if name == "mini"
    else Path(__file__).with_name("resources") / f"{name}-parameters.toml"
    for name in {"harbor", *BUILTIN_FAMILIES.values()}
}
_TYPES = {
    "integer": lambda value: type(value) is int,
    "number": lambda value: type(value) in (int, float) and math.isfinite(value),
    "boolean": lambda value: type(value) is bool,
    "string": lambda value: isinstance(value, str),
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
}


def read_parameters(path):
    """Load and check a schema containing types, defaults and descriptions."""
    return copy_declaration(_parameters(Path(path)))


@cached_file
def _parameters(path):
    data = tomllib.loads(path.read_text())
    if set(data) != {"parameters"} or not isinstance(data["parameters"], dict):
        raise ValueError(f"{path}: expected a parameters table")
    for name, declaration in data["parameters"].items():
        _check_declaration(name, declaration, path)
        if "default" in declaration:
            _validate(name, declaration["default"], declaration)
    return data["parameters"]


def _check_declaration(name, declaration, path):
    allowed = {
        "type",
        "description",
        "default",
        "nullable",
        "enum",
        "minimum",
        "maximum",
        "exclusive_minimum",
    }
    if not isinstance(declaration, dict) or set(declaration) - allowed:
        raise ValueError(f"{path}: {name} has unsupported declaration fields")
    types = declaration.get("type", [])
    types = types if isinstance(types, list) else [types]
    if not types or any(not isinstance(kind, str) or kind not in _TYPES for kind in types):
        raise ValueError(f"{path}: {name} requires supported parameter types")
    if not isinstance(declaration.get("description"), str) or not declaration["description"]:
        raise ValueError(f"{path}: {name} requires a description")
    if "nullable" in declaration and type(declaration["nullable"]) is not bool:
        raise ValueError(f"{path}: {name}.nullable must be boolean")
    if "default" not in declaration and not declaration.get("nullable"):
        raise ValueError(f"{path}: {name} requires a default or nullable=true")
    for bound in ("minimum", "maximum", "exclusive_minimum"):
        if bound in declaration and (
            not set(types) <= {"number", "integer"} or not _TYPES["number"](declaration[bound])
        ):
            raise ValueError(f"{path}: {name}.{bound} requires a finite numeric bound")
    if "enum" in declaration and (
        not isinstance(declaration["enum"], list) or not declaration["enum"]
    ):
        raise ValueError(f"{path}: {name}.enum must be a nonempty list")


def _validate(name, value, declaration):
    valid = value is None and declaration.get("nullable", False)
    types = declaration["type"]
    types = types if isinstance(types, list) else [types]
    if not valid and not any(_TYPES[kind](value) for kind in types):
        raise ValueError(f"harness.kwargs.{name} must be {declaration['type']}")
    if value is None:
        return
    for bound, compare in (
        ("minimum", lambda a, b: a >= b),
        ("exclusive_minimum", lambda a, b: a > b),
        ("maximum", lambda a, b: a <= b),
    ):
        if bound in declaration and not compare(value, declaration[bound]):
            raise ValueError(f"harness.kwargs.{name} violates {bound}={declaration[bound]}")
    if "enum" in declaration and value not in declaration["enum"]:
        raise ValueError(f"harness.kwargs.{name} must be one of {declaration['enum']}")


def harbor_parameter_names():
    """Legacy timeout aliases shared by generation and artifact replay."""
    return tuple(_parameters(BUILTIN_PARAMETER_FILES["harbor"]))


def harness_package(harness, *, package=None, root=None):
    """Locate inert package files from an explicit directory, local path or input root.

    Clients without downloaded published bytes return None; they must defer
    unknown-key diagnostics until control/execution can resolve the digest.
    """
    if package is not None:
        return package if isinstance(package, Path) else Path(package)
    if harness.get("path"):
        return Path(harness["path"])
    if root is not None and harness.get("digest"):
        return input_dir(root, harness["digest"])
    return None


def builtin_family(agent):
    # Published recipes can reference the SDK compatibility module.
    if isinstance(agent, str) and agent.endswith(
        ".execution.harbor.mini_swe_agent:PinnedMiniSweAgent"
    ):
        agent = PINNED_MINI
    return BUILTIN_FAMILIES.get(agent)


def parameter_schema(harness, *, package=None):
    """Return defaults/docs and whether an agent declaration is available offline."""
    schema, strict = _parameter_schema(harness, package)
    return copy_declaration(schema), strict


@cached_file
def _raw_manifest(path):
    # Parameter-only callers also accept partial, unvalidated declarations.
    return tomllib.loads(path.read_text())


def _parameter_schema(harness, package):
    operation = benchmark_type(harness)
    schema = {} if operation.package else _parameters(BUILTIN_PARAMETER_FILES["harbor"]).copy()
    root = harness_package(harness, package=package)
    path = declaration_path(root, "parameters.toml") if root else None
    strict = bool(path and path.is_file())
    if strict and not operation.package:
        manifest = declaration_path(root, "phai-harness.toml")
        if manifest.is_file():
            declared = _raw_manifest(manifest).get("agent")
            # A package can expose a distinct verifier/oracle agent; its constructor
            # options are not the default generation agent's declared parameters.
            if declared and harness.get("agent", declared) != declared:
                strict = False
    if strict:
        custom = _parameters(path)
        overlap = schema.keys() & custom.keys()
        if overlap:
            raise ValueError(f"package redeclares Harbor parameters: {sorted(overlap)}")
        schema.update(custom)
    elif not operation.package:
        family = builtin_family(harness.get("agent", "terminus-2"))
        # A remote package may replace the default agent once resolved.
        if family and not (harness.get("address") or harness.get("digest")):
            schema.update(_parameters(BUILTIN_PARAMETER_FILES[family]))
            strict = True
    return schema, strict


def resolve_harness_parameters(harness, *, package=None):
    """Resolve documented defaults under open, unvalidated user overrides."""
    schema, _ = _parameter_schema(harness, package)
    values = harness.get("kwargs", {})
    if not isinstance(values, dict):
        raise ValueError("harness.kwargs must be a table")
    # Every validated declaration has a default or allows None.
    result = {name: copy_declaration(spec.get("default")) for name, spec in schema.items()}
    for name, value in values.items():
        result[name] = copy.deepcopy(value)
    return result


def parameter_warnings(harness, *, package=None, require_model_limits=False):
    """Return advisory diagnostics without printing or importing user code."""
    schema, strict = _parameter_schema(harness, package)
    messages = []
    declaration = harness
    root = harness_package(harness, package=package)
    manifest = declaration_path(root, "phai-harness.toml") if root else None
    if manifest and manifest.is_file():
        declaration = {**_raw_manifest(manifest), **harness}
    legacy = benchmark_parameters(declaration)
    native = benchmark_type(harness).package
    harbor_names = () if native else harbor_parameter_names()
    for name, value in harness.get("kwargs", {}).items():
        if name not in schema and (
            strict or root is not None or not (harness.get("address") or harness.get("digest"))
        ):
            messages.append(f"unknown harness.kwargs.{name}: passed through to the harness")
        elif name in schema:
            try:
                _validate(name, value, schema[name])
            except ValueError as error:
                messages.append(f"{error}; passed through to the harness")
        if native and name in legacy:
            messages.append(f"harness.kwargs.{name} is deprecated; use benchmark.overrides.{name}")
        if name in harbor_names:
            component = "agent" if name.startswith("override_") else "trial"
            messages.append(
                f"harness.kwargs.{name} is deprecated; use harness.harbor.{component}.{name}"
            )
    if require_model_limits:
        messages.extend(model_limit_warnings(harness))
    return messages


def model_limits_required(config):
    """Recipes opt in to member-set model-limit prompts through metadata."""
    return config.get("metadata", {}).get("member_set_model_limits") is True


def _positive_limit(table, *fields):
    return isinstance(table, dict) and any(
        type(table.get(field)) is int and table[field] > 0 for field in fields
    )


def _output_limit(table):
    return _positive_limit(table, "max_tokens", "max_completion_tokens", "max_output_tokens")


def model_limit_warnings(harness):
    """Ask for opted-in model limits without inferring intent from partial tables."""
    kwargs = harness.get("kwargs", {})
    messages = []
    info = kwargs.get("model_info")
    if isinstance(info, dict):
        for field in ("max_input_tokens", "max_output_tokens"):
            aliases = (field,)
            if field == "max_input_tokens" and info.get(field) is None:
                aliases = ("max_tokens",)
            if not _positive_limit(info, *aliases):
                messages.append(
                    f"set harness.kwargs.model_info.{field} to your model limit (positive integer)"
                )
    call = kwargs.get("llm_call_kwargs")
    if isinstance(call, dict) and not _output_limit(call):
        messages.append("set harness.kwargs.llm_call_kwargs.max_tokens to your model output limit")
    if "litellm_model_registry" in kwargs or kwargs.get("litellm_model_registry_file"):
        if not kwargs.get("litellm_model_registry_file"):
            messages.extend(_registry_limit_warnings(kwargs["litellm_model_registry"]))
        config = kwargs.get("config") or {}
        model = config.get("model", {}) if isinstance(config, dict) else {}
        model_kwargs = model.get("model_kwargs", {}) if isinstance(model, dict) else {}
        if not _output_limit(kwargs) and not _output_limit(model_kwargs):
            messages.append("set harness.kwargs.max_tokens to your model output limit")
    return messages


def _registry_limit_warnings(registry):
    messages = []
    for field in ("max_input_tokens", "max_output_tokens"):
        if (
            not isinstance(registry, dict)
            or not registry
            or any(not _positive_limit(info, field) for info in registry.values())
        ):
            messages.append(
                "set harness.kwargs.litellm_model_registry entries (provider/model) "
                f"with {field} to your model limit (positive integer)"
            )
    return messages


def parameter_validation_deferred(harness, *, recipe=None, package=None):
    """Explain offline limits without claiming released-package validation succeeded."""
    if recipe and not any(harness.get(key) for key in ("path", "address", "digest", "agent")):
        return ["harness.kwargs package schema requires resolved recipe Harness"]
    if (harness.get("address") or harness.get("digest")) and harness_package(
        harness, package=package
    ) is None:
        return ["harness.kwargs package schema requires resolved Harness input"]
    if not _parameter_schema(harness, package)[1]:
        return ["harness.kwargs unknown-key checking unavailable: Harness has no parameter schema"]
    return []


def render_parameters(schema):
    """Render documentation directly from a package's executable declarations."""
    lines = ["| Parameter | Type | Default | Meaning |", "|---|---|---|---|"]
    for name, declaration in schema.items():
        default = declaration.get("default", "unset")
        if isinstance(default, bool):
            default = str(default).lower()
        types = declaration["type"]
        kind = " / ".join(types) if isinstance(types, list) else types
        kind += " / unset" if declaration.get("nullable") else ""
        lines.append(f"| `{name}` | {kind} | `{default}` | {declaration['description']} |")
    return "\n".join(lines)


def refresh_parameter_warnings(warnings, harness, *, package=None, require_model_limits=False):
    """Replace stale parameter advisories after a package becomes available."""
    retained = [
        warning
        for warning in warnings
        if not warning.startswith(
            ("unknown harness.kwargs.", "harness.kwargs.", "set harness.kwargs.")
        )
    ]
    return list(
        dict.fromkeys(
            [
                *retained,
                *parameter_warnings(
                    harness, package=package, require_model_limits=require_model_limits
                ),
            ]
        )
    )
