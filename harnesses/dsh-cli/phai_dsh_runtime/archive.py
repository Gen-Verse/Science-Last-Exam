"""Pinned Node + slim @deepseek-ai/dsh headless bundles cached on the trusted worker."""

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from phai_dsh_runtime.host_env import host_bootstrap_env, require_host_binary
from phai_dsh_runtime.parameters import parameter_definitions

DSH_VERSION = parameter_definitions()["version"]["default"]
_NPM_ORIGIN = "https://registry.npmjs.org"
_NODE_VERSION = "24.22.3"
_NODE_URL = f"https://nodejs.org/dist/v{_NODE_VERSION}/node-v{_NODE_VERSION}-linux-x64.tar.xz"
_NODE_SHA256 = "4f2b175a6d53a5c617a80dba2676238a0688cef28c6da4eba35c7d844e66fcfb"

ARCHIVES = {
    "0.3.0-rc.5": {
        "package": "@deepseek-ai/dsh",
        "path": "/@deepseek-ai/dsh/-/dsh-0.3.0-rc.5.tgz",
        "sha512": (
            "1219a52468a4bac7c076c93524d5cbeb1641e7a28be77e000580333c5017fbf8"
            "91a2226e5ab144d4e0ed229de0a1ab0e3022ba6d539285fd023611ef3b72bce6"
        ),
    }
}

# Packages never loaded by `dsh --profile headless` (desktop GUI, LibreOffice preview,
# voice ONNX, Windows CUA, inspector/liveshare) plus non-runtime source/debug artifacts.
_PRUNE_PACKAGES = frozenset(
    {
        "@deepseek-ai/libreoffice-kit-linux-x64-glibc",
        "@deepseek-ai/libreoffice-kit",
        "sherpa-onnx-linux-x64",
        "@deepseek-ai/dsh-cua-windows",
        "@deepseek-ai/dsh-experimental-inspector",
        "@deepseek-ai/dsh-experimental-liveshare",
        "@deepseek-ai/dsh-experimental-voice-input-bundle",
        "@deepseek-ai/dsh-read-aloud-bundle",
        "@deepseek-ai/dsh-office-frame-forwarding-bundle",
        "@deepseek-ai/dsh-experimental-forge-bundle",
        "@deepseek-ai/dsh-experimental-client-ui-forge",
        "@deepseek-ai/dsh-web-app",
    }
)
_PRUNE_EXTENSIONS = (
    ".map",
    ".d.ts",
    ".d.mts",
    ".d.cts",
    ".ts",
    ".tsx",
    ".pdb",
    ".exe",
    ".dll",
    ".dylib",
    ".md",
    ".markdown",
)
_BUNDLE_FORMAT_VERSION = 1


def archive_spec(version=DSH_VERSION):
    if not isinstance(version, str) or version not in ARCHIVES:
        raise ValueError(f"Unsupported DSH CLI version: {version}")
    return ARCHIVES[version]


def native_installation(version=DSH_VERSION):
    archive_spec(version)
    root = f"/opt/phai-dsh/{version}"
    return root, f"{root}/node", f"{root}/node_modules/@deepseek-ai/dsh/lib/bin.js"


def fallback_installation(version=DSH_VERSION):
    """Writable executable install path for read-only rootfs containers."""
    archive_spec(version)
    root = f"/tmp/phai-dsh/{version}"
    return root, f"{root}/node", f"{root}/node_modules/@deepseek-ai/dsh/lib/bin.js"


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


