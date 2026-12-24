import re
from enum import StrEnum
from pathlib import Path

MODEL_ROLE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


class RunState(StrEnum):
    """Lifecycle state of a Run as stored in the ``runs.state`` column."""

    QUEUED = "queued"  # Admitted and connection stored; waiting for /ready.
    PREPARING = "preparing"  # Replicating inputs and discovering tasks.
    RUNNING = "running"  # At least one execution allocation was submitted.
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL = frozenset({RunState.SUCCESS, RunState.FAILED, RunState.CANCELLED})


def input_dir(root, digest: str) -> Path:
    """Content-addressed input snapshot under a platform or node root."""
    path = Path(root) / "inputs" / digest
    # Resolve the snapshot link once so readers can use relative_to on children.
    return path.resolve() if path.is_symlink() else path
