"""Pinned Antigravity CLI (agy) binaries verified by SHA-256 on the trusted worker."""

import hashlib
import os
from pathlib import Path

from phai_antigravity_runtime.host_env import host_bootstrap_env
from phai_antigravity_runtime.parameters import parameter_definitions

AGY_VERSION = parameter_definitions()["version"]["default"]

ARCHIVES = {
    "1.6.4": {
        "sha256": "043f28fec0cb2dcf11e48e3789bef1c3588ed820a852bb0f02ddcd666132c9b9",
    },
    "1.6.7": {
        "sha256": "aecc6f5f38c7b8176a3b8ce4e5bf43f400a07a23d81cd892cb24cfcf73ab2eb6",
    },
}


def archive_spec(version=AGY_VERSION):
    if not isinstance(version, str) or version not in ARCHIVES:
        raise ValueError(f"Unsupported Antigravity CLI version: {version}")
    return ARCHIVES[version]


def native_installation(version=AGY_VERSION):
    archive_spec(version)
    root = f"/opt/phai-antigravity/{version}"
    return root, f"{root}/agy", version


def fallback_installation(version=AGY_VERSION):
    """Writable executable install path for read-only rootfs containers."""
    archive_spec(version)
    root = f"/tmp/phai-antigravity/{version}"
    return root, f"{root}/agy", version


def _sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def ensure_antigravity(cache_dir, *, version=AGY_VERSION, binary_path=None, download_env=None):
    """Locate and SHA-256-verify the pinned Linux x64 agy binary on the worker.

    Antigravity CLI is distributed outside npmjs. Operators stage the pinned
    binary at ``<cache_dir>/agy-<version>/agy`` or pass ``PHAI_ANTIGRAVITY_BINARY``.
    """
    spec = archive_spec(version)
    env = host_bootstrap_env(download_env)
    cache = Path(cache_dir).expanduser().resolve()
    candidates = []
    override = (
        binary_path
        or env.get("PHAI_ANTIGRAVITY_BINARY")
        or os.environ.get("PHAI_ANTIGRAVITY_BINARY")
    )
    if override:
        candidates.append(Path(override))
    candidates.extend(
        [
            cache / f"agy-{version}" / "agy",
            cache / f"agy-{version}",
        ]
    )
    for candidate in candidates:
        resolved = candidate.expanduser()
        if resolved.is_file():
            digest = _sha256(resolved)
            if digest != spec["sha256"]:
                raise ValueError(
                    f"Antigravity CLI {version} SHA-256 mismatch at {resolved}: "
                    f"expected {spec['sha256']}, got {digest}"
                )
            return resolved
    raise RuntimeError(
        f"Pinned Antigravity CLI {version} binary not found; stage SHA-256 "
        f"{spec['sha256']} at {cache / f'agy-{version}' / 'agy'} "
        "or set PHAI_ANTIGRAVITY_BINARY"
    )
