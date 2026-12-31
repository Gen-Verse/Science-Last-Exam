"""Pinned Node + slim ZCode CLI bundles extracted from ZCode Desktop .deb on the worker."""

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from phai_zcode_runtime.host_env import host_bootstrap_env, require_host_binary
from phai_zcode_runtime.parameters import parameter_definitions

ZCODE_VERSION = parameter_definitions()["version"]["default"]
_NODE_VERSION = "24.22.3"
_NODE_URL = f"https://nodejs.org/dist/v{_NODE_VERSION}/node-v{_NODE_VERSION}-linux-x64.tar.xz"
_NODE_SHA256 = "4f2b175a6d53a5c617a80dba2676238a0688cef28c6da4eba35c7d844e66fcfb"

ARCHIVES = {
    "0.18.4": {
        "desktop_version": "4.2.1",
        "url": "https://cdn-zcode.z.ai/zcode/electron/releases/4.2.1/linux-x64/ZCode-4.2.1-linux-x64.deb",
        "deb_sha256": "0459ab8d321affa6df302b283997637c097a343a17ff8de9bdd8d0081e5fb087",
        "entry_member": "opt/ZCode/resources/glm/zcode.cjs",
        "entry_sha256": "9241ffb15cec3daeea518936fe6ce9d64fb9963b51b9c6c9f006a3773eeb0f31",
        "builtin_member": "opt/ZCode/resources/config/provider/zcode-builtin.json",
        "builtin_sha256": "a62f7b29069bf9911eff5c326ccbe603c1679f0be9358cb5cf9ad7cc8448326b",
    }
}
_BUNDLE_FORMAT_VERSION = 1


def archive_spec(version=ZCODE_VERSION):
    if not isinstance(version, str) or version not in ARCHIVES:
        raise ValueError(f"Unsupported ZCode CLI version: {version}")
    return ARCHIVES[version]


def native_installation(version=ZCODE_VERSION):
    archive_spec(version)
    root = f"/opt/phai-zcode/{version}"
    return root, f"{root}/node", f"{root}/zcode.cjs", f"{root}/zcode-builtin.json"


