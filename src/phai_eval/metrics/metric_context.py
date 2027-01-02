"""Resolve immutable metric declarations, sampling and selected input metadata."""

import json
import re
import threading
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
from stat import S_ISDIR

from phai_eval.contracts.base.benchmark_types import benchmark_type
from phai_eval.contracts.base.file_signature import cached_file, copy_declaration, declaration_path
from phai_eval.contracts.packages.benchmark_manifest import benchmark_manifest as _read_benchmark
from phai_eval.contracts.packages.evaluation_parameters import (
    parameter_schema,
    resolve_harness_parameters,
)
from phai_eval.contracts.packages.harbor_samples import samples
from phai_eval.contracts.packages.harness_manifest import read_harness_manifest
from phai_eval.contracts.packages.native_parameters import benchmark_parameters
from phai_eval.contracts.packages.task_discovery import (
    discover_native_tasks,
    discover_tasks,
    safe_relative,
)
from phai_eval.contracts.scoring.metric_contract import (
    captured_contract,
    is_v1,
    metric_hash,
    metric_scope,
    validate_contract,
)
from phai_eval.sdk.rewards import scalar


def _benchmark_path(root):
    return declaration_path(root, "phai-benchmark.toml")


@cached_file
def _benchmark(path):
    return _read_benchmark(path.parent)


def benchmark_manifest(root):
    return copy_declaration(_benchmark(_benchmark_path(root)))


@cached_file
def _benchmark_metrics(path):
    # Role and task metadata readers accept declarations without a valid metric
    # contract, so normalize only when a caller asks to resolve the metrics.
    metrics = _benchmark(path).get("metrics")
    return validate_contract(metrics) if is_v1(metrics) else metrics


def resolve_metric_contract(config, benchmark_root, package=None):
    native = benchmark_type(config.get("harness", {})).package
    if native:
        path = Path(package) / "phai-harness.toml" if package else None
        declaration = read_harness_manifest(path) if path and path.is_file() else {}
        owned = declaration.get("metrics")
        headline = declaration.get("headline")
    else:
        owned = _benchmark_metrics(_benchmark_path(benchmark_root))
        headline = None
    authored = config.get("benchmark", {}).get("metrics")
    if not is_v1(owned) and not is_v1(authored):
        return None, None
    if native and any(
        is_v1(value) and value.get("grader_error") is not None for value in (owned, authored)
    ):
        raise ValueError("grader_error applies only to Harbor verifier rewards")
    if native and not is_v1(owned):
        raise ValueError("native v1 metrics require the package declaration")
    if headline or config.get("harness", {}).get("headline"):
        raise ValueError("cannot mix v0 headline with v1 metrics")
    contract = copy_declaration(owned) if is_v1(owned) else validate_contract(authored)
    if owned is not None and not is_v1(owned):
        raise ValueError("cannot mix legacy metrics with v1")
    if authored is not None and metric_hash(authored) != metric_hash(contract):
        raise ValueError("recipe metrics differ from immutable metric declaration")
    return contract, "package" if native else "benchmark" if owned is not None else "recipe"


