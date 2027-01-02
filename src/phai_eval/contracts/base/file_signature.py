"""Stat identities are reusable only outside the filesystem timestamp race window."""

from dataclasses import dataclass
from functools import lru_cache, wraps
from os import stat_result
from pathlib import Path
from stat import S_ISREG
from threading import Lock
from time import time_ns

RACY_MARGIN_NS = 1_000_000_000


@dataclass(frozen=True)
class FileSignature:
    values: tuple[int, int, int, int, int]
    taken_ns: int | None

    @classmethod
    def from_stat(cls, info: stat_result) -> "FileSignature":
        return cls(
            (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns),
            time_ns(),
        )

    @property
    def trustworthy(self) -> bool:
        # Missing times belong to old records. Future file timestamps and clocks
        # coarser than Python's clock must also stay outside the cache.
        return type(self.taken_ns) is int and self.taken_ns - max(self.values[3:]) > RACY_MARGIN_NS

    def matches(self, current: "FileSignature") -> bool:
        """Whether this observation can stand in for reading the current bytes."""
        return (
            self.trustworthy and self.taken_ns <= current.taken_ns and self.values == current.values
        )


@lru_cache(maxsize=512)
def declaration_path(root, name):
    """Reuse lexical paths only. Resolving a symlink must always see its current target."""
    return Path(root) / name


def copy_declaration(value):
    """TOML and JSON trees have only two mutable types and no cycles."""
    if isinstance(value, dict):
        return {key: copy_declaration(item) for key, item in value.items()}
    if isinstance(value, list):
        return [copy_declaration(item) for item in value]
    return value


def _observe(path):
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not S_ISREG(info.st_mode):
        return None
    signature = FileSignature.from_stat(info)
    # New files can change twice in one timestamp tick. Share parsing only
    # after comparing actual bytes until both timestamps are trustworthy.
    if not signature.trustworthy:
        return signature.values, path.read_bytes()
    return signature


def _matches(saved, current):
    if isinstance(saved, FileSignature):
        return isinstance(current, FileSignature) and saved.matches(current)
    return saved == current


class _FileEntry:
    def __init__(self):
        self.lock = Lock()
        self.signatures = None
        self.value = None


def cached_file(load):
    """Memoize a private, read-only declaration per path and optional sibling files.

    Public readers must copy mutable data before exposing it. Hold only the
    per-entry lock across I/O and parsing, including on concurrent cold misses.
    """

    @lru_cache(maxsize=128)
    def entry(paths):
        return _FileEntry()

    lookup = Lock()

    @wraps(load)
    def read(*paths):
        with lookup:
            slot = entry(paths)
        with slot.lock:
            before = tuple(map(_observe, paths))
            if slot.signatures is not None:
                for old, new in zip(slot.signatures, before, strict=True):
                    if not _matches(old, new):
                        break
                else:
                    return slot.value
            value = load(*paths)
            # Never publish a parse across a dependency change.
            if all(_matches(old, _observe(p)) for old, p in zip(before, paths, strict=True)):
                slot.signatures = before
                slot.value = value
            return value

    return read