def prune_headless_node_modules(node_modules):
    """Strip non-headless UI/native bloat and non-runtime source/debug files in place.

    Keeps compiled JS directories intact (e.g. ``build/src/main.js``) so headless
    profile boot emits zero missing-module warnings while fitting inside a 512 MiB /tmp.
    """
    nm_root = Path(node_modules)
    bin_dir = nm_root / ".bin"
    if bin_dir.is_symlink():
        bin_dir.unlink()
    elif bin_dir.exists():
        shutil.rmtree(bin_dir)

    for entry in sorted(nm_root.iterdir()):
        if entry.name.startswith("@") and entry.is_dir():
            for sub in sorted(entry.iterdir()):
                pkg = f"{entry.name}/{sub.name}"
                if pkg in _PRUNE_PACKAGES or "dsh-client-ui-" in pkg:
                    shutil.rmtree(sub)
        elif entry.is_dir():
            if entry.name in _PRUNE_PACKAGES or "dsh-client-ui-" in entry.name:
                shutil.rmtree(entry)

    for dirpath, _dirnames, filenames in os.walk(nm_root):
        for fname in filenames:
            if fname.endswith(_PRUNE_EXTENSIONS):
                Path(dirpath, fname).unlink()


def ensure_dsh_bundle(cache_dir, *, version=DSH_VERSION, bundle_path=None, download_env=None):
    """Return a verified slim tarball containing node + headless @deepseek-ai/dsh."""
    spec = archive_spec(version)
    cache = Path(cache_dir).expanduser().resolve()
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"dsh-{version}"
    bundle_tgz = target / "dsh-bundle.tar.gz"
    with (cache / f"dsh-{version}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            marker = json.loads((target / "complete.json").read_text())
            if (
                bundle_tgz.is_file()
                and not bundle_tgz.is_symlink()
                and marker.get("bundle_format") == _BUNDLE_FORMAT_VERSION
                and marker["package_sha512"] == spec["sha512"]
                and marker["node_version"] == _NODE_VERSION
                and marker["bundle_sha256"] == _digest(bundle_tgz, "sha256")
            ):
                return bundle_tgz
        except (OSError, ValueError, KeyError, TypeError):
            pass
        env = host_bootstrap_env(download_env)
        override = bundle_path or env.get("PHAI_DSH_BUNDLE") or os.environ.get("PHAI_DSH_BUNDLE")
        if override:
            supplied = Path(override)
            if not supplied.is_file():
                raise ValueError(f"DSH bundle not found: {supplied}")
            return supplied
        node_dist = _ensure_node_tree(cache, env)
        with tempfile.TemporaryDirectory(prefix=".dsh-install-", dir=cache) as temporary:
            stage = Path(temporary)
            pkg_tgz = stage / "dsh.tgz"
            mirror = env.get("NPM_CONFIG_REGISTRY", "").rstrip("/")
            urls = [mirror + spec["path"]] if mirror else []
            if env.get("PHAI_DEPENDENCY_ORIGIN_FALLBACK") != "0":
                urls.append(_NPM_ORIGIN + spec["path"])
            if not urls:
                raise ValueError("No npm registry configured and origin fallback disabled")
            _download_file(urls, pkg_tgz, spec["sha512"], "sha512", env)
            bundle_root = stage / "bundle"
            bundle_root.mkdir()
            shutil.copy2(node_dist / "bin/node", bundle_root / "node")
            (bundle_root / "node").chmod(0o755)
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
                    "--ignore-scripts",
                    "--no-audit",
                    "--no-fund",
                    str(pkg_tgz),
                ],
                cwd=bundle_root,
                env=npm_env,
                check=True,
                capture_output=True,
            )
            prune_headless_node_modules(bundle_root / "node_modules")
            for extra in ("package.json", "package-lock.json"):
                (bundle_root / extra).unlink(missing_ok=True)
            bundle_root.chmod(0o755)
            ready = stage / "ready"
            ready.mkdir()
            out_tgz = ready / "dsh-bundle.tar.gz"
            with tarfile.open(out_tgz, "w:gz") as out:
                out.add(bundle_root, arcname=".")
            out_tgz.chmod(0o644)
            (ready / "complete.json").write_text(
                json.dumps(
                    {
                        "bundle_format": _BUNDLE_FORMAT_VERSION,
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
