"""Resolve local inputs before starting processes or allocating run directories."""

import json
from copy import deepcopy
from pathlib import Path

from phai_eval.contracts.base.benchmark_types import benchmark_type
from phai_eval.contracts.config.config_loading import load_config, local_harness_defaults, read_toml
from phai_eval.contracts.config.config_overrides import apply_sets, emit_parameter_warnings
from phai_eval.contracts.config.native_contract import describe_native
from phai_eval.contracts.models.model_configs import (
    models_from,
    required_model_roles,
    self_check_mode,
    validate_model_roles,
)
from phai_eval.contracts.packages.benchmark_manifest import benchmark_manifest
from phai_eval.contracts.packages.harbor_samples import samples_per_task, validate_selection
from phai_eval.contracts.packages.task_discovery import (
    discover_native_tasks,
    discover_tasks,
    safe_relative,
)


def _inline_keys(path, sets, source):
    # Keep literal keys out of the shared schema, effective config and subprocess argv.
    if not path.is_file():
        return {}, sets
    requested = apply_sets(read_toml(path), sets)
    keys = {}
    for section in ("model", "models"):
        if section not in requested or not isinstance(requested[section], dict):
            continue
        models = {"agent": requested[section]} if section == "model" else requested[section]
        for role, model in models.items():
            if isinstance(model, dict) and "api_key" in model:
                key = model.pop("api_key")
                if not isinstance(key, str) or not key or model.get("auth_env"):
                    raise ValueError("provide a nonempty api_key or auth_env, never both")
                source.register(key)
                keys[role] = key
        if keys:
            sets = [*sets, f"{section}={json.dumps(requested[section])}"]
    return keys, sets


def _selection(values, entries, count):
    available = [entry["id"] for entry in entries]
    if not values:
        return available
    if len(values) == 1 and values[0].startswith("@"):
        text = Path(values[0][1:]).read_text()
        values = json.loads(text) if text.lstrip().startswith("[") else text.splitlines()
    if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
        raise ValueError("--tasks requires a nonempty array of task IDs")
    if count is not None:
        validate_selection(values, entries, count)
    elif len(set(values)) != len(values) or not set(values) <= set(available):
        raise ValueError("duplicate or unknown task ID in selection")
    return values


def _configure_models(config, mode, native, keys, source):
    harness = config["harness"]
    if mode:
        checks = harness.get("self_check", {})
        if mode == "reference" and checks.get("no_reference"):
            raise ValueError(checks["no_reference"])
        if native and not checks.get(f"{mode}_agent"):
            raise ValueError(f"native package must declare self_check.{mode}_agent")
        harness["agent"] = checks.get(f"{mode}_agent", "oracle" if mode == "reference" else "nop")
        if not native:
            # Harbor runs the same verifier on an empty workspace.
            harness.setdefault("self_check", {}).setdefault(
                "empty_roles", sorted(required_model_roles(config) - {"agent"})
            )
    validate_model_roles(config, require_models=True)
    needed = required_model_roles(config, self_check_mode(config))
    models = {role: model for role, model in models_from(config).items() if role in needed}
    config.pop("model", None)
    config.pop("models", None)
    if models:
        config["models"] = models
    for role, model in models.items():
        if role in keys:
            model["api_key"] = keys[role]
        elif (name := model.get("auth_env")) and not source.get(name):
            raise ValueError(f"missing {role} credential {name}")


def load_local(path, assignments, source, *, self_check=False):
    keys, sets = _inline_keys(path, assignments, source)
    if self_check and path.is_file():
        requested = apply_sets(read_toml(path), sets)
        if requested.get("models") and "agent" not in requested["models"]:
            # Model validation needs the check agent to recognize judge-only recipes.
            harness = local_harness_defaults(requested, path.parent).get("harness", {})
            agent = harness.get("self_check", {}).get("empty_agent", "nop")
            sets = [*sets, f"harness.agent={json.dumps(agent)}"]
    config = load_config(
        path, sets=sets, credentials=source, require_identity=False, require_local_inputs=True
    )
    return config, keys


def _docker_input(mounted, path, keys, source):
    source.credentials.check_input(mounted)
    if keys and path.is_relative_to(mounted):
        raise ValueError("move the recipe with inline keys outside Docker inputs")


def prepare(args, source):
    path = Path(args.file if args.command == "run" else args.address).resolve()
    config, keys = load_local(path, args.set, source, self_check=args.command == "self-check")
    if config.get("mode"):
        raise ValueError("local execution requires evaluation mode")
    execution = config.setdefault("execution", {})
    if args.concurrency is not None:
        if args.concurrency < 1:
            raise ValueError("--concurrency must be positive")
        execution["parallel_trials"] = args.concurrency
    harness = config.setdefault("harness", {})
    benchmark = config.get("benchmark", {})
    if not benchmark.get("path"):
        raise ValueError("a local benchmark path is required")
    root = Path(benchmark["path"])
    native = benchmark_type(harness).package
    if native:
        describe_native(harness)
        if harness.get("evaluation", {}).get("container"):
            for mounted in (root, Path(harness["path"])):
                _docker_input(mounted, path, keys, source)
        entries = discover_native_tasks(root, benchmark.get("manifest"))
    else:
        manifest = benchmark_manifest(root)
        if "roles" in manifest:
            benchmark["roles"] = manifest["roles"]
        if "metrics" in manifest:
            benchmark.setdefault("metrics", manifest["metrics"])
        entries = discover_tasks(root, benchmark.get("manifest"))
        mounts = benchmark.get("overrides", {}).get("mounts", {})
        if not isinstance(mounts, dict) or not all(isinstance(v, str) for v in mounts.values()):
            raise ValueError("local mount overrides must map assets or targets to local paths")
        config["local_mounts"] = {}
        for name, value in mounts.items():
            mounted = (path.parent / value).resolve(strict=True)
            _docker_input(mounted, path, keys, source)
            config["local_mounts"][name] = str(mounted)
    selected = _selection(
        getattr(args, "tasks", None) or benchmark.get("tasks"),
        entries,
        None if native else samples_per_task(config),
    )
    benchmark["tasks"] = selected
    plans = _plans(config, getattr(args, "mode", None), entries, native, keys, source)
    if args.command == "run":
        emit_parameter_warnings(config)
    return plans


def _plans(config, mode, entries, native, keys, source):
    harness = config["harness"]
    root = Path(config["benchmark"]["path"])
    selected = config["benchmark"]["tasks"]
    modes = ("reference", "empty") if mode == "both" else (mode,)
    if mode == "both" and harness.get("self_check", {}).get("no_reference"):
        modes = ("empty",)
    plans = {}
    for check in modes:
        plan = deepcopy(config)
        if check == "reference" and not native:
            eligible = {
                entry["id"]
                for entry in entries
                if (safe_relative(root, entry["path"]) / "solution").is_dir()
            }
            reference = [key for key in selected if key.partition("#")[0] in eligible]
            if not reference:
                if mode == "reference":
                    raise ValueError("selected tasks have no reference answers")
                continue
            plan["benchmark"]["tasks"] = reference
        _configure_models(plan, check, native, keys, source)
        plans[check] = plan
    return plans
