"""Route open Harbor options while preserving scheduler and relay ownership."""

from copy import deepcopy

from phai_eval.contracts.base.merge import merge
from phai_eval.contracts.config.effective_config import check_consumed as check_consumed
from phai_eval.contracts.config.effective_config import make_effective, record_platform, redact
from phai_eval.contracts.config.harbor_override_paths import drop, get, leaves, put, safe_paths
from phai_eval.contracts.models.model_configs import judge_required
from phai_eval.contracts.models.model_routing import model_url_key, routing_env_key
from phai_eval.contracts.packages.evaluation_parameters import harness_package, parameter_warnings
from phai_eval.sdk.redaction import output_secrets

RESOURCE_FIELDS = {
    "cpus",
    "memory_mb",
    "storage_mb",
    "gpus",
    "gpu_types",
    "tpu",
    "docker_image",
}
NETWORK_FIELDS = {"network_mode", "allowed_hosts", "extra_allowed_hosts", "allow_internet"}


def connection_key(path):
    parts = path.split(".")
    key = parts[-1]
    upper = key.upper()
    return (
        upper.startswith(("OPENAI_", "ANTHROPIC_", "PHAI_JUDGE_"))
        or ("env" in parts and routing_env_key(key))
        or key in {"api_base", "api_key", "base_url", "auth_env", "relay_url", "upstream_provider"}
        or ("env" in parts and (upper.endswith("_KEY") or "TOKEN" in upper or "SECRET" in upper))
    )


def record(spec, **kwargs):
    previous = spec.get("effective_config") or {}
    result = make_effective(
        spec, **{**kwargs, "secrets": (*kwargs.get("secrets", ()), *output_secrets())}
    )
    for key, entry in previous.get("resolved", {}).get("benchmark", {}).items():
        if entry.get("source") == "platform":
            result["resolved"]["benchmark"][key] = deepcopy(entry)
    environment = previous.get("resolved", {}).get("harbor", {}).get("environment", {})
    if "destination_references" in environment:
        result["resolved"]["harbor"]["environment"]["destination_references"] = deepcopy(
            environment["destination_references"]
        )
    for warning in parameter_warnings(
        spec.get("harness", {}),
        package=harness_package(spec.get("harness", {}), root=spec.get("root")),
    ):
        if warning not in result["warnings"]:
            result["warnings"].append(warning)
    spec["effective_config"] = result
    return result


def task_overrides(spec, task):
    """Apply task options against the original resource and network allocation."""
    from harbor.models.task.config import TaskConfig

    original = task.config.model_dump(mode="json")
    requested = spec.get("benchmark", {}).get("overrides", {})
    values = merge(original, requested)
    # New verifier environments inherit allocation/network values instead of
    # Harbor's public/unbounded defaults when the original had no such table.
    for path, _ in leaves(requested):
        parts = path.split(".")
        if "environment" not in parts:
            continue
        parent = ".".join(parts[: parts.index("environment") + 1])
        if get(original, parent) is not None:
            continue
        baseline = get(original, "verifier.environment") or original["environment"]
        for field in RESOURCE_FIELDS | {"network_mode", "allowed_hosts"}:
            put(values, parent + "." + field, baseline.get(field))
    effective = record(spec)
    for path, value in leaves(requested):
        parts = path.split(".")
        key = parts[-1]
        protected = key in NETWORK_FIELDS or connection_key(path)
        protected |= path in {"metadata", "metadata.phai"} or path.startswith("metadata.phai.allow")
        protected |= path.endswith("verifier.environment_mode") and judge_required(spec)
        protected |= "environment" in parts and key in RESOURCE_FIELDS
        if protected:
            applied = get(original, path)
            if "environment" in parts and get(original, ".".join(parts[:-1])) is None:
                baseline = get(original, "verifier.environment") or original["environment"]
                applied = baseline.get(key)
            # Task-owned bindings are never evidence of a platform relay.
            # prepare_task runs before the relay exists; drop requested routes
            # and credentials instead of restoring untrusted benchmark values.
            if connection_key(path):
                applied = None
            put(values, path, applied)
            if applied is None:
                drop(values, path)
            # Restore canonical policy before Harbor interprets its legacy alias.
            if key == "allow_internet":
                parent = ".".join(parts[:-1])
                for field in ("network_mode", "allowed_hosts"):
                    canonical = parent + "." + field
                    baseline = get(original, canonical)
                    if baseline is not None:
                        put(values, canonical, baseline)
            record_platform(
                effective,
                "benchmark.overrides." + path,
                value,
                applied,
                "platform resource/network/model policy",
                recipe_values=spec.get("effective_recipe_values"),
            )
    task.config = TaskConfig.model_validate(values)
    effective["resolved"]["benchmark"] = {
        path: {
            "value": get(task.config.model_dump(mode="json"), path),
            "source": "platform"
            if any(
                row["path"] == "benchmark.overrides." + path
                for row in effective["platform_overrides"]
            )
            else effective["resolved"]["benchmark"].get(path, {}).get("source", "user"),
        }
        for path, _ in leaves(requested)
    }
    effective["resolved"]["harbor"].setdefault("environment", {})["task_resources"] = {
        "value": {"agent": {key: original["environment"].get(key) for key in RESOURCE_FIELDS}},
        "source": "platform",
    }
    spec["effective_config"] = redact(effective, secrets=output_secrets())


