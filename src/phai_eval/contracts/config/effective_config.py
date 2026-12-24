"""Shared, secret-safe effective configuration receipts and merge provenance."""

import inspect
from copy import deepcopy

from phai_eval.contracts.base.benchmark_types import benchmark_type
from phai_eval.contracts.config.config_redaction import _known_secrets
from phai_eval.contracts.config.config_redaction import redact as redact
from phai_eval.contracts.models.model_capabilities import (
    capabilities_resolved,
    capability_warnings,
    resolve_capabilities,
)
from phai_eval.contracts.models.model_configs import models_from
from phai_eval.contracts.packages.evaluation_parameters import resolve_harness_parameters
from phai_eval.contracts.packages.harness_manifest import package_success_default
from phai_eval.contracts.scoring.benchmark_metrics import resolve_success
from phai_eval.contracts.scoring.headline import record_headline
from phai_eval.sdk.constants import HARBOR_VERSION

_COMPONENTS = ("agent", "verifier", "trial", "environment")


def _flatten(value, prefix=""):
    result = {}
    for key, item in (value or {}).items():
        path = f"{prefix}.{key}".strip(".")
        if isinstance(item, dict) and item:
            result.update(_flatten(item, path))
        else:
            result[path] = item
    return result


def _overrides(config):
    harness = config.get("harness") or {}
    harbor = harness.get("harbor") or {}
    components = {name: deepcopy(harbor.get(name) or {}) for name in _COMPONENTS}
    if "environment" in harbor:
        components["environment"] = deepcopy(harbor["environment"])
    result = {
        "benchmark": deepcopy(
            config.get("benchmark_args", (config.get("benchmark") or {}).get("overrides", {}))
        ),
        "harness": {"kwargs": deepcopy(harness.get("kwargs") or {}), "harbor": components},
    }
    execution = config.get("execution") or {}
    success = ((config.get("benchmark") or {}).get("metrics") or {}).get("success")
    if success is not None:
        result["metrics"] = {"success": deepcopy(success)}
    if "samples_per_task" in execution:
        result["execution"] = {"samples_per_task": execution["samples_per_task"]}
    return result


def _entries(overrides):
    result = {
        "benchmark": _flatten(overrides["benchmark"]),
        "harness": overrides["harness"]["kwargs"],
    }
    result["execution"] = overrides.get("execution", {})
    result["metrics"] = overrides.get("metrics", {})
    result["_sources"] = overrides.get("_sources", {})
    result["harbor"] = {
        name: _flatten(values) for name, values in overrides["harness"]["harbor"].items()
    }
    return result


def _iter_entries(resolved):
    for section in ("benchmark", "harness"):
        for key, entry in resolved[section].items():
            path = f"{'harness.kwargs' if section == 'harness' else 'benchmark.overrides'}.{key}"
            yield path, resolved[section], key, entry
    for key, entry in resolved.get("execution", {}).items():
        yield f"execution.{key}", resolved["execution"], key, entry
    for key, entry in resolved.get("metrics", {}).items():
        yield f"benchmark.metrics.{key}", resolved["metrics"], key, entry
    for component, values in resolved["harbor"].items():
        for key, entry in values.items():
            yield f"harness.harbor.{component}.{key}", values, key, entry


def capture_context(config, user, recipe=None, dropped=()):
    """Capture explicit user and recipe layers before package defaults are filled."""
    clean = deepcopy(config)
    clean.pop("effective_config", None)
    clean.get("metadata", {}).pop("effective_config", None)
    # Capturing a new Harbor Run establishes the platform default. Historical
    # reconstruction through make_effective alone must leave missing evidence absent.
    if not benchmark_type(clean.get("harness") or {}).package:
        clean.setdefault("execution", {}).setdefault("samples_per_task", 1)
    record = make_effective(clean)
    record["user_overrides"] = redact(_overrides(user))
    user_values = _entries(_overrides(user))
    recipe_values = _entries(_overrides(recipe or {}))
    user_paths = {path for path, _, _, _ in _iter_entries(user_values)}
    recipe_paths = {path for path, _, _, _ in _iter_entries(recipe_values)}
    for path, parent, key, entry in _iter_entries(record["resolved"]):
        parent[key] = {
            **entry,
            "source": "user"
            if path in user_paths
            else "recipe"
            if path in recipe_paths
            else "platform"
            if path.startswith("execution.")
            else "package",
        }
    record["dropped_recipe_keys"] = list(dropped)
    record["_recipe"] = redact(_overrides(recipe or {}))
    _diff(record, recipe_values)
    secrets = _known_secrets(config) + _known_secrets(user) + _known_secrets(recipe or {})
    return redact(record, secrets)


