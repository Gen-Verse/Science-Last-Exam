"""Describe package Harnesses and their task IDs without loading user code."""

import re
import tomllib
from pathlib import Path

from phai_eval.contracts.base.benchmark_types import benchmark_type
from phai_eval.contracts.config.config_schema import Harness
from phai_eval.contracts.packages.evaluation_parameters import (
    harness_package,
    resolve_harness_parameters,
)
from phai_eval.contracts.packages.harness_manifest import read_harness_manifest
from phai_eval.contracts.packages.input_manifest import manifest_digest, tree_manifest
from phai_eval.contracts.packages.task_discovery import (
    discover_native_tasks as discover_native_tasks,
)
from phai_eval.contracts.packages.task_discovery import safe_relative
from phai_eval.contracts.packages.uv_lock import validate_frozen_artifacts
from phai_eval.sdk.constants import ARTIFACT_REPLAY_CAPABILITY, EVALUATION_CONTAINER_CAPABILITY

NATIVE_FIELDS = {
    "model",
    "upstream",
    "roles",
    "entry",
    "capabilities",
    "evaluation",
    "runtime",
    "reasoning_evidence",
    "headline",
}
DECLARATION_FIELDS = NATIVE_FIELDS | {
    "schema_version",
    "kind",
    "version",
    "kwargs",
    "self_check",
    "metrics",
}


def parameter_delivery(root):
    """Read the immutable package's explicit split-channel opt-in."""
    path = root / "native-parameters.toml"
    if not path.is_file():
        return {}
    declaration = tomllib.loads(path.read_text())
    if set(declaration) != {"benchmark_args"} or type(declaration["benchmark_args"]) is not bool:
        raise ValueError("native-parameters.toml requires benchmark_args = true or false")
    return declaration


def describe_native(harness):
    """Attest immutable execution declarations and bytes, never import a package."""
    path = harness.get("path")
    if not path:
        raise ValueError("native Harness input must be resolved before execution")
    root = Path(path).resolve()
    declaration = read_harness_manifest(root / "phai-harness.toml")
    if declaration.get("schema_version") != 1 or set(declaration) - DECLARATION_FIELDS:
        raise ValueError("unsupported native Harness declaration")
    fields = {
        key: value
        for key, value in declaration.items()
        if key not in {"schema_version", "self_check", "metrics"}
    }
    declared = Harness.model_validate({**fields, "path": str(root)})
    if not benchmark_type(declared.kind).package:
        raise ValueError("native package requires kind=native")
    if not declared.entry or "version" not in declaration or not declared.version.strip():
        raise ValueError("native declaration requires version and entry.command")
    canonical = declared.model_dump(exclude_none=True)
    for field in NATIVE_FIELDS | {"version", "kind"}:
        if field in harness and harness[field] != canonical.get(field):
            raise ValueError(f"{field} differs from immutable package declaration")
    runtime = canonical["runtime"]
    if runtime["kind"] == "uv" and (
        runtime.get("lock", "uv.lock") != "uv.lock"
        or not (root / "uv.lock").is_file()
        or not (root / "pyproject.toml").is_file()
    ):
        raise ValueError("native uv runtime requires root pyproject.toml and uv.lock")
    if (root / "uv.lock").is_file():
        validate_frozen_artifacts(root)
    container = (canonical.get("evaluation") or {}).get("container")
    if container and "@sha256:" not in container:
        if not safe_relative(root, container).is_file():
            raise ValueError("evaluation.container requires a package Dockerfile or fixed digest")
    if (
        container
        and "@sha256:" in container
        and not re.fullmatch(r".+@sha256:[0-9a-f]{64}", container)
    ):
        raise ValueError("evaluation image digest must be SHA-256")
    payload = tree_manifest(root)
    digest = manifest_digest(payload)
    if harness.get("digest") and harness["digest"] != digest:
        raise ValueError("native Harness input digest does not match its contents")
    return {
        "schema_version": 1,
        "kind": declared.kind,
        "version": declared.version,
        "package_digest": digest,
        **({"parameter_delivery": delivery} if (delivery := parameter_delivery(root)) else {}),
        "files": payload["files"],
        **{key: canonical[key] for key in NATIVE_FIELDS if key in canonical},
        "kwargs": resolve_harness_parameters(
            {
                **harness,
                "kind": "native",
                "kwargs": {**declared.kwargs, **harness.get("kwargs", {})},
            },
            package=harness_package(harness, package=root),
        ),
    }


def needs_docker(harness, package):
    """Whether a Run of ``harness`` starts Docker on its runtime host.

    Every Harbor Run does; a native Run only for the evaluation container its package
    declares. ``package`` is the package root the control plane holds; when its declaration
    cannot be read, the Run counts as needing Docker, which every host that can run it has.
    """
    if not benchmark_type(harness).package:
        return True
    if (harness.get("evaluation") or {}).get("container"):
        return True
    if package is None:
        return True
    try:
        declaration = read_harness_manifest(Path(package) / "phai-harness.toml")
    except (OSError, ValueError):
        return True
    return bool((declaration.get("evaluation") or {}).get("container"))


def required_worker_capabilities(declaration):
    """Execution declarations select public capabilities, independent of benchmark names."""
    features = (
        ("replay", ARTIFACT_REPLAY_CAPABILITY),
        ("evaluation", EVALUATION_CONTAINER_CAPABILITY),
    )
    return [capability for field, capability in features if declaration.get(field)]
