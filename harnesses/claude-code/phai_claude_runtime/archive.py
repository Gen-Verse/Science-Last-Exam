"""Pinned native archives, verified and cached on the trusted worker."""

import fcntl
import hashlib
import json
import platform
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from phai_claude_runtime.host_env import host_bootstrap_env, require_host_binary
from phai_claude_runtime.parameters import parameter_definitions

CLAUDE_VERSION = parameter_definitions()["version"]["default"]
_ORIGIN = "https://registry.npmjs.org"
ARCHIVES = {
    "2.1.308": {
        "glibc": {
            "path": "/@anthropic-ai/claude-code-linux-x64/-/claude-code-linux-x64-2.1.308.tgz",
            "sha512": (
                "7df52bc9ebe91fb3ce4ad3c9ff1a54239475a3361b1fda3f0db87fc4f4a6c952"
                "5e8442e744c6664677a37509aad137a3396fd26cd9c9161086320c08b0ea854d"
            ),
        },
        "musl": {
            "path": (
                "/@anthropic-ai/claude-code-linux-x64-musl/-/claude-code-linux-x64-musl-2.1.308.tgz"
            ),
            "sha512": (
                "b19141b4ba18410123816fc62fac12f91ae6ef70ef225421fe68c3d0e89c8331"
                "6e9d745997dfea468819e84e783711465ad06405d639632441ca0335e65126e4"
            ),
        },
    },
    "2.1.327": {
        "glibc": {
            "path": "/@anthropic-ai/claude-code-linux-x64/-/claude-code-linux-x64-2.1.327.tgz",
            "sha512": (
                "b89db823eb78edca508dea37d59ac77a9b0543c414b0b8c2c660f12ec84c8d81"
                "c4b68c6141d80a7388ae56240368aa45aa7de9b91f398301e52e3e1eeecfb589"
            ),
        },
        "musl": {
            "path": (
                "/@anthropic-ai/claude-code-linux-x64-musl/-/claude-code-linux-x64-musl-2.1.327.tgz"
            ),
            "sha512": (
                "1a1c6f68ac5948d4853b218fdc3c26f90a07cf68794cc98e34df865dbe311f8b"
                "5b593e409efa024fa3fadabdf8d9f4dd1a8a275448a0107d5b9e47002cdccb3b"
            ),
        },
    },
    "2.1.353": {
        "glibc": {
            "path": "/@anthropic-ai/claude-code-linux-x64/-/claude-code-linux-x64-2.1.353.tgz",
            "sha512": (
                "2cb56b6e8e49e03e3fffa23b7488230728966b5d5c2934b852b8fad4bc84e39e"
                "0f47ca1ae239e9f719835ea4e2859f6a77ab6f1a155ac701ef501b0cda1b6a72"
            ),
        },
        "musl": {
            "path": (
                "/@anthropic-ai/claude-code-linux-x64-musl/-/claude-code-linux-x64-musl-2.1.353.tgz"
            ),
            "sha512": (
                "c0b15ccd84f3bb4959b64a33feab994e4cd1c6f6984c1ad2e516be11bdf40107"
                "54888d7f2b225b325f836e82f3fa474f316dc58b8f7b5f4efb695519ef15b149"
            ),
        },
    },
}


def _archives(version):
    if not isinstance(version, str) or version not in ARCHIVES:
        raise ValueError(f"Unsupported Claude Code version: {version}")
    return ARCHIVES[version]


def native_installation(version=CLAUDE_VERSION):
    _archives(version)
    root = f"/opt/phai-claude/{version}"
    return root, root + "/claude", f"{version} (Claude Code)"


def archive_spec(libc, version=CLAUDE_VERSION):
    return _archives(version)[libc]


