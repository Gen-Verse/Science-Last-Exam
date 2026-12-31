"""Pinned Node + @qwen-code/qwen-code archives cached on the trusted worker."""

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from phai_qwen_runtime.host_env import host_bootstrap_env, require_host_binary
from phai_qwen_runtime.parameters import parameter_definitions

QWEN_VERSION = parameter_definitions()["version"]["default"]
_NPM_ORIGIN = "https://registry.npmjs.org"
_NODE_VERSION = "24.24.0"
_NODE_URL = f"https://nodejs.org/dist/v{_NODE_VERSION}/node-v{_NODE_VERSION}-linux-x64.tar.xz"
_NODE_SHA256 = "e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17"

ARCHIVES = {
    "0.35.1": {
        "path": "/@qwen-code/qwen-code/-/qwen-code-0.35.1.tgz",
        "sha512": (
            "ee35162d33c7ba2d246747e3fd991aa1265eb9d9edc9ed619f0ca72597da6619"
            "445845c520135a9bbd52d7d2090fc10bafdacc893c93666fbad0572434246311"
        ),
    },
    "0.31.1": {
        "path": "/@qwen-code/qwen-code/-/qwen-code-0.31.1.tgz",
        "sha512": (
            "f2927b96169ebbe4ffd6e31806d74ea98a28cddc85167a2270a3432aa726aba5"
            "f551686fb8098efd7d21d1935598e2f3e041e732599c6ef7e48a2f08249f65bb"
        ),
    },
}


def archive_spec(version=QWEN_VERSION):
    if not isinstance(version, str) or version not in ARCHIVES:
        raise ValueError(f"Unsupported Qwen Code version: {version}")
    return ARCHIVES[version]


def native_installation(version=QWEN_VERSION):
    archive_spec(version)
    root = f"/opt/phai-qwen/{version}"
    return (
        root,
        f"{root}/node",
        f"{root}/node_modules/@qwen-code/qwen-code/cli-entry.js",
    )


def fallback_installation(version=QWEN_VERSION):
    """Writable executable install path for read-only rootfs containers."""
    archive_spec(version)
    root = f"/tmp/phai-qwen/{version}"
    return (
        root,
        f"{root}/node",
        f"{root}/node_modules/@qwen-code/qwen-code/cli-entry.js",
    )


def _digest(path, algorithm):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, algorithm).hexdigest()


def _download_file(urls, target, expected_digest, algorithm, env):
    require_host_binary("curl", env)
    for url in urls:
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
                    url,
                    "-o",
                    str(target),
                ],
                env=env,
                check=True,
                capture_output=True,
            )
            if _digest(target, algorithm) != expected_digest:
                raise ValueError(f"Archive {algorithm} mismatch for {url}")
            return
        except (subprocess.CalledProcessError, ValueError):
            if url == urls[-1]:
                raise