def recipe_effective_values(recipe, harness, *, package=None):
    """Fill inherited defaults while retaining explicit recipe values and sources."""
    result = deepcopy(recipe)
    explicit = result["harness"]["kwargs"]
    defaults = resolve_harness_parameters({**harness, "kwargs": {}}, package=package)
    sources = dict(result.get("_sources", {}))
    for key in defaults:
        path = f"harness.kwargs.{key}"
        sources.setdefault(path, "recipe" if key in explicit else "package")
    if benchmark_type(harness).package:
        success = package_success_default(package)
        if harness.get("headline") is not None:
            result.setdefault("metrics", {})["headline"] = deepcopy(harness["headline"])
            sources["benchmark.metrics.headline"] = "package"
        metrics = result.setdefault("metrics", {})
        if success is not None:
            sources.setdefault(
                "benchmark.metrics.success", "recipe" if "success" in metrics else "package"
            )
            metrics["success"] = resolve_success(
                {"success": metrics["success"]} if "success" in metrics else None, success
            )
    if not benchmark_type(harness).package:
        execution = result.setdefault("execution", {})
        path = "execution.samples_per_task"
        sources.setdefault(path, "recipe" if "samples_per_task" in execution else "platform")
        execution.setdefault("samples_per_task", 1)
    result["harness"]["kwargs"] = {**defaults, **explicit}
    result["_sources"] = sources
    return result


def _diff(record, recipe_values):
    baseline = {path: value for path, _, _, value in _iter_entries(recipe_values)}
    record["diff_from_recipe"] = [
        {
            "path": path,
            "recipe": baseline[path],
            "effective": entry["value"],
            "recipe_source": recipe_values.get("_sources", {}).get(path, "recipe"),
        }
        for path, _, _, entry in _iter_entries(record["resolved"])
        if path in baseline and baseline[path] != entry["value"]
    ]


def add_warnings(record, warnings):
    """Append advisories to an effective-config record once, keeping their order."""
    record["warnings"] = list(dict.fromkeys([*record["warnings"], *warnings]))


