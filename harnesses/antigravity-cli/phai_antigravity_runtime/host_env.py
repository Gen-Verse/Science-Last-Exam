"""Restricted environment for trusted worker bootstrap subprocesses."""

import os


def host_bootstrap_env(download_env=None):
    """Overlay explicit download settings on the worker's minimal process base."""
    env = {key: os.environ[key] for key in ("PATH", "LANG", "TMPDIR") if key in os.environ}
    allowed = {
        "PATH",
        "LANG",
        "TMPDIR",
        "PHAI_ANTIGRAVITY_BINARY",
    }
    env.update({key: value for key, value in (download_env or {}).items() if key in allowed})
    return env
