"""Single source of the pinned native archive and its verified worker installer."""

import hashlib
import json
import subprocess
import tarfile
import tomllib
from pathlib import Path

from phai_codex_runtime.host_env import host_bootstrap_env, require_host_binary

_PARAMETERS = Path(__file__).with_name("parameters.toml")
if not _PARAMETERS.exists():
    _PARAMETERS = Path(__file__).parents[1] / "parameters.toml"
CODEX_VERSION = tomllib.loads(_PARAMETERS.read_text())["parameters"]["version"]["default"]
ARCHIVES = {
    "0.161.0": {
        "path": "/@openai/codex/-/codex-0.161.0-linux-x64.tgz",
        "sha512": (
            "01590dcde256c821c73f2839bf10fc504e9a16c61a3b0ab4ff1ea6b6690e2b2e"
            "8b763beccb12ebed0ed450b964f8c6b7f8f9eb37cb88c46dbf5c63d0f77ea180"
        ),
        "binaries": (
            "codex-resources/bwrap",
            "bin/codex",
            "bin/codex-code-mode-host",
            "codex-path/rg",
            "codex-resources/zsh/bin/zsh",
        ),
    },
    "0.173.0": {
        "path": "/@openai/codex/-/codex-0.173.0-linux-x64.tgz",
        "sha512": (
            "d625d999f5dda777d644801eaab13169756e6f0ebde52a494bf1c430cedd7f04"
            "d591475b18ad5f54b9102054faf073703805241d9a6f8c40daae0891ccd7c102"
        ),
        "binaries": (
            "codex-resources/bwrap",
            "bin/codex",
            "bin/codex-code-mode-host",
            "codex-path/rg",
        ),
    },
    "0.179.0": {
        "path": "/@openai/codex/-/codex-0.179.0-linux-x64.tgz",
        "sha512": (
            "e3edec707b872f22e4c2f7ae20489f4ef05e349abe3fae98d52fdefdbe83849d"
            "3b7a0a1bb34ca37cba83b7878b82b287a868e364e6463c2ec3e84c6519604ca8"
        ),
        "binaries": (
            "codex-resources/bwrap",
            "bin/codex",
            "bin/codex-code-mode-host",
            "codex-path/rg",
        ),
    },
    "0.180.0": {
        "path": "/@openai/codex/-/codex-0.180.0-linux-x64.tgz",
        "sha512": (
            "27834356eb39a264c22bea2737e6bc28551c5e63f675d737141fc53e292b1907"
            "c8539789c8c67fe60bb96efa78f7ef696dbbf1d98c0ee950ccaa64fe6ab73242"
        ),
        "binaries": (
            "codex-resources/bwrap",
            "bin/codex",
            "bin/codex-code-mode-host",
            "codex-path/rg",
        ),
    },
}
_ORIGIN = "https://registry.npmjs.org"
_NATIVE = Path("package/vendor/x86_64-unknown-linux-musl")
_BINARY = _NATIVE / "bin/codex"
_PACKAGE = _NATIVE / "codex-package.json"


def archive_spec(version):
    if not isinstance(version, str) or version not in ARCHIVES:
        raise ValueError(f"Unsupported Codex CLI version: {version}")
    return ARCHIVES[version]


def _files(spec):
    return (*(_NATIVE / name for name in spec["binaries"]), _PACKAGE)


def codex_archive_download_command(version=CODEX_VERSION):
    spec = archive_spec(version)
    path = spec["path"]
    # Try the configured npm mirror, then npmjs if origin fallback is allowed.
    # Both sources must match the same pinned SHA512.
    return f"""
archive_verified() {{
    echo '{spec["sha512"]}  '"$stage/codex.tgz" | sha512sum --check --status
}}
registry="${{NPM_CONFIG_REGISTRY:-}}"
if [ -n "$registry" ] && \
    curl --fail --location --connect-timeout 5 --max-time 600 \
        "${{registry%/}}{path}" -o "$stage/codex.tgz" && archive_verified; then
    :
else
    if [ "${{PHAI_DEPENDENCY_ORIGIN_FALLBACK:-1}}" = 0 ]; then
        echo "Codex archive download or integrity check failed:" \
            "${{registry%/}}{path} (origin fallback disabled)" >&2
        exit 1
    fi
    curl --fail --location --retry 2 --max-time 600 '{_ORIGIN}{path}' -o "$stage/codex.tgz"
    archive_verified
fi
"""