def make_effective(
    config=None,
    *,
    context=None,
    benchmark=None,
    kwargs=None,
    harbor=None,
    secrets=(),
    recipe_values=None,
):
    """Build a public receipt; reuse captured sources when applying resolved values."""
    config = config or {}
    secrets = tuple(secrets) + tuple(_known_secrets(config))
    context = (
        context
        or config.get("effective_config")
        or (config.get("metadata") or {}).get("effective_config")
    )
    if recipe_values is None:
        recipe_values = config.get("effective_recipe_values") or (config.get("metadata") or {}).get(
            "effective_recipe_values"
        )
    values = _overrides(config)
    if benchmark is not None:
        values["benchmark"] = deepcopy(benchmark)
    if kwargs is not None:
        values["harness"]["kwargs"] = deepcopy(kwargs)
    mapped, origins, _ = resolve_capabilities(
        config.get("harness", {}),
        models_from(config) if capabilities_resolved(config) else {},
        kwargs=values["harness"]["kwargs"],
        model_prefix="model" if config.get("model") is not None else "models",
    )
    values["harness"]["kwargs"] = mapped
    if harbor is not None:
        values["harness"]["harbor"] = {**values["harness"]["harbor"], **deepcopy(harbor)}
    record = (
        deepcopy(context)
        if context
        else {
            "schema": "phai.effective_config/v1",
            "user_overrides": values,
            "resolved": {
                "benchmark": {},
                "harness": {},
                "harbor": {name: {} for name in _COMPONENTS},
            },
            "diff_from_recipe": [],
            "platform_overrides": [],
            "dropped_recipe_keys": [],
            "not_applied": [],
            "unconsumed_keys": [],
            "unconsumed_check": "unavailable",
            "warnings": [],
            "harbor_version": HARBOR_VERSION,
        }
    )
    incoming = _entries(values)
    old = {path: entry for path, _, _, entry in _iter_entries(record["resolved"])}
    for component in incoming["harbor"]:
        record["resolved"]["harbor"].setdefault(component, {})
    for path, _, key, value in _iter_entries(incoming):
        supplied = (
            kwargs
            if path.startswith("harness.kwargs.")
            else harbor
            if path.startswith("harness.harbor.")
            else benchmark
        )
        if old.get(path, {}).get("source") == "platform" and supplied is None:
            continue
        if path.startswith("execution."):
            parent = record["resolved"].setdefault("execution", {})
        elif path.startswith("benchmark.metrics."):
            parent = record["resolved"].setdefault("metrics", {})
        elif path.startswith("harness.harbor."):
            parent = record["resolved"]["harbor"][path.split(".")[2]]
        else:
            parent = record["resolved"]["harness" if path.startswith("harness.") else "benchmark"]
        source = (
            old[path]["source"]
            if path in old
            else "user"
            if path.startswith("execution.")
            else "package"
            if context or kwargs is not None
            else "user"
        )
        parent[key] = {"value": deepcopy(value), "source": source}
    if origins:
        # Runtime kwargs may already contain mapped values. Captured origins
        # remain authoritative, including the submit-time model role spelling.
        rows = record.setdefault("model_capabilities", [])
        captured = {row["kwarg"] for row in rows}
        rows.extend(
            {"kwarg": path, "from": origin}
            for path, origin in origins.items()
            if path not in captured
        )
    add_warnings(record, capability_warnings(config))
    record["resolved"].get("metrics", {}).pop("headline", None)
    record_headline(record, (config.get("harness") or {}).get("headline"))
    recipe = record.pop("_recipe", None)
    if recipe_values is not None or recipe is not None:
        _diff(record, _entries(recipe_values if recipe_values is not None else recipe))
    return redact(record, secrets)


def record_platform(record, path, requested, applied, reason, *, recipe_values=None):
    """Record a forced value, including the replaced request, without secrets."""
    row = redact({"path": path, "requested": requested, "applied": applied, "reason": reason})
    record["platform_overrides"].append(row)
    if path.startswith("harness.kwargs."):
        parent, key = record["resolved"]["harness"], path.removeprefix("harness.kwargs.")
    elif path.startswith("benchmark.overrides."):
        parent, key = record["resolved"]["benchmark"], path.removeprefix("benchmark.overrides.")
    elif path.startswith("execution."):
        parent, key = (
            record["resolved"].setdefault("execution", {}),
            path.removeprefix("execution."),
        )
    elif path.startswith("harness.harbor."):
        _, _, component, key = path.split(".", 3)
        parent = record["resolved"]["harbor"].setdefault(component, {})
    else:
        return record
    previous = parent.get(key, {})
    parent[key] = {"value": row["applied"], "source": "platform"}
    if recipe_values is not None:
        _diff(record, _entries(recipe_values))
        record["diff_from_recipe"] = redact(record["diff_from_recipe"])
    else:
        existing = next((diff for diff in record["diff_from_recipe"] if diff["path"] == path), None)
        if existing is not None:
            existing["effective"] = row["applied"]
        elif previous.get("source") == "recipe" and previous["value"] != row["applied"]:
            record["diff_from_recipe"].append(
                {
                    "path": path,
                    "recipe": previous["value"],
                    "effective": row["applied"],
                    "recipe_source": "recipe",
                }
            )
    return record


def check_consumed(record, kwargs, constructor=None, consumed=None):
    """A missing signature or **kwargs cannot prove that keys were consumed."""
    record["unconsumed_check"] = "unavailable"
    record["unconsumed_keys"] = []
    if consumed is None and constructor is not None:
        try:
            parameters = inspect.signature(constructor).parameters
        except (TypeError, ValueError):
            return record
        if any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        ):
            return record
        consumed = parameters
    if consumed is None:
        return record
    record["unconsumed_check"] = "complete"
    record["unconsumed_keys"] = sorted(set(kwargs) - set(consumed))
    if record["unconsumed_keys"]:
        warning = "Unconsumed harness kwargs: " + ", ".join(record["unconsumed_keys"])
        if warning not in record["warnings"]:
            record["warnings"].append(warning)
    return record


