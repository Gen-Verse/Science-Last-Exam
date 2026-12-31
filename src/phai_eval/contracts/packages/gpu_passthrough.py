"""Shared Harbor GPU passthrough contract: parsing, visibility validation, and pinning."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

_REJECTED_TOKENS = frozenset({"none", "all", "void", "nodevfiles"})


def _compose_gpu_count(compose_doc: Mapping[str, Any] | None) -> int:
    if compose_doc is None:
        return 0
    if not isinstance(compose_doc, Mapping):
        raise ValueError("Compose document must be a mapping")
    services = compose_doc.get("services")
    if not isinstance(services, Mapping):
        return 0
    count = 0
    for name, service in services.items():
        if not isinstance(service, Mapping) or "deploy" not in service or service["deploy"] is None:
            continue
        if name != "main":
            raise ValueError(
                f"Compose deploy/GPU declarations are only supported on 'main', not {name!r}"
            )
        deploy = service["deploy"]
        if not isinstance(deploy, Mapping) or set(deploy) != {"resources"}:
            raise ValueError("Compose main deploy supports only resources reservations devices")
        resources = deploy["resources"]
        if not isinstance(resources, Mapping) or set(resources) != {"reservations"}:
            raise ValueError("Compose main deploy resources supports only reservations devices")
        reservations = resources["reservations"]
        if not isinstance(reservations, Mapping) or set(reservations) != {"devices"}:
            raise ValueError("Compose main deploy reservations supports only devices")
        devices = reservations["devices"]
        if (
            isinstance(devices, (str, bytes))
            or not isinstance(devices, Sequence)
            or len(devices) != 1
        ):
            raise ValueError("Compose GPU reservation must declare exactly one NVIDIA device entry")
        entry = devices[0]
        if (
            not isinstance(entry, Mapping)
            or set(entry) != {"driver", "count", "capabilities"}
            or entry["driver"] != "nvidia"
            or list(entry["capabilities"]) != ["gpu"]
            if isinstance(entry, Mapping)
            and isinstance(entry.get("capabilities"), Sequence)
            and not isinstance(entry.get("capabilities"), (str, bytes))
            else True
        ):
            raise ValueError(
                "Compose GPU reservation supports only driver='nvidia', "
                "capabilities=['gpu'], and integer count"
            )
        declared = entry["count"]
        if type(declared) is not int or declared < 1:
            raise ValueError("Compose GPU reservation count must be a positive integer")
        count = declared
    return count


def task_gpu_count(toml_gpus: int | None, compose_doc: Mapping[str, Any] | None) -> int:
    """Resolve and validate Form A (task.toml gpus) and Form B (Compose deploy) GPU counts."""
    if toml_gpus is None:
        form_a = 0
    elif type(toml_gpus) is not int or toml_gpus < 0:
        raise ValueError("Task environment gpus must be a non-negative integer")
    else:
        form_a = toml_gpus
    form_b = _compose_gpu_count(compose_doc)
    if form_a > 0 and form_b > 0 and form_a != form_b:
        raise ValueError(
            f"Conflicting GPU counts: task.toml declares {form_a}, Compose declares {form_b}"
        )
    return max(form_a, form_b)


def parse_visible_gpu_ids(env: Mapping[str, str], expected_count: int) -> list[str]:
    """Read CUDA_VISIBLE_DEVICES and fail closed unless it supplies exact distinct GPU IDs."""
    if type(expected_count) is not int or expected_count < 1:
        raise ValueError("expected_count must be a positive integer")
    raw = env.get("CUDA_VISIBLE_DEVICES")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("CUDA_VISIBLE_DEVICES must be set to explicit GPU IDs")
    ids = [part.strip() for part in raw.split(",")]
    if (
        any(
            not item
            or any(ch.isspace() for ch in item)
            or item.startswith("-")
            or item.lower() in _REJECTED_TOKENS
            for item in ids
        )
        or len(set(ids)) != len(ids)
        or len(ids) != expected_count
    ):
        raise ValueError(
            f"CUDA_VISIBLE_DEVICES must list {expected_count} distinct explicit GPU ID(s)"
        )
    return ids


def gpu_device_reservation(device_ids: Sequence[str]) -> dict[str, Any]:
    """Return a Docker Compose device reservation pinned to explicit NVIDIA GPU IDs."""
    if isinstance(device_ids, (str, bytes)) or not isinstance(device_ids, Sequence):
        raise ValueError("device_ids must be a non-empty sequence of GPU IDs")
    pinned = list(device_ids)
    if (
        not pinned
        or any(not isinstance(item, str) or not item.strip() for item in pinned)
        or len(set(pinned)) != len(pinned)
    ):
        raise ValueError("device_ids must contain distinct non-empty GPU ID strings")
    return {"driver": "nvidia", "device_ids": pinned, "capabilities": ["gpu"]}