def task_pins(spec, task, roles):
    effective = spec["effective_config"]
    dumped = task.config.model_dump(mode="json")
    for row in effective["platform_overrides"]:
        prefix = "benchmark.overrides."
        if row["path"].startswith(prefix):
            path = row["path"][len(prefix) :]
            row["applied"] = get(dumped, path)
            effective["resolved"]["benchmark"][path] = {
                "value": row["applied"],
                "source": "platform",
            }
    effective["resolved"]["harbor"]["environment"]["task_resources"] = {
        "value": roles,
        "source": "platform",
    }
    spec["effective_config"] = redact(effective, secrets=output_secrets())


def _component_options(harness):
    """Normalize Harbor's legacy env list before checking routing keys."""
    options = deepcopy(harness.get("harbor", {}))
    for section in ("agent", "verifier", "environment"):
        env = options.get(section, {}).get("env")
        if isinstance(env, list):
            from harbor.models.trial.config import EnvironmentConfig

            options[section]["env"] = EnvironmentConfig._env_list_to_dict(env)
    return options


def _platform_component_value(defaults, section, path):
    default_section = defaults if section == "trial" else defaults.get(section, {})
    applied = get(default_section, path)
    if section == "environment":
        from harbor.models.trial.config import EnvironmentConfig

        environment_defaults = EnvironmentConfig().model_dump(mode="json")
        key = "mounts" if path == "mounts_json" else path
        if key in environment_defaults:
            applied = default_section.get(key, environment_defaults[key])
    if applied is None and "env" in path.split(".") and model_url_key(path.split(".")[-1]):
        applied = (
            get(defaults, "agent.env.OPENAI_BASE_URL")
            or get(defaults, "agent.env.ANTHROPIC_BASE_URL")
            or get(defaults, "agent.kwargs.api_base")
        )
    return applied