def _same_json_value(left, right):
    """Keep JSON booleans distinct from numbers, including nested values."""
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _same_json_value(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _same_json_value(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right and isinstance(left, bool) == isinstance(right, bool)


def check_applied(record, reported, *, legacy_benchmark=(), merged=False):
    """Compare explicit requests with package readback, after namespace migration.

    A benchmark override supersedes the deprecated kwargs spelling, and every
    same-named kwargs key for merged legacy delivery. Missing
    readback keys are explicit failures to confirm application, not successes.
    """
    if not isinstance(reported, dict):
        return record
    reported = redact(reported)
    user = record["user_overrides"]
    benchmark = user.get("benchmark", {})
    requests = {
        f"harness.kwargs.{key}": (key, value)
        for key, value in user.get("harness", {}).get("kwargs", {}).items()
        if key not in benchmark or (not merged and key not in legacy_benchmark)
    }
    requests.update(
        {f"benchmark.overrides.{key}": (key, value) for key, value in benchmark.items()}
    )
    record["not_applied"] = []
    record["unconsumed_check"] = "complete"
    for path, (key, requested) in requests.items():
        actual = reported.get(key)
        if key in reported and _same_json_value(actual, requested):
            continue
        row = {"path": path, "requested": requested, "reported": actual}
        if key not in reported:
            row["reported_missing"] = True
        record["not_applied"].append(row)
        value = repr(actual) if key in reported else "no value"
        warning = f"override {path}={requested!r} not applied: package reported {value}"
        if warning not in record["warnings"]:
            record["warnings"].append(warning)
    return record


def _task_path(path):
    key = path.rsplit(".", 1)[-1]
    return key in {
        "cpus",
        "memory_mb",
        "storage_mb",
        "gpus",
        "trial_name",
        "trial_dir",
        "trials_dir",
        "task_path",
        "task_resources",
        "deadline",
    } or (key.startswith("resolved_") and "timeout" in key)


def run_effective(records):
    """Keep only identical Run-level values, never an arbitrary task's values."""
    records = [record for record in records if record]
    if not records:
        return make_effective()
    result = deepcopy(records[0])
    result.pop("_recipe", None)
    maps = [
        {path: entry for path, _, _, entry in _iter_entries(record["resolved"])}
        for record in records
    ]
    paths = set().union(*(mapping.keys() for mapping in maps))
    scoped = {
        path
        for path in paths
        if _task_path(path) or any(mapping.get(path) != maps[0].get(path) for mapping in maps)
    }
    for record in records:
        for row in record["platform_overrides"]:
            if _task_path(row["path"]) or any(
                row not in other["platform_overrides"] for other in records
            ):
                scoped.add(row["path"])
    for path, parent, key, _ in list(_iter_entries(result["resolved"])):
        if path in scoped:
            del parent[key]
    result["task_scoped"] = sorted(scoped)
    result["platform_overrides"] = [
        row
        for row in result["platform_overrides"]
        if row["path"] not in scoped
        and not _task_path(row["path"])
        and all(row in record["platform_overrides"] for record in records)
    ]
    result["diff_from_recipe"] = [
        row
        for row in result["diff_from_recipe"]
        if row["path"] not in scoped
        and all(row in record["diff_from_recipe"] for record in records)
    ]
    result["warnings"] = list(
        dict.fromkeys(warning for record in records for warning in record["warnings"])
    )
    result["not_applied"] = []
    for record in records:
        for row in record.get("not_applied", []):
            if row not in result["not_applied"]:
                result["not_applied"].append(deepcopy(row))
    result["unconsumed_keys"] = sorted(
        {key for record in records for key in record["unconsumed_keys"]}
    )
    result["unconsumed_check"] = (
        "complete"
        if all(record["unconsumed_check"] == "complete" for record in records)
        else "unavailable"
    )
    return redact(result)