def resolve_sampling(contract, config, package=None):
    contract = validate_contract(contract)
    binding = contract["sampling"]
    native = benchmark_type(config.get("harness", {})).package
    if not native and binding != {"source": "execution", "key": "samples_per_task"}:
        raise ValueError("Harbor metrics sampling requires execution.samples_per_task")
    if "fixed" in binding:
        return binding["fixed"]
    source, key = binding["source"], binding["key"]
    if not native:
        count = config.get("execution", {}).get(key, 1)
    else:
        if source == "execution":
            raise ValueError("native sampling requires a published integer parameter")
        harness = config["harness"]
        schema, _ = parameter_schema(harness, package=package)
        spec = schema.get(key, {})
        if spec.get("type") != "integer":
            raise ValueError("sampling binding requires a declared integer parameter")
        # The executor routes by the package's entry module, which recipe harness tables lack.
        manifest = Path(package) / "phai-harness.toml" if package else None
        declaration = (
            read_harness_manifest(manifest) if manifest and manifest.is_file() else harness
        )
        canonical = (
            "benchmark.overrides" if key in benchmark_parameters(declaration) else "harness.kwargs"
        )
        if source != canonical:
            raise ValueError("sampling namespace does not match executor delivery")
        kwargs = resolve_harness_parameters(harness, package=package)
        overrides = config.get("benchmark", {}).get("overrides", {})
        if source == "harness.kwargs" and key in overrides:
            raise ValueError("sampling parameter in ambiguous namespace")
        count = (
            overrides.get(key, kwargs.get(key))
            if source == "benchmark.overrides"
            else kwargs.get(key)
        )
        if type(count) is not int or count <= 0:
            raise ValueError("sampling count must be a positive integer")
        for name, compare in (
            ("minimum", lambda a, b: a >= b),
            ("maximum", lambda a, b: a <= b),
            ("exclusive_minimum", lambda a, b: a > b),
        ):
            if name in spec and not compare(count, spec[name]):
                raise ValueError(f"sampling count violates {name}")
        if "enum" in spec and count not in spec["enum"]:
            raise ValueError("sampling count violates enum")
    if type(count) is not int or count <= 0 or (not native and count > 1024):
        raise ValueError("invalid sampling count")
    return count


def _metadata(value):
    if not isinstance(value, dict) or set(value) - {"subset", "groups", "counts"}:
        raise ValueError("invalid metric_context fields")
    subset, groups, counts = value.get("subset"), value.get("groups", {}), value.get("counts", {})
    if subset is not None and (not isinstance(subset, str) or not subset):
        raise ValueError("subset must be a nonempty string")
    if not isinstance(groups, dict) or any(
        not isinstance(k, str) or not k or not isinstance(v, str) or not v
        for k, v in groups.items()
    ):
        raise ValueError("groups require nonempty string keys and values")
    if not isinstance(counts, dict) or any(
        not isinstance(k, str) or not k or isinstance(v, bool) or scalar(v) < 0
        for k, v in counts.items()
    ):
        raise ValueError("counts require nonnegative finite numbers")
    return {"subset": subset, "groups": groups.copy(), "counts": counts.copy()}


_CONTENT_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_DISCOVER_CACHE_LOCK = threading.Lock()
_DISCOVER_CACHE: OrderedDict[tuple, tuple[dict, ...]] = OrderedDict()
_DISCOVER_CACHE_MAX = 256


def _discover_harbor_tasks(root: Path, manifest: str | None) -> list[dict]:
    """Discover Harbor tasks, caching immutable content-addressed ``inputs/<64-hex>`` trees."""
    if root.parent.name != "inputs" or not _CONTENT_DIGEST.fullmatch(root.name):
        return discover_tasks(root, manifest)
    try:
        info = root.stat()
    except (FileNotFoundError, NotADirectoryError):
        return discover_tasks(root, manifest)
    if not S_ISDIR(info.st_mode):
        return discover_tasks(root, manifest)
    key = (root, info.st_dev, info.st_ino, manifest, discover_tasks)
    with _DISCOVER_CACHE_LOCK:
        cached = _DISCOVER_CACHE.get(key)
        if cached is not None:
            _DISCOVER_CACHE.move_to_end(key)
    if cached is not None:
        return [copy_declaration(entry) for entry in cached]
    entries = discover_tasks(root, manifest)
    snapshot = tuple(copy_declaration(entry) for entry in entries)
    with _DISCOVER_CACHE_LOCK:
        _DISCOVER_CACHE[key] = snapshot
        _DISCOVER_CACHE.move_to_end(key)
        while len(_DISCOVER_CACHE) > _DISCOVER_CACHE_MAX:
            _DISCOVER_CACHE.popitem(last=False)
    return entries