def trial_options(spec, defaults, *, secrets=()):
    """Merge upstream component options, restoring platform-owned fields."""
    harness = spec.get("harness", {})
    options = _component_options(harness)
    values = merge(defaults, options.get("trial", {}))
    for section in ("agent", "verifier", "environment"):
        values[section] = merge(values.get(section, {}), options.get(section, {}))
    effective = record(spec, secrets=secrets)
    fixed = {
        "trial": {
            "task",
            "trial_name",
            "trials_dir",
            "job_id",
            "source_trial",
            "agent",
            "verifier",
            "environment",
            "user_agent",
        },
        "agent": {
            "name",
            "import_path",
            "model_name",
            "n_concurrent",
            "concurrency_group",
            "extra_allowed_hosts",
        },
        "environment": {
            "type",
            "mounts",
            "mounts_json",
            "extra_docker_compose",
            # Constructor kwargs reach PreparedDockerEnvironment. No documented
            # user-level subset is safe from infrastructure effects.
            "kwargs",
            "import_path",
            "delete",
            "cpu_enforcement_policy",
            "memory_enforcement_policy",
            "override_cpus",
            "override_memory_mb",
            "override_storage_mb",
            "override_gpus",
            "override_tpu",
            "extra_allowed_hosts",
        },
        "verifier": set(),
    }
    for section, overrides in options.items():
        # Replace whole owned tables, including keys absent from platform defaults.
        whole = {key: value for key, value in overrides.items() if key in fixed.get(section, set())}
        open_values = {key: value for key, value in overrides.items() if key not in whole}
        for path, requested in [*whole.items(), *leaves(open_values)]:
            key = path.split(".")[-1]
            protected = path.split(".")[0] in fixed.get(section, set())
            protected |= key in NETWORK_FIELDS or connection_key(path)
            if not protected:
                continue
            applied = _platform_component_value(defaults, section, path)
            target = values if section == "trial" else values[section]
            put(target, path, applied)
            if applied is None and connection_key(path):
                drop(target, path)
            record_platform(
                effective,
                f"harness.harbor.{section}.{path}",
                requested,
                applied,
                "platform identity/resource/network/model policy",
                recipe_values=spec.get("effective_recipe_values"),
            )
    for field in ("extra_instruction_paths", "artifacts"):
        if field in options.get("trial", {}):
            requested = options["trial"][field]
            root = get(defaults, "task.path") if field == "extra_instruction_paths" else None
            applied = safe_paths(requested, root)
            values[field] = applied
            if applied != requested:
                record_platform(
                    effective,
                    "harness.harbor.trial." + field,
                    requested,
                    applied,
                    "platform task/trial path containment",
                    recipe_values=spec.get("effective_recipe_values"),
                )
    if "import_path" in options.get("verifier", {}):
        effective["warnings"].append(
            "harness.harbor.verifier.import_path was overridden by the user"
        )
    # Legacy kwargs remain open except connection credentials and model routing.
    kwargs = values["agent"].get("kwargs", {})
    for path, requested in leaves(harness.get("kwargs", {})):
        if connection_key(path):
            applied = get(defaults.get("agent", {}).get("kwargs", {}), path)
            # Default agent kwargs may still contain the user's credential; remove it.
            terminus_route = (
                path == "api_base" and harness.get("agent", "terminus-2") == "terminus-2"
            )
            if applied == requested and not terminus_route and path != "upstream_provider":
                applied = None
            put(kwargs, path, applied)
            if applied is None:
                drop(kwargs, path)
            record_platform(
                effective,
                "harness.kwargs." + path,
                requested,
                applied,
                "platform model routing and secrets",
                recipe_values=spec.get("effective_recipe_values"),
            )
    spec["effective_config"] = redact(effective, secrets=(*secrets, *output_secrets()))
    return values


def record_trial(spec, config, trial=None, *, secrets=()):
    effective = record(spec, kwargs=config.agent.kwargs, secrets=secrets)
    dumped = config.model_dump(mode="json")
    options = spec.get("harness", {}).get("harbor", {})
    for section in ("agent", "verifier", "environment", "trial"):
        source = dumped if section == "trial" else dumped[section]
        keys = dict(leaves(options.get(section, {})))
        effective["resolved"]["harbor"].setdefault(section, {}).update(
            {
                key: {
                    "value": get(source, key),
                    "source": "platform"
                    if any(
                        row["path"].startswith(f"harness.harbor.{section}.{key}")
                        for row in effective["platform_overrides"]
                    )
                    else effective["resolved"]["harbor"][section]
                    .get(key, {})
                    .get("source", "user"),
                }
                for key in keys
            }
        )
    if trial is not None:
        phase = {
            f"resolved_{name}_timeout_sec": {
                "value": getattr(trial, f"_{name}_timeout_sec", None),
                "source": "upstream",
            }
            for name in ("agent", "verifier", "agent_setup", "environment_build")
        }
        effective["resolved"]["harbor"]["trial"].update(phase)
    cap = spec.get("allocation_timeout", {}).get("allocation_timeout_seconds")
    if cap is not None:
        requested = {
            "benchmark.overrides." + path: value
            for path, value in leaves(spec.get("benchmark", {}).get("overrides", {}))
        }
        requested.update({"harness.harbor." + path: value for path, value in leaves(options)})
        requested.update(
            {
                "harness.kwargs." + key: value
                for key, value in spec.get("harness", {}).get("kwargs", {}).items()
            }
        )
        for path, value in requested.items():
            if path.endswith("timeout_sec") and isinstance(value, (int, float)) and value > cap:
                record_platform(
                    effective,
                    path,
                    value,
                    value,
                    (
                        f"exceeds allocation deadline {cap}s; "
                        "the run is stopped at the deadline, value not clamped"
                    ),
                    recipe_values=spec.get("effective_recipe_values"),
                )
    spec["effective_config"] = redact(effective, secrets=(*secrets, *output_secrets()))
    return spec["effective_config"]
