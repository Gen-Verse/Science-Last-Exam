"""Frozen Harness environments. Only complete syncs can satisfy a cache hit."""

import fcntl
import hashlib
import os
import subprocess
import sys
from pathlib import Path

from phai_eval.contracts.packages.evaluation_parameters import harness_package
from phai_eval.contracts.packages.harness_manifest import read_harness_manifest
from phai_eval.runners.constants import PYPI_INDEX
from phai_eval.sdk.redaction import PROXY_ENV_KEYS, redact_text


def _environment(*extra):
    names = {"PATH", "HOME", "LANG", "LC_ALL", *extra}
    return {key: value for key, value in os.environ.items() if key in names}


def sync_environment(package, runtime, environment, *, frozen_package=False):
    command = [
        "uv",
        "sync",
        "--frozen",
        "--no-config",
        "--no-dev",
        "--default-index",
        PYPI_INDEX,
    ]
    if frozen_package:
        command.append("--no-editable")
    if runtime.get("python"):
        command.extend(["--python", runtime["python"]])
    proxy_names = [key for key in os.environ if key.lower() in (*PROXY_ENV_KEYS, "no_proxy")]
    result = subprocess.run(
        command,
        cwd=package,
        text=True,
        capture_output=True,
        env={
            **_environment("UV_CACHE_DIR", "UV_OFFLINE", "XDG_CACHE_HOME", *proxy_names),
            "UV_PROJECT_ENVIRONMENT": str(environment),
        },
    )
    if result.returncode:
        raise RuntimeError(f"Harness uv sync failed: {redact_text(result.stderr or '')[-1000:]}")
    return str(environment / "bin" / "python")


def _cache_key(package):
    # Non-editable installs must survive a checkout move and source changes.
    digest = hashlib.sha256()
    paths = {package / name for name in ("pyproject.toml", "uv.lock", "phai-harness.toml")}
    for root, dirs, files in os.walk(package):
        dirs[:] = [name for name in dirs if not name.startswith(".") and name != "__pycache__"]
        if Path(root) == package and "tests" in dirs:
            dirs.remove("tests")
        paths.update(Path(root) / name for name in files if not name.endswith(".pyc"))
    for path in sorted(paths):
        digest.update(path.relative_to(package).as_posix().encode() + b"\0")
        digest.update(path.stat().st_size.to_bytes(8, "big"))
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def harbor_python(harness):
    package = harness_package(harness)
    if not package or not (package / "phai-harness.toml").is_file():
        return sys.executable
    runtime = read_harness_manifest(package / "phai-harness.toml").get("runtime", {})
    if runtime.get("kind") != "uv":
        return sys.executable
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache").resolve()
    root = cache / "phai" / "eval-envs"
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    environment = root / _cache_key(package)
    python = environment / "bin/python"
    ready = environment / ".synced"
    with environment.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not ready.is_file() or not python.is_file():
            ready.unlink(missing_ok=True)
            sync_environment(package, runtime, environment, frozen_package=True)
            ready.touch()
    return str(python)
