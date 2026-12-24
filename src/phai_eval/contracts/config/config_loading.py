"""Load .phai files, merge package defaults, and resolve local paths."""

import copy
import tomllib
from pathlib import Path

from pydantic import ValidationError

from phai_eval.contracts.base.benchmark_types import benchmark_type
from phai_eval.contracts.config.config_overrides import apply_sets, sanitize_config
from phai_eval.contracts.config.config_schema import (
    Config,
    LocalConfig,
    reject_removed_kind,
    summarize_validation_error,
)
from phai_eval.contracts.config.effective_config import capture_context
from phai_eval.contracts.config.notify import apply_notify_default
from phai_eval.contracts.models.model_configs import models_from
from phai_eval.contracts.packages.harness_manifest import read_harness_manifest
from phai_eval.contracts.scoring.benchmark_metrics import resolve_success
from phai_eval.contracts.scoring.headline import bind_headline
from phai_eval.contracts.scoring.metric_contract import is_v1, metric_hash


def local_harness_defaults(config: dict, base: Path = Path(".")) -> dict:
    """Read package defaults without importing package code or contacting a service."""
    result = copy.deepcopy(config)
    harness = result.get("harness", {})
    reject_removed_kind(harness.get("kind"))
    if not harness.get("path"):
        return result
    root = (base / harness["path"]).resolve()
    declaration_path = root / "phai-harness.toml"
    if not declaration_path.is_file():
        harness["path"] = str(root)
        return result
    declaration = read_harness_manifest(declaration_path)
    bind_headline(harness, declaration)
    declaration.pop("schema_version")
    metrics = declaration.pop("metrics", {})
    if benchmark_type(declaration).package:
        benchmark = result.setdefault("benchmark", {})
        if is_v1(metrics):
            if "metrics" in benchmark and metric_hash(benchmark["metrics"]) != metric_hash(metrics):
                raise ValueError("recipe metrics differ from immutable package declaration")
            benchmark["metrics"] = copy.deepcopy(metrics)
        else:
            success = resolve_success(benchmark.get("metrics"), metrics.get("success"))
            if success is not None:
                benchmark.setdefault("metrics", {})["success"] = success
    for key, value in harness.items():
        if isinstance(value, dict) and isinstance(declaration.get(key), dict):
            declaration[key] = {**declaration[key], **value}
        else:
            declaration[key] = value
    declaration["path"] = str(root)
    result["harness"] = declaration
    return result


def read_toml(path: Path) -> dict:
    """Parse a TOML file, naming the file in syntax errors."""
    try:
        return tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"{path}: invalid TOML: {error}") from error


def _resolve_local_paths(config: dict, path: Path) -> None:
    for section in ("benchmark", "harness"):
        if config[section].get("path"):
            local = (path.parent / config[section]["path"]).resolve()
            if not local.is_dir():
                raise ValueError(f"{section} directory does not exist: {local}")
            config[section]["path"] = str(local)


def _check_local_inputs(requested):
    for name in ("recipe", "benchmark", "harness"):
        section = requested.get(name)
        if not isinstance(section, dict):
            continue
        if (
            section.get("address")
            or section.get("digest")
            or str(section.get("path", "")).startswith("phai://")
        ):
            raise ValueError(
                f"Local validation cannot resolve {name} references. "
                "Download phai:// inputs first and specify local paths."
            )


def load_config(
    path: str | Path,
    *,
    require_identity: bool = True,
    require_local_inputs: bool = False,
    require_model=False,
    sets=(),
    credentials=None,
    default_notify=None,
) -> dict:
    """Read and validate a `.phai`, resolving local paths relative to the file."""
    path = Path(path).resolve()
    if not path.is_file():
        raise ValueError(f".phai file does not exist: {path}")
    authored = read_toml(path)
    defaulted = apply_notify_default(authored, default_notify)
    requested = apply_sets(defaulted, sets)
    if require_local_inputs:
        _check_local_inputs(requested)
    raw = local_harness_defaults(requested, path.parent)
    try:
        validated = (Config if require_identity else LocalConfig).model_validate(raw)
        config = validated.model_dump(exclude_none=True)
    except ValidationError as error:
        raise ValueError(f"{path}: {summarize_validation_error(error)}") from error
    if require_model and not models_from(config):
        raise ValueError(
            "run requires an already running OpenAI-compatible model service in [model]"
        )
    if not raw.get("recipe") and not any(
        config["benchmark"].get(k) for k in ("path", "address", "digest")
    ):
        raise ValueError("benchmark requires a local path or known release address")
    _resolve_local_paths(config, path)
    # Preserve explicit values until recipe/component/declaration defaults resolve.
    explicit = validated.model_dump(exclude_unset=True, exclude_none=True)
    for section in ("benchmark", "harness"):
        if "path" in explicit.get(section, {}):
            explicit[section]["path"] = config[section]["path"]
    if "harness" in explicit:
        if "kwargs" in requested.get("harness", {}):
            explicit["harness"]["kwargs"] = requested["harness"]["kwargs"]
        else:
            explicit["harness"].pop("kwargs", None)
    if "success" not in (requested.get("benchmark", {}).get("metrics") or {}):
        if "metrics" in explicit.get("benchmark", {}):
            explicit["benchmark"]["metrics"].pop("success", None)
            if not explicit["benchmark"]["metrics"]:
                explicit["benchmark"].pop("metrics")
    context = capture_context(raw, requested)
    context.pop("_recipe", None)
    if requested.get("notify") is not None:
        context["notify_source"] = (
            "client_settings"
            if authored.get("notify") is None and defaulted.get("notify") is not None
            else "phai"
        )
    explicit.setdefault("metadata", {})["effective_config"] = context
    return sanitize_config(explicit, credentials=credentials)
