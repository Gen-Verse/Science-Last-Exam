"""Pinned Node + @moonshot-ai/kimi-code archives cached on the trusted worker."""

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

from phai_eval.sdk.harness_runtime import (
    heal_file_mode,
    locked_cache_entry,
    write_world_readable_tar_gz,
)
from phai_kimi_runtime.host_env import host_bootstrap_env, require_host_binary
from phai_kimi_runtime.parameters import parameter_definitions

KIMI_VERSION = parameter_definitions()["version"]["default"]
_NPM_ORIGIN = "https://registry.npmjs.org"
_NODE_VERSION = "24.24.0"
_NODE_URL = f"https://nodejs.org/dist/v{_NODE_VERSION}/node-v{_NODE_VERSION}-linux-x64.tar.xz"
_NODE_SHA256 = "e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17"

ARCHIVES = {
    "2.11.0": {
        "path": "/@moonshot-ai/kimi-code/-/kimi-code-2.11.0.tgz",
        "sha512": (
            "88dd805482a748685718d3173382b100aeb94c703b74ea18c5e5fa973a173867"
            "5994d2ea5f3b5090423e7f2b39e33fcf3234b644312ad983afde3947062d8daa"
        ),
    }
}


def archive_spec(version=KIMI_VERSION):
    if not isinstance(version, str) or version not in ARCHIVES:
        raise ValueError(f"Unsupported Kimi Code version: {version}")
    return ARCHIVES[version]


def native_installation(version=KIMI_VERSION):
    archive_spec(version)
    root = f"/opt/phai-kimi/{version}"
    return _installation(root)


def fallback_installation(version=KIMI_VERSION):
    archive_spec(version)
    root = f"/tmp/phai-kimi/{version}"
    return _installation(root)


def _installation(root):
    return (
        root,
        f"{root}/node",
        f"{root}/node_modules/@moonshot-ai/kimi-code/dist/main.mjs",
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
    def valid(target):
        binary = target / "node"
        metadata = target / "complete.json"
        if metadata.is_symlink():
            return False
        try:
            marker = json.loads(metadata.read_text())
            if not (
                binary.is_file()
                and not binary.is_symlink()
                and marker["archive_sha256"] == _NODE_SHA256
                and marker["binary_sha256"] == _digest(binary, "sha256")
            ):
                return False
        except (OSError, ValueError, KeyError, TypeError):
            return False
        heal_file_mode(binary, 0o755)
        return True

    def build(ready):
        override = env.get("PHAI_NODE_ARCHIVE") or os.environ.get("PHAI_NODE_ARCHIVE")
        archive = Path(override) if override else ready.parent / "node.tar.xz"
        if not override:
            _download_file([_NODE_URL], archive, _NODE_SHA256, "sha256", env)
        elif _digest(archive, "sha256") != _NODE_SHA256:
            raise ValueError("Node archive SHA256 mismatch")
        member_name = f"node-v{_NODE_VERSION}-linux-x64/bin/node"
        with tarfile.open(archive, "r:xz") as bundle:
            member = bundle.getmember(member_name)
            if not member.isfile():
                raise ValueError("Node archive bin/node must be a regular file")
            with bundle.extractfile(member) as src, (ready / "node").open("wb") as dst:
                shutil.copyfileobj(src, dst)
        (ready / "complete.json").write_text(
            json.dumps(
                {
                    "archive_sha256": _NODE_SHA256,
                    "binary_sha256": _digest(ready / "node", "sha256"),
                }
            )
        )

    return locked_cache_entry(cache, f"node-v{_NODE_VERSION}", is_valid=valid, build=build) / "node"


def ensure_kimi_bundle(cache_dir, *, version=KIMI_VERSION, archive_path=None, download_env=None):
    """Return a verified tarball containing node + @moonshot-ai/kimi-code ready to upload."""
    spec = archive_spec(version)
    cache = Path(cache_dir).expanduser().resolve()
    filename = "kimi-bundle.tar.gz"
    expected = {
        "package_sha512": spec["sha512"],
        "node_version": _NODE_VERSION,
    }

    def valid(target):
        bundle = target / filename
        metadata = target / "complete.json"
        if metadata.is_symlink():
            return False
        try:
            marker = json.loads(metadata.read_text())
            if not (
                bundle.is_file()
                and not bundle.is_symlink()
                and isinstance(marker, dict)
                and expected.items() <= marker.items()
                and marker["bundle_sha256"] == _digest(bundle, "sha256")
            ):
                return False
        except (OSError, ValueError, KeyError, TypeError):
            return False
        heal_file_mode(bundle)
        return True

    def build(ready):
        env = host_bootstrap_env(download_env)
        override = (
            archive_path or env.get("PHAI_KIMI_ARCHIVE") or os.environ.get("PHAI_KIMI_ARCHIVE")
        )
        node_bin = _ensure_node(cache, env)
        stage = ready.parent
        pkg_tgz = Path(override) if override else stage / "kimi.tgz"
        if not override:
            mirror = env.get("NPM_CONFIG_REGISTRY", "").rstrip("/")
            urls = [mirror + spec["path"]] if mirror else []
            if env.get("PHAI_DEPENDENCY_ORIGIN_FALLBACK") != "0":
                urls.append(_NPM_ORIGIN + spec["path"])
            if not urls:
                raise ValueError("No npm registry configured and origin fallback disabled")
            _download_file(urls, pkg_tgz, spec["sha512"], "sha512", env)
        elif _digest(pkg_tgz, "sha512") != spec["sha512"]:
            raise ValueError("Kimi Code archive SHA512 does not match pinned archive")
        tree = stage / "tree"
        pkg_root = tree / "node_modules/@moonshot-ai/kimi-code"
        pkg_root.mkdir(parents=True)
        shutil.copy2(node_bin, tree / "node")
        heal_file_mode(tree / "node", 0o755)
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
        bundle = ready / filename
        write_world_readable_tar_gz(tree, bundle)
        marker = {**expected, "bundle_sha256": _digest(bundle, "sha256")}
        (ready / "complete.json").write_text(json.dumps(marker))

    return locked_cache_entry(cache, f"kimi-{version}", is_valid=valid, build=build) / filename
