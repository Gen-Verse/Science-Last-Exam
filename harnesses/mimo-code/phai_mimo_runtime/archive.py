"""Pinned MiMo Code (mimo) native Linux x64 binaries verified by SHA-256 on the worker."""

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from phai_mimo_runtime.host_env import host_bootstrap_env, require_host_binary
from phai_mimo_runtime.parameters import parameter_definitions

MIMO_VERSION = parameter_definitions()["version"]["default"]

ARCHIVES = {
    "0.1.18": {
        "url": (
            "https://github.com/XiaomiMiMo/MiMo-Code/releases/download/"
            "v0.1.18/mimocode-linux-x64.tar.gz"
        ),
        "archive_sha256": "89774d40aa5b9c298b2532781a9f682b895663534ef8943f93471e436a3ad854",
        "binary_sha256": "24d1ca8b2a67d2ce4b3d2d5017d4a29b60acd7563cc588e67118bf4b1f864cd7",
        "member": "mimo",
    }
}


def archive_spec(version=MIMO_VERSION):
    if not isinstance(version, str) or version not in ARCHIVES:
        raise ValueError(f"Unsupported MiMo Code version: {version}")
    return ARCHIVES[version]


def native_installation(version=MIMO_VERSION):
    archive_spec(version)
    root = f"/opt/phai-mimo/{version}"
    return root, f"{root}/mimo", version


def fallback_installation(version=MIMO_VERSION):
    """Writable executable install path for read-only rootfs containers."""
    archive_spec(version)
    root = f"/tmp/phai-mimo/{version}"
    return root, f"{root}/mimo", version


def _sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _download_file(url, target, expected_sha256, env):
    require_host_binary("curl", env)
    subprocess.run(
        [
            "curl",
            "--fail",
            "--location",
            "--retry",
            "2",
            "--connect-timeout",
            "5",
            "--max-time",
            "600",
            url,
            "-o",
            str(target),
        ],
        env=env,
        check=True,
        capture_output=True,
    )
    digest = _sha256(target)
    if digest != expected_sha256:
        raise ValueError(
            f"MiMo Code archive SHA-256 mismatch for {url}: "
            f"expected {expected_sha256}, got {digest}"
        )


def ensure_mimo(
    cache_dir, *, version=MIMO_VERSION, binary_path=None, archive_path=None, download_env=None
):
    """Return a SHA-256-verified Linux x64 mimo binary cached on the trusted worker."""
    spec = archive_spec(version)
    env = host_bootstrap_env(download_env)
    direct = binary_path or env.get("PHAI_MIMO_BINARY") or os.environ.get("PHAI_MIMO_BINARY")
    if direct:
        resolved = Path(direct).expanduser()
        if not resolved.is_file():
            raise ValueError(f"MiMo Code binary not found at {resolved}")
        digest = _sha256(resolved)
        if digest != spec["binary_sha256"]:
            raise ValueError(
                f"MiMo Code {version} binary SHA-256 mismatch at {resolved}: "
                f"expected {spec['binary_sha256']}, got {digest}"
            )
        return resolved

    cache = Path(cache_dir).expanduser().resolve()
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"mimo-{version}"
    binary = target / "mimo"
    with (cache / f"mimo-{version}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            marker = json.loads((target / "complete.json").read_text())
            if (
                binary.is_file()
                and not binary.is_symlink()
                and marker["archive_sha256"] == spec["archive_sha256"]
                and marker["binary_sha256"] == spec["binary_sha256"]
                and _sha256(binary) == spec["binary_sha256"]
            ):
                return binary
        except (OSError, ValueError, KeyError, TypeError):
            pass
        with tempfile.TemporaryDirectory(prefix=".mimo-install-", dir=cache) as temporary:
            stage = Path(temporary)
            override = (
                archive_path or env.get("PHAI_MIMO_ARCHIVE") or os.environ.get("PHAI_MIMO_ARCHIVE")
            )
            archive = Path(override).expanduser() if override else stage / "mimo.tar.gz"
            if not override:
                _download_file(spec["url"], archive, spec["archive_sha256"], env)
            elif _sha256(archive) != spec["archive_sha256"]:
                raise ValueError(f"MiMo Code {version} archive SHA-256 mismatch at {archive}")
            ready = stage / "ready"
            ready.mkdir()
            extracted = ready / "mimo"
            with tarfile.open(archive, "r:gz") as bundle:
                member = bundle.getmember(spec["member"])
                if not member.isfile():
                    raise ValueError("MiMo Code archive binary entry must be a regular file")
                with bundle.extractfile(member) as src, extracted.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
            extracted.chmod(0o755)
            binary_digest = _sha256(extracted)
            if binary_digest != spec["binary_sha256"]:
                raise ValueError(
                    f"Extracted MiMo Code {version} binary SHA-256 mismatch: "
                    f"expected {spec['binary_sha256']}, got {binary_digest}"
                )
            (ready / "complete.json").write_text(
                json.dumps(
                    {
                        "archive_sha256": spec["archive_sha256"],
                        "binary_sha256": binary_digest,
                    }
                )
            )
            if target.is_symlink():
                target.unlink()
            elif target.exists():
                shutil.rmtree(target)
            ready.rename(target)
        return binary