def _download(spec, bundle_path, env):
    require_host_binary("curl", env)
    mirror = env.get("NPM_CONFIG_REGISTRY", "").rstrip("/")
    registries = [mirror] if mirror else []
    if env.get("PHAI_DEPENDENCY_ORIGIN_FALLBACK") != "0" and _ORIGIN not in registries:
        registries.append(_ORIGIN)
    if not registries:
        raise ValueError("No npm registry configured and origin fallback disabled")
    for registry in registries:
        try:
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
                    registry + spec["path"],
                    "-o",
                    str(bundle_path),
                ],
                env=env,
                check=True,
                capture_output=True,
            )
            if _digest(bundle_path, "sha512") != spec["sha512"]:
                raise ValueError("Claude archive SHA512 does not match pinned archive")
            return
        except (subprocess.CalledProcessError, ValueError):
            if registry == registries[-1]:
                raise


# Loader paths are checked using only shell builtins, even in slim task images.
LIBC_COMMAND = """set -eu
for loader in /lib/ld-musl-x86_64.so.1 /lib64/ld-musl-x86_64.so.1; do
    if [ -f "$loader" ]; then printf musl; exit 0; fi
done
for loader in /lib64/ld-linux-x86-64.so.2 /lib/x86_64-linux-gnu/ld-linux-x86-64.so.2; do
    if [ -f "$loader" ]; then printf glibc; exit 0; fi
done
printf '%s\n' 'Cannot identify supported x86_64 libc: expected musl or glibc loader' >&2
exit 1
"""


def worker_libc():
    if platform.machine() not in {"x86_64", "AMD64"}:
        raise ValueError("Claude native archive requires Linux x86_64")
    env = host_bootstrap_env()
    require_host_binary("sh", env)
    result = subprocess.run(["sh", "-ec", LIBC_COMMAND], capture_output=True, text=True, env=env)
    if result.returncode:
        raise ValueError("Cannot identify supported worker libc (musl or glibc)")
    return result.stdout.strip()


def _digest(path, algorithm):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, algorithm).hexdigest()


def ensure_claude(
    cache_dir, *, version=CLAUDE_VERSION, libc=None, archive_path=None, download_env=None
):
    """Return a hash-verified executable cached by CLI version and target libc.

    Only the regular package/claude member is read. Cache reuse verifies its
    digest; an interprocess lock and staged rename prevent partial installs.
    The target may use a different libc, so version execution is the caller's job.
    """
    archives = _archives(version)
    libc = libc or worker_libc()
    spec = archives[libc]
    cache = Path(cache_dir).expanduser().resolve()
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"claude-{version}-{libc}"
    with (cache / f"claude-{version}-{libc}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            marker = json.loads((target / "complete.json").read_text())
            binary = target / "claude"
            if (
                not target.is_symlink()
                and not binary.is_symlink()
                and binary.is_file()
                and binary.stat().st_mode & 0o111
                and marker["archive_sha512"] == spec["sha512"]
                and marker["binary_sha256"] == _digest(binary, "sha256")
            ):
                return binary
        except (OSError, ValueError, KeyError, TypeError):
            pass
        with tempfile.TemporaryDirectory(prefix=".claude-install-", dir=cache) as temporary:
            stage = Path(temporary)
            bundle_path = Path(archive_path) if archive_path is not None else stage / "archive.tgz"
            if archive_path is None:
                _download(spec, bundle_path, host_bootstrap_env(download_env))
            elif _digest(bundle_path, "sha512") != spec["sha512"]:
                raise ValueError("Claude archive SHA512 does not match pinned archive")
            ready = stage / "ready"
            ready.mkdir()
            binary = ready / "claude"
            with tarfile.open(bundle_path, "r:gz") as bundle:
                members = [m for m in bundle.getmembers() if m.name == "package/claude"]
                if len(members) != 1 or not members[0].isfile():
                    raise ValueError("Claude archive must contain one regular package/claude")
                with bundle.extractfile(members[0]) as source, binary.open("wb") as output:
                    shutil.copyfileobj(source, output)
            binary.chmod(0o755)
            (ready / "complete.json").write_text(
                json.dumps(
                    {"archive_sha512": spec["sha512"], "binary_sha256": _digest(binary, "sha256")}
                )
            )
            if target.is_symlink():
                target.unlink()
            elif target.exists():
                shutil.rmtree(target)
            ready.rename(target)
        return target / "claude"