@cached_file
def _task_metadata(path):
    data = json.loads(path.read_text())
    if (
        set(data) != {"schema_version", "tasks"}
        or type(data["schema_version"]) is not int
        or data["schema_version"] != 1
        or not isinstance(data["tasks"], list)
    ):
        raise ValueError("invalid task metadata manifest")
    result = {}
    for task in data["tasks"]:
        if set(task) != {"id", "metric_context"} or task["id"] in result:
            raise ValueError("duplicate or unknown metadata task ID")
        result[task["id"]] = task["metric_context"]
    return result


def task_contexts(entries, root, *, native=False):
    metadata = {t["id"]: t.get("metric_context", {}) for t in entries}
    manifest = {} if native else _benchmark(_benchmark_path(root))
    if "task_metadata" in manifest:
        path = manifest["task_metadata"]
        if not isinstance(path, str) or not path:
            raise ValueError("task_metadata requires a relative path")
        # A plain filename stays in its parent unless it is a symlink. Resolve
        # nested paths and links on every call, even if their bytes are cached.
        candidate = declaration_path(root, path)
        if candidate.name != path or path == ".." or candidate.is_symlink():
            candidate = safe_relative(root, path)
        overrides = _task_metadata(candidate)
        if not overrides.keys() <= metadata.keys():
            raise ValueError("duplicate or unknown metadata task ID")
        metadata.update(overrides)
    return {key: _metadata(value) for key, value in metadata.items()}


def freeze_metric_context(contract, config, benchmark_root, package=None):
    native = benchmark_type(config.get("harness", {})).package
    root = benchmark_root if isinstance(benchmark_root, Path) else Path(benchmark_root)
    manifest_name = config["benchmark"].get("manifest")
    entries = (
        discover_native_tasks(root, manifest_name)
        if native
        else _discover_harbor_tasks(root, manifest_name)
    )
    count = resolve_sampling(contract, config, package)
    metadata = task_contexts(entries, root, native=native)
    selected = config["benchmark"].get("tasks") or list(metadata)
    if len(set(selected)) != len(selected):
        raise ValueError("duplicate selected task ID")
    result = {}
    for task_id in selected:
        original, index = task_id, None
        if not native and "#" in task_id:
            identity = samples(task_id, count)[0]
            original, index = identity["benchmark_task_id"], identity["sample_index"]
        if original not in metadata:
            raise ValueError("unknown selected task ID")
        context = metadata[original]
        scope = metric_scope(contract, context["subset"])
        if scope is None:
            raise ValueError(f"{original}: unmatched metric subset")
        # Both the overall default and the exact subset projection consume this task.
        heads = [
            head
            for applicable in contract["scopes"]
            if "subset" not in applicable or applicable["subset"] == context["subset"]
            for head in applicable["headline"]
        ]
        for head in heads:
            if head["kind"] == "group_mean" and head["group_by"] not in context["groups"]:
                raise ValueError(f"{original}: missing group {head['group_by']}")
            key = head.get("denominator_task_field")
            if key and context["counts"].get(key, 0) <= 0:
                raise ValueError(f"{original}: missing positive static count {key}")
        entry = result.setdefault(
            original, {"task_id": original, **context, "expected_samples": count}
        )
        if index is not None:
            entry.setdefault("selected_samples", []).append(index)
    return list(result.values())


def record_metric_contract(effective, contract, origin, tasks):
    effective.setdefault("resolved", {}).setdefault("metrics", {})["contract"] = {
        "value": deepcopy(contract),
        "source": origin,
        "hash": metric_hash(contract),
    }
    effective["metric_tasks"] = deepcopy(tasks)


def run_metric_capture(run):
    config = run.get("config", {})
    for effective in (
        run.get("detail", {}).get("effective_config"),
        config.get("metadata", {}).get("effective_config"),
    ):
        if effective and captured_contract(effective) is not None:
            return effective
    return None
