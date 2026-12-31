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
        "PHAI_MIMO_BINARY",
        "PHAI_MIMO_ARCHIVE",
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
