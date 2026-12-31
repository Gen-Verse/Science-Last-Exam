"""Deterministic local input manifests."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path

from phai_eval.contracts.base.file_signature import FileSignature

try:
    from hashlib import file_digest
except ImportError:  # Python 3.10
    file_digest = None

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
    with path.open("rb") as stream:
        if file_digest is not None:
            return file_digest(stream, "sha256").hexdigest()
        h = hashlib.sha256()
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


def _entries(root, skipped, exclusions):
    stack = [(root, Path())]
    while stack:
        parent, prefix = stack.pop()
        children, names = [], []
        with os.scandir(parent) as entries:
            for entry in entries:
                if not entry.is_dir():
                    names.append(entry.name)
                    continue
                relative = prefix / entry.name
                if excluded(relative):
                    exclusions.append(relative.as_posix() + "/")
                elif entry.is_symlink():
                    raise ValueError(
                        f"{root}: symlinked directory is not supported in a snapshot: "
                        f"{relative} -> {os.readlink(entry.path)}; copy its target or remove it"
                    )
                elif relative.parts not in skipped:
                    children.append((Path(entry.path), relative))
        stack.extend(reversed(children))
        for name in sorted(names):
            relative = prefix / name
            if excluded(relative):
                exclusions.append(relative.as_posix())
                continue
            source = parent / name
            info = source.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(
                    f"{root}: symlinked file is not supported in a snapshot: "
                    f"{relative} -> {os.readlink(source)}; only regular files are supported"
                )
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"only regular files are supported: {relative}")
            yield source, relative.as_posix(), info


@dataclass
class _Hash:
    path: Path
    size: int
    content: str = ""


def _hash_pending(pending):
    if not pending:
        return
    if len(pending) == 1:
        pending[0].content = sha256(pending[0].path)
        return
    pending.sort(key=lambda job: -job.size)
    workers = min(16, max(4, os.cpu_count() or 4))

    # Give large files their own worker first. Batch the tail to avoid a Future per file.
    def batch(items):
        for item in items:
            item.content = sha256(item.path)

    first = min(workers, len(pending))
    batches = [[item] for item in pending[:first]]
    batches.extend(pending[i : i + 32] for i in range(first, len(pending), 32))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for _ in pool.map(batch, batches):
            pass


def _window(entries, hashes, hash_file, count, budget):
    rows, pending, observed = [], [], {}
    error = None
    try:
        for source, relative, info in islice(entries, min(count, 65536)):
            signature = FileSignature.from_stat(info)
            key = signature.values
            cached = hashes.get(key)
            prior = observed.get(key)
            if prior is not None and prior[0].matches(signature):
                job = prior[1]
            elif prior is None and cached is not None and cached[0].matches(signature):
                job = _Hash(source, info.st_size, cached[1])
            else:
                job = _Hash(source, info.st_size)
                observed[key] = signature, job
                if hash_file is sha256:
                    pending.append(job)
                else:
                    # Custom callbacks may change the next entry before its lstat.
                    job.content = hash_file(source)
                budget -= info.st_size
            rows.append((relative, info, job))
            if budget < 0:
                break
    except (OSError, ValueError) as exc:
        # A preceding record can already have exceeded a logical or distinct-byte limit.
        error = exc
    _hash_pending(pending)
    for signature, job in observed.values():
        hashes[signature.values] = signature, job.content
    yield from rows
    if error is not None:
        raise error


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
    entries = _entries(root, skipped, exclusions)
    logical = 0
    while True:
        start = len(files)
        for relative, info, job in _window(
            entries, hashes, hash_file, max_files - start + 1, max_bytes - total
        ):
            logical += info.st_size
            if job.content not in unique:
                total += info.st_size
                unique.add(job.content)
            if total > max_bytes or len(files) >= max_files:
                raise ValueError(
                    f"{root}: snapshot has {len(files) + 1} files / {logical / 1024**3:.2f} GiB; "
                    f"limits are {max_files} files / {max_bytes / 1024**3:.2f} GiB unique bytes"
                )
            files.append(
                {
                    "path": relative,
                    "size": info.st_size,
                    "sha256": job.content,
                    "mode": 0o755 if info.st_mode & 0o111 else 0o644,
                }
            )
        if len(files) == start:
            break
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
