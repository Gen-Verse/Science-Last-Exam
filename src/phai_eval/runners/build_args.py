"""Local Docker build arguments. Only names may appear in argv."""

import json
import os
from importlib.resources import files

from phai_eval.contracts.images.mirror_args import PREFIX, TRUSTED_HOST, pip_trusted_hosts
from phai_eval.sdk.redaction import PROXY_ENV_KEYS

OFFICIAL_MIRRORS = json.loads(
    files("phai_eval.runners").joinpath("official_mirrors.json").read_text()
)


def _mirror_args(requested: set[str]) -> dict[str, str]:
    values = {}
    for key in sorted(requested):
        if key.startswith(PREFIX) and key in os.environ:
            values[key] = os.environ[key]
        elif key in OFFICIAL_MIRRORS:
            values[key] = OFFICIAL_MIRRORS[key]
    if TRUSTED_HOST in requested and TRUSTED_HOST not in values:
        values[TRUSTED_HOST] = pip_trusted_hosts(values)
    return values


def build_args(requested):
    values = {
        key: value
        for key, value in os.environ.items()
        if key.lower() in (*PROXY_ENV_KEYS, "no_proxy")
    }
    values.update(_mirror_args(requested))
    return [arg for key in values for arg in ("--build-arg", key)], values
