"""Deterministic local input manifests."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from phai_eval.contracts.base.file_signature import FileSignature

# The explicitly selected root defines the payload. Models/checkpoints and
# .pt/.pth/.safetensors files can be task data or verifier/oracle assets, not
# GPU inference deployment weights. Keep them on client and replica validation.
EXCLUDED = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    # Local tool caches: running ruff or pytest inside a package must not change its digest.
    ".ruff_cache",
    ".pytest_cache",
    ".mypy_cache",
    ".ssh",
    ".aws",
    ".azure",
    ".config",
    "node_modules",
}
SECRET_NAMES = {
    ".env",
    "credentials",
    "credentials.json",
    "id_rsa",
    "id_ed25519",
    ".netrc",
    ".pypirc",
    "token",
    "secrets.toml",
}
MAX_BYTES = 100 * 1024**3
MAX_FILES = 500000


def excluded(path: Path) -> bool:
    """Whether a path is left out of snapshots (VCS/cache dirs, secrets, keys)."""
    return (
        any(part in EXCLUDED for part in path.parts)
        or path.name in SECRET_NAMES
        or path.name.startswith(".env.")
        or path.suffix.lower() in {".pem", ".key", ".p12", ".pfx"}
    )


def sha256(path: Path) -> str:
    """Streaming SHA-256 of one file."""
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def manifest_digest(manifest: dict) -> str:
    """Content digest of a manifest; this is the snapshot's identity."""
    return hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class TreeScan:
    root: Path
    manifest: dict
    hashes: dict[tuple[int, ...], tuple[FileSignature, str]]
    excluded_paths: list[str]
    unique_bytes: int
    hash_file: Callable[[Path], str] = field(default=sha256, repr=False, compare=False)

    def verify(self) -> None:
        # Re-enumerate even on a cache hit: signatures alone miss additions and removals.
        current = scan_tree(self.root, known_hashes=self.hashes, hash_file=self.hash_file)
        if current.manifest != self.manifest:
            raise ValueError("input changed during snapshot")


def scan_tree(
    path: str | Path,
    *,
    skip_roots: set[tuple[str, ...]] | frozenset[tuple[str, ...]] = frozenset(),
    known_hashes: dict | None = None,
    hash_file: Callable[[Path], str] | None = None,
    max_files: int | None = None,
    max_bytes: int | None = None,
) -> TreeScan:
    """Hash the selected input tree, optionally pruning ``skip_roots`` subtrees."""
    root = Path(path).resolve()
    if not root.is_dir():
        raise ValueError("input must be a directory")
    max_files = MAX_FILES if max_files is None else max_files
    max_bytes = MAX_BYTES if max_bytes is None else max_bytes
    hash_file = sha256 if hash_file is None else hash_file
    exclusions = []
    skipped = frozenset(skip_roots) if skip_roots else frozenset()
    if () in skipped:
        return TreeScan(root, {"schema_version": 1, "files": []}, {}, [], 0, hash_file)
    files = []
    total = 0
    hashes = dict(known_hashes) if known_hashes else {}
    unique = set()
    for parent, dirs, names in os.walk(root, followlinks=False):
        parent = Path(parent)
        for name in list(dirs):
            relative = (parent / name).relative_to(root)
            if excluded(relative):
                exclusions.append(relative.as_posix() + "/")
                dirs.remove(name)
            elif (parent / name).is_symlink():
                raise ValueError(
                    f"{root}: symlinked directory is not supported in a snapshot: "
                    f"{relative} -> {os.readlink(parent / name)}; copy its target or remove it"
                )
            elif skipped and relative.parts in skipped:
                dirs.remove(name)
        for name in sorted(names):
            source = parent / name
            relative = source.relative_to(root)
            if excluded(relative):
                exclusions.append(relative.as_posix())
                continue
            info = source.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(
                    f"{root}: symlinked file is not supported in a snapshot: "
                    f"{relative} -> {os.readlink(source)}; only regular files are supported"
                )
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"only regular files are supported: {relative}")
            signature = FileSignature.from_stat(info)
            cached = hashes.get(signature.values)
            if cached is not None and cached[0].matches(signature):
                content = cached[1]
            else:
                content = hash_file(source)
                hashes[signature.values] = (signature, content)
            if content not in unique:
                total += info.st_size
                unique.add(content)
            if total > max_bytes or len(files) >= max_files:
                size = sum(entry["size"] for entry in files) + info.st_size
                raise ValueError(
                    f"{root}: snapshot has {len(files) + 1} files / {size / 1024**3:.2f} GiB; "
                    f"limits are {max_files} files / {max_bytes / 1024**3:.2f} GiB unique bytes"
                )
            files.append(
                {
                    "path": relative.as_posix(),
                    "size": info.st_size,
                    "sha256": content,
                    "mode": 0o755 if info.st_mode & 0o111 else 0o644,
                }
            )
    files.sort(key=lambda f: f["path"])
    return TreeScan(
        root, {"schema_version": 1, "files": files}, hashes, exclusions, total, hash_file
    )


def tree_manifest(
    path: str | Path,
    *,
    skip_roots: set[tuple[str, ...]] | frozenset[tuple[str, ...]] = frozenset(),
) -> dict:
    """Hash the selected input tree without creating an archive."""
    return scan_tree(path, skip_roots=skip_roots).manifest