def _ensure_node(cache, env):
    target = cache / f"node-v{_NODE_VERSION}"
    binary = target / "node"
    with (cache / f"node-v{_NODE_VERSION}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            marker = json.loads((target / "complete.json").read_text())
            if (
                binary.is_file()
                and not binary.is_symlink()
                and marker["archive_sha256"] == _NODE_SHA256
                and marker["binary_sha256"] == _digest(binary, "sha256")
            ):
                return binary
        except (OSError, ValueError, KeyError, TypeError):
            pass
        with tempfile.TemporaryDirectory(prefix=".node-install-", dir=cache) as temporary:
            stage = Path(temporary)
            override = env.get("PHAI_NODE_ARCHIVE") or os.environ.get("PHAI_NODE_ARCHIVE")
            archive = Path(override) if override else stage / "node.tar.xz"
            if not override:
                _download_file([_NODE_URL], archive, _NODE_SHA256, "sha256", env)
            elif _digest(archive, "sha256") != _NODE_SHA256:
                raise ValueError("Node archive SHA256 mismatch")
            ready = stage / "ready"
            ready.mkdir()
            member_name = f"node-v{_NODE_VERSION}-linux-x64/bin/node"
            with tarfile.open(archive, "r:xz") as bundle:
                member = bundle.getmember(member_name)
                if not member.isfile():
                    raise ValueError("Node archive bin/node must be a regular file")
                with bundle.extractfile(member) as src, (ready / "node").open("wb") as dst:
                    shutil.copyfileobj(src, dst)
            (ready / "node").chmod(0o755)
            (ready / "complete.json").write_text(
                json.dumps(
                    {
                        "archive_sha256": _NODE_SHA256,
                        "binary_sha256": _digest(ready / "node", "sha256"),
                    }
                )
            )
            if target.is_symlink():
                target.unlink()
            elif target.exists():
                shutil.rmtree(target)
            ready.rename(target)
        return binary


def ensure_qwen_bundle(cache_dir, *, version=QWEN_VERSION, archive_path=None, download_env=None):
    """Return a verified tarball containing node + @qwen-code/qwen-code ready to upload."""
    spec = archive_spec(version)
    cache = Path(cache_dir).expanduser().resolve()
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"qwen-{version}"
    bundle_tgz = target / "qwen-bundle.tar.gz"
    with (cache / f"qwen-{version}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            marker = json.loads((target / "complete.json").read_text())
            if (
                bundle_tgz.is_file()
                and not bundle_tgz.is_symlink()
                and marker.get("node_version") == _NODE_VERSION
                and marker["package_sha512"] == spec["sha512"]
                and marker["bundle_sha256"] == _digest(bundle_tgz, "sha256")
            ):
                return bundle_tgz
        except (OSError, ValueError, KeyError, TypeError):
            pass
        env = host_bootstrap_env(download_env)
        override = (
            archive_path or env.get("PHAI_QWEN_ARCHIVE") or os.environ.get("PHAI_QWEN_ARCHIVE")
        )
        node_bin = _ensure_node(cache, env)
        with tempfile.TemporaryDirectory(prefix=".qwen-install-", dir=cache) as temporary:
            stage = Path(temporary)
            pkg_tgz = Path(override) if override else stage / "qwen.tgz"
            if not override:
                mirror = env.get("NPM_CONFIG_REGISTRY", "").rstrip("/")
                urls = [mirror + spec["path"]] if mirror else []
                if env.get("PHAI_DEPENDENCY_ORIGIN_FALLBACK") != "0":
                    urls.append(_NPM_ORIGIN + spec["path"])
                if not urls:
                    raise ValueError("No npm registry configured and origin fallback disabled")
                _download_file(urls, pkg_tgz, spec["sha512"], "sha512", env)
            elif _digest(pkg_tgz, "sha512") != spec["sha512"]:
                raise ValueError("Qwen Code archive SHA512 does not match pinned archive")
            tree = stage / "tree"
            pkg_root = tree / "node_modules/@qwen-code/qwen-code"
            pkg_root.mkdir(parents=True)
            shutil.copy2(node_bin, tree / "node")
            (tree / "node").chmod(0o755)
            with tarfile.open(pkg_tgz, "r:gz") as pkg:
                for member in pkg.getmembers():
                    if not member.name.startswith("package/"):
                        continue
                    rel = member.name.removeprefix("package/")
                    if not rel or rel.startswith("/") or ".." in Path(rel).parts:
                        continue
                    dest = pkg_root / rel
                    if member.isdir():
                        dest.mkdir(parents=True, exist_ok=True)
                    elif member.isfile():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        with pkg.extractfile(member) as src, dest.open("wb") as dst:
                            shutil.copyfileobj(src, dst)
                        dest.chmod(0o755 if member.mode & 0o111 else 0o644)
            ready = stage / "ready"
            ready.mkdir()
            out_tgz = ready / "qwen-bundle.tar.gz"
            with tarfile.open(out_tgz, "w:gz") as out:
                out.add(tree, arcname=".")
            (ready / "complete.json").write_text(
                json.dumps(
                    {
                        "package_sha512": spec["sha512"],
                        "node_version": _NODE_VERSION,
                        "bundle_sha256": _digest(out_tgz, "sha256"),
                    }
                )
            )
            if target.is_symlink():
                target.unlink()
            elif target.exists():
                shutil.rmtree(target)
            ready.rename(target)
        return bundle_tgz
