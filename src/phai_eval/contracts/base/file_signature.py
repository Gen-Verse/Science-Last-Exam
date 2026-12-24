"""Stat identities are reusable only outside the filesystem timestamp race window."""

from dataclasses import dataclass
from os import stat_result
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
