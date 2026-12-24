"""Restricted environment for trusted worker bootstrap subprocesses."""

import os
import shutil


def host_bootstrap_env(download_env=None):
    """Overlay explicit download settings on the worker's minimal process base."""
    env = {key: os.environ[key] for key in ("PATH", "LANG", "TMPDIR") if key in os.environ}
    allowed = {
        "PATH",
        "LANG",
        "TMPDIR",
        "PIP_INDEX_URL",
        "PIP_TRUSTED_HOST",
        "UV_DEFAULT_INDEX",
        "UV_INDEX_URL",
        "UV_PYTHON_INSTALL_MIRROR",
        "UV_CACHE_DIR",
        "UV_PYTHON",
        "UV_PYTHON_DOWNLOADS",
        "UV_NO_CONFIG",
        "NPM_CONFIG_REGISTRY",
        "PHAI_DEPENDENCY_ORIGIN_FALLBACK",
    }
    proxies = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
    env.update(
        {
            key: value
            for key, value in (download_env or {}).items()
            if key in allowed or key.lower() in proxies
        }
    )
    return env


def require_host_binary(binary, env):
    """Diagnose a missing worker tool before subprocess raises an opaque ENOENT."""
    if shutil.which(binary, path=env.get("PATH", os.defpath)) is None:
        raise RuntimeError(f"Missing host prerequisite: {binary}; install it on the worker PATH")