def _sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _version_matches(binary, version=CODEX_VERSION):
    try:
        result = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
            env=host_bootstrap_env(),
        )
        return result.stdout.strip() == f"codex-cli {version}"
    except (OSError, subprocess.SubprocessError):
        return False


def _verified_files(root, spec):
    marker_path = root / "complete.json"
    files = _files(spec)
    try:
        if root.is_symlink() or marker_path.is_symlink() or not marker_path.is_file():
            return False
        marker = json.loads(marker_path.read_text())
        return (
            marker["archive_sha512"] == spec["sha512"]
            and not any((root / parent).is_symlink() for name in files for parent in name.parents)
            and all(
                (root / name).is_file()
                and not (root / name).is_symlink()
                and marker["files"][str(name)] == _sha256(root / name)
                for name in files
            )
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _complete(root, version=CODEX_VERSION):
    # Package-test seeds may be read-only and are never repaired.
    return _verified_files(root, archive_spec(version)) and _version_matches(
        root / _BINARY, version
    )


def ensure_codex(cache_dir, *, version=CODEX_VERSION, archive_path=None, download_env=None):
    """Return the verified pinned Linux x64 binary, never an executable from PATH.

    ``archive_path`` supplies an offline archive, subject to the same SHA512 pin.
    ``download_env`` overlays the minimal worker environment for downloads.
    """
    # Standalone archive metadata and stream consumers do not load the worker SDK.
    from phai_eval.sdk.harness_runtime import (
        ensure_tree_readable,
        heal_file_mode,
        locked_cache_entry,
    )

    spec = archive_spec(version)
    cache = Path(cache_dir).expanduser().resolve()
    name = f"codex-{version}"

    def is_valid(root):
        if not _verified_files(root, spec):
            return False
        # A hit may have lost execute bits. Restore them before the version probe.
        for binary in spec["binaries"]:
            heal_file_mode(root / _NATIVE / binary, 0o755)
        heal_file_mode(root / _PACKAGE)
        heal_file_mode(root / "complete.json")
        ensure_tree_readable(root)
        if _version_matches(root / _BINARY, version):
            return True
        if root == cache / name:
            return False
        raise ValueError("Codex binary version does not match pinned version")

    def build(install):
        stage = install.parent
        archive = Path(archive_path) if archive_path is not None else stage / "codex.tgz"
        if archive_path is None:
            env = host_bootstrap_env(download_env)
            for binary in ("curl", "bash", "sha512sum"):
                require_host_binary(binary, env)
            subprocess.run(
                ["bash", "-ec", codex_archive_download_command(version)],
                env={**env, "stage": str(stage)},
                check=True,
            )
        with archive.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha512").hexdigest()
        if digest != spec["sha512"]:
            raise ValueError("Codex archive SHA512 does not match pinned archive")
        with tarfile.open(archive, "r:gz") as bundle:
            for relative in _files(spec):
                member = bundle.getmember(relative.as_posix())
                if not member.isfile():
                    raise ValueError(f"Codex archive member must be regular: {relative}")
                bundle.extract(member, install, filter="data")
        (install / "complete.json").write_text(
            json.dumps(
                {
                    "archive_sha512": spec["sha512"],
                    "files": {str(name): _sha256(install / name) for name in _files(spec)},
                },
                sort_keys=True,
            )
        )

    return locked_cache_entry(cache, name, is_valid=is_valid, build=build) / _BINARY
