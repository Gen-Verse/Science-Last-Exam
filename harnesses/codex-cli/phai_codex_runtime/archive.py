"""Single source of the pinned native archive and its verified worker installer."""

import fcntl
import hashlib
import json
import shutil
import subprocess
import tarfile
import tempfile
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


def archive_spec(version):
    if not isinstance(version, str) or version not in ARCHIVES:
        raise ValueError(f"Unsupported Codex CLI version: {version}")
    return ARCHIVES[version]


def _files(spec):
    return (*(_NATIVE / name for name in spec["binaries"]), _NATIVE / "codex-package.json")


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


def _complete(root, version=CODEX_VERSION):
    spec = archive_spec(version)
    try:
        marker = json.loads((root / "complete.json").read_text())
        return (
            not root.is_symlink()
            and marker["archive_sha512"] == spec["sha512"]
            and all(
                (root / name).is_file()
                and not (root / name).is_symlink()
                and marker["files"][str(name)] == _sha256(root / name)
                for name in _files(spec)
            )
            and _version_matches(root / _BINARY, version)
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def ensure_codex(cache_dir, *, version=CODEX_VERSION, archive_path=None, download_env=None):
    """Return the verified pinned Linux x64 binary, never an executable from PATH.

    ``archive_path`` supplies an offline archive, subject to the same SHA512 pin.
    ``download_env`` overlays the minimal worker environment for downloads.
    An interprocess lock and atomic directory rename keep incomplete installs out
    of the cache. Each reuse verifies both installed binaries and Codex's version.
    """
    spec = archive_spec(version)
    cache = Path(cache_dir).expanduser().resolve()
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"codex-{version}"
    with (cache / f"codex-{version}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if _complete(target, version):
            return target / _BINARY
        with tempfile.TemporaryDirectory(prefix=".codex-install-", dir=cache) as temporary:
            stage = Path(temporary)
            archive = Path(archive_path) if archive_path is not None else stage / "codex.tgz"
            if archive_path is None:
                env = host_bootstrap_env(download_env)
                for binary in ("curl", "bash", "sha512sum"):
                    require_host_binary(binary, env)
                subprocess.run(
                    ["bash", "-ec", codex_archive_download_command(version)],
                    env={
                        **env,
                        "stage": str(stage),
                    },
                    check=True,
                )
            with archive.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha512").hexdigest()
            if digest != spec["sha512"]:
                raise ValueError("Codex archive SHA512 does not match pinned archive")
            install = stage / "install"
            install.mkdir()
            with tarfile.open(archive, "r:gz") as bundle:
                # Extract only required regular files; links and unrelated archive
                # entries can never create paths outside this staging directory.
                for relative in _files(spec):
                    member = bundle.getmember(relative.as_posix())
                    if not member.isfile():
                        raise ValueError(f"Codex archive member must be regular: {relative}")
                    bundle.extract(member, install, filter="data")
                    (install / relative).chmod(
                        0o755 if relative != _NATIVE / "codex-package.json" else 0o644
                    )
            if not _version_matches(install / _BINARY, version):
                raise ValueError("Codex binary version does not match pinned version")
            (install / "complete.json").write_text(
                json.dumps(
                    {
                        "archive_sha512": spec["sha512"],
                        "files": {str(name): _sha256(install / name) for name in _files(spec)},
                    },
                    sort_keys=True,
                )
            )
            if target.is_symlink():
                target.unlink()
            elif target.exists():
                shutil.rmtree(target)
            install.rename(target)
        return target / _BINARY
