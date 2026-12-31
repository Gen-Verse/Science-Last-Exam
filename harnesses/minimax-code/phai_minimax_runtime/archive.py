"""Pinned Node + @minimax-ai/code bundles cached on the trusted worker."""

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from phai_minimax_runtime.host_env import host_bootstrap_env, require_host_binary
from phai_minimax_runtime.parameters import parameter_definitions

MINIMAX_VERSION = parameter_definitions()["version"]["default"]
_NPM_ORIGIN = "https://registry.npmjs.org"
_NODE_VERSION = "24.24.0"
_NODE_URL = f"https://nodejs.org/dist/v{_NODE_VERSION}/node-v{_NODE_VERSION}-linux-x64.tar.xz"
_NODE_SHA256 = "e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17"

ARCHIVES = {
    "0.9.2": {
        "package": "@minimax-ai/code",
        "path": "/@minimax-ai/code/-/code-0.9.2.tgz",
        "sha512": (
            "f9dcc0b2c1c60f56b8db94e9d3505cae38c1af137a9a4a396a05c121568eac10"
            "61aad92dd7c882778e6e9dc26499475dbcc6075a7a4b251fe23e80640a6e5820"
        ),
    }
}


def archive_spec(version=MINIMAX_VERSION):
    if not isinstance(version, str) or version not in ARCHIVES:
        raise ValueError(f"Unsupported MiniMax Code version: {version}")
    return ARCHIVES[version]


def native_installation(version=MINIMAX_VERSION):
    archive_spec(version)
    root = f"/opt/phai-minimax/{version}"
    return root, f"{root}/node", f"{root}/node_modules/.bin/mcode"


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


def _ensure_node_tree(cache, env):
    target = cache / f"node-dist-v{_NODE_VERSION}"
    node_bin = target / "bin/node"
    npm_bin = target / "bin/npm"
    with (cache / f"node-dist-v{_NODE_VERSION}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            marker = json.loads((target / "complete.json").read_text())
            if (
                node_bin.is_file()
                and npm_bin.exists()
                and marker["archive_sha256"] == _NODE_SHA256
                and marker["binary_sha256"] == _digest(node_bin, "sha256")
            ):
                return target
        except (OSError, ValueError, KeyError, TypeError):
            pass
        with tempfile.TemporaryDirectory(prefix=".node-dist-", dir=cache) as temporary:
            stage = Path(temporary)
            override = env.get("PHAI_NODE_ARCHIVE") or os.environ.get("PHAI_NODE_ARCHIVE")
            archive = Path(override) if override else stage / "node.tar.xz"
            if not override:
                _download_file([_NODE_URL], archive, _NODE_SHA256, "sha256", env)
            elif _digest(archive, "sha256") != _NODE_SHA256:
                raise ValueError("Node archive SHA256 mismatch")
            ready = stage / "ready"
            ready.mkdir()
            subprocess.run(
                ["tar", "xJf", str(archive), "--strip-components=1", "-C", str(ready)],
                check=True,
                capture_output=True,
            )
            (ready / "complete.json").write_text(
                json.dumps(
                    {
                        "archive_sha256": _NODE_SHA256,
                        "binary_sha256": _digest(ready / "bin/node", "sha256"),
                    }
                )
            )
            if target.is_symlink():
                target.unlink()
            elif target.exists():
                shutil.rmtree(target)
            ready.rename(target)
        return target


def ensure_minimax_bundle(
    cache_dir, *, version=MINIMAX_VERSION, bundle_path=None, download_env=None
):
    """Return a verified tarball containing node + @minimax-ai/code ready to upload."""
    spec = archive_spec(version)
    cache = Path(cache_dir).expanduser().resolve()
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"minimax-{version}"
    bundle_tgz = target / "minimax-bundle.tar.gz"
    with (cache / f"minimax-{version}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            marker = json.loads((target / "complete.json").read_text())
            if (
                bundle_tgz.is_file()
                and not bundle_tgz.is_symlink()
                and marker.get("native_verified") is True
                and marker["package_sha512"] == spec["sha512"]
                and marker["bundle_sha256"] == _digest(bundle_tgz, "sha256")
            ):
                return bundle_tgz
        except (OSError, ValueError, KeyError, TypeError):
            pass
        env = host_bootstrap_env(download_env)
        override = (
            bundle_path or env.get("PHAI_MINIMAX_BUNDLE") or os.environ.get("PHAI_MINIMAX_BUNDLE")
        )
        if override:
            supplied = Path(override)
            if not supplied.is_file():
                raise ValueError(f"MiniMax bundle not found: {supplied}")
            return supplied
        node_dist = _ensure_node_tree(cache, env)
        with tempfile.TemporaryDirectory(prefix=".minimax-install-", dir=cache) as temporary:
            stage = Path(temporary)
            pkg_tgz = stage / "minimax.tgz"
            mirror = env.get("NPM_CONFIG_REGISTRY", "").rstrip("/")
            urls = [mirror + spec["path"]] if mirror else []
            if env.get("PHAI_DEPENDENCY_ORIGIN_FALLBACK") != "0":
                urls.append(_NPM_ORIGIN + spec["path"])
            if not urls:
                raise ValueError("No npm registry configured and origin fallback disabled")
            _download_file(urls, pkg_tgz, spec["sha512"], "sha512", env)
            tree = stage / "tree"
            tree.mkdir()
            shutil.copy2(node_dist / "bin/node", tree / "node")
            (tree / "node").chmod(0o755)
            npm_env = {
                **env,
                "PATH": f"{node_dist / 'bin'}{os.pathsep}{env.get('PATH', os.defpath)}",
                "NPM_CONFIG_AUDIT": "false",
                "NPM_CONFIG_FUND": "false",
            }
            if mirror:
                npm_env["NPM_CONFIG_REGISTRY"] = mirror
            subprocess.run(
                [
                    str(node_dist / "bin/npm"),
                    "install",
                    "--no-save",
                    str(pkg_tgz),
                ],
                cwd=tree,
                env=npm_env,
                check=True,
                capture_output=True,
            )
            ready = stage / "ready"
            ready.mkdir()
            out_tgz = ready / "minimax-bundle.tar.gz"
            with tarfile.open(out_tgz, "w:gz") as out:
                out.add(tree, arcname=".")
            (ready / "complete.json").write_text(
                json.dumps(
                    {
                        "package_sha512": spec["sha512"],
                        "node_version": _NODE_VERSION,
                        "native_verified": True,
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