def fallback_installation(version=ZCODE_VERSION):
    """Writable executable install path for read-only rootfs containers."""
    archive_spec(version)
    root = f"/tmp/phai-zcode/{version}"
    return root, f"{root}/node", f"{root}/zcode.cjs", f"{root}/zcode-builtin.json"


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
    with (cache / f"node-dist-v{_NODE_VERSION}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            marker = json.loads((target / "complete.json").read_text())
            if (
                node_bin.is_file()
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


def extract_slim_zcode_from_deb(deb_path, dest_dir, *, version=ZCODE_VERSION, env=None):
    """Stream only zcode.cjs and zcode-builtin.json out of zcode.deb without unpacking Electron."""
    spec = archive_spec(version)
    require_host_binary("dpkg-deb", env or os.environ)
    targets = {
        spec["entry_member"]: ("zcode.cjs", spec["entry_sha256"], 0o755),
        spec["builtin_member"]: ("zcode-builtin.json", spec["builtin_sha256"], 0o644),
    }
    extracted = set()
    dest = Path(dest_dir)
    proc = subprocess.Popen(
        ["dpkg-deb", "--fsys-tarfile", str(deb_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert proc.stdout is not None
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|*") as archive:
            for member in archive:
                normalized = member.name.lstrip("./")
                if normalized not in targets or not member.isfile():
                    continue
                filename, expected_sha, mode = targets[normalized]
                out_path = dest / filename
                source = archive.extractfile(member)
                if source is None:
                    raise RuntimeError(f"Unable to read {normalized} from {deb_path}")
                with out_path.open("wb") as handle:
                    shutil.copyfileobj(source, handle)
                out_path.chmod(mode)
                actual_sha = _digest(out_path, "sha256")
                if actual_sha != expected_sha:
                    out_path.unlink(missing_ok=True)
                    raise ValueError(
                        f"ZCode {version} member {normalized} SHA-256 mismatch: "
                        f"expected {expected_sha}, got {actual_sha}"
                    )
                extracted.add(normalized)
    finally:
        proc.stdout.close()
        stderr = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
        if proc.stderr:
            proc.stderr.close()
        rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"dpkg-deb failed (exit {rc}): {stderr.strip()[:200]}")
    missing = set(targets) - extracted
    if missing:
        raise ValueError(f"ZCode .deb missing required runtime files: {sorted(missing)}")


def _locate_or_download_deb(cache, stage, spec, version, env):
    override = env.get("PHAI_ZCODE_DEB") or os.environ.get("PHAI_ZCODE_DEB")
    candidates = []
    if override:
        candidates.append(Path(override))
    candidates.extend(
        [
            cache / f"zcode-{version}.deb",
            cache / "zcode.deb",
        ]
    )
    for candidate in candidates:
        resolved = candidate.expanduser()
        if resolved.is_file():
            digest = _digest(resolved, "sha256")
            if digest != spec["deb_sha256"]:
                raise ValueError(
                    f"ZCode {version} .deb SHA-256 mismatch at {resolved}: "
                    f"expected {spec['deb_sha256']}, got {digest}"
                )
            return resolved
    if env.get("PHAI_DEPENDENCY_ORIGIN_FALLBACK") == "0":
        raise RuntimeError(
            f"Pinned ZCode {version} .deb not found locally and origin fallback is disabled; "
            f"stage SHA-256 {spec['deb_sha256']} at {cache / f'zcode-{version}.deb'} "
            "or set PHAI_ZCODE_DEB"
        )
    target = stage / f"zcode-{version}.deb"
    _download_file([spec["url"]], target, spec["deb_sha256"], "sha256", env)
    return target


def ensure_zcode_bundle(cache_dir, *, version=ZCODE_VERSION, bundle_path=None, download_env=None):
    """Return a verified slim tarball containing node + zcode.cjs + zcode-builtin.json."""
    spec = archive_spec(version)
    cache = Path(cache_dir).expanduser().resolve()
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"zcode-{version}"
    bundle_tgz = target / "zcode-bundle.tar.gz"
    with (cache / f"zcode-{version}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            marker = json.loads((target / "complete.json").read_text())
            if (
                bundle_tgz.is_file()
                and not bundle_tgz.is_symlink()
                and marker.get("bundle_format") == _BUNDLE_FORMAT_VERSION
                and marker["deb_sha256"] == spec["deb_sha256"]
                and marker["entry_sha256"] == spec["entry_sha256"]
                and marker["builtin_sha256"] == spec["builtin_sha256"]
                and marker["node_version"] == _NODE_VERSION
                and marker["bundle_sha256"] == _digest(bundle_tgz, "sha256")
            ):
                return bundle_tgz
        except (OSError, ValueError, KeyError, TypeError):
            pass
        env = host_bootstrap_env(download_env)
        override = (
            bundle_path or env.get("PHAI_ZCODE_BUNDLE") or os.environ.get("PHAI_ZCODE_BUNDLE")
        )
        if override:
            supplied = Path(override)
            if not supplied.is_file():
                raise ValueError(f"ZCode bundle not found: {supplied}")
            return supplied
        node_dist = _ensure_node_tree(cache, env)
        with tempfile.TemporaryDirectory(prefix=".zcode-install-", dir=cache) as temporary:
            stage = Path(temporary)
            deb_file = _locate_or_download_deb(cache, stage, spec, version, env)
            bundle_root = stage / "bundle"
            bundle_root.mkdir()
            shutil.copy2(node_dist / "bin/node", bundle_root / "node")
            (bundle_root / "node").chmod(0o755)
            extract_slim_zcode_from_deb(deb_file, bundle_root, version=version, env=env)
            bundle_root.chmod(0o755)
            ready = stage / "ready"
            ready.mkdir()
            out_tgz = ready / "zcode-bundle.tar.gz"
            with tarfile.open(out_tgz, "w:gz") as out:
                out.add(bundle_root, arcname=".")
            out_tgz.chmod(0o644)
            (ready / "complete.json").write_text(
                json.dumps(
                    {
                        "bundle_format": _BUNDLE_FORMAT_VERSION,
                        "deb_sha256": spec["deb_sha256"],
                        "entry_sha256": spec["entry_sha256"],
                        "builtin_sha256": spec["builtin_sha256"],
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
