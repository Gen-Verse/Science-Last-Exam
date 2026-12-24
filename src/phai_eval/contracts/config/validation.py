"""Check benchmark inputs without importing package code."""

from pathlib import Path

from phai_eval.contracts.base.benchmark_types import benchmark_type
from phai_eval.contracts.config.native_contract import describe_native, discover_native_tasks
from phai_eval.contracts.models.model_configs import validate_model_roles
from phai_eval.contracts.packages.benchmark_manifest import benchmark_manifest
from phai_eval.contracts.packages.harbor_samples import samples_per_task, validate_selection
from phai_eval.contracts.packages.task_discovery import discover_tasks

DEFERRED_KIND = "benchmark format requires resolved Harness kind"


def check_local_benchmark(
    config: dict, *, inspect_tasks=None, discover_native=discover_native_tasks
) -> list[str]:
    """Validate local benchmark contents; returns checks deferred to the platform."""
    harness = config.get("harness", {})
    operation = benchmark_type(harness)
    if operation.package and not (harness.get("address") or harness.get("digest")):
        provenance = describe_native(harness)
        harness = {**harness, "roles": provenance.get("roles")}
        config = {**config, "harness": harness}
    # A released Harness or recipe decides the benchmark format (manifest vs task.toml);
    # its kind is only known after resolving the address on the platform.
    address = harness.get("address") or config.get("recipe", {}).get("address")
    if address and "kind" not in harness:
        return [DEFERRED_KIND]
    benchmark = config.get("benchmark", {})
    if benchmark.get("path") and not operation.package:
        roles = benchmark_manifest(Path(benchmark["path"])).get("roles")
        if roles is not None:
            config = {**config, "benchmark": {**benchmark, "roles": roles}}
    validate_model_roles(config)
    if benchmark.get("path"):
        if operation.package:
            discover_native(Path(benchmark["path"]), benchmark.get("manifest"))
        else:
            tasks = discover_tasks(Path(benchmark["path"]), benchmark.get("manifest"))
            selected = benchmark.get("tasks") or []
            validate_selection(selected, tasks, samples_per_task(config))
            if inspect_tasks is not None:
                inspect_tasks(benchmark["path"], tasks)
    return []
