import re
from collections.abc import Mapping, Sequence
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
TERMINAL_TASK_STAGES = frozenset({"success", "failed", "not_attempted", "unknown"})


def active_slots(
    state: str | RunState | None,
    parallel_trials: int,
    *,
    task_stages: Mapping[str, object] | None = None,
    configured_tasks: Sequence[object] | None = None,
    samples_per_task: int | None = 1,
    total: int | None = None,
    cleanup_confirmed: bool = False,
) -> int:
    """Effective active trial slots for a Run; fails closed to ``parallel_trials``.

    Terminal states return ``0`` only when ``cleanup_confirmed is True`` (otherwise
    failing closed to ``parallel_trials``). While ``state`` is ``"running"`` and
    ``task_stages`` covers the full expected trial count, returns
    ``min(parallel_trials, remaining)`` (reaching ``0`` once every expected task is in
    ``TERMINAL_TASK_STAGES``). Raises ``ValueError`` if ``parallel_trials`` is not a
    positive ``int``.
    """
    if type(parallel_trials) is not int or parallel_trials <= 0:
        raise ValueError("parallel_trials must be a positive integer")
    if state in TERMINAL and cleanup_confirmed is True:
        return 0
    if state != RunState.RUNNING or not isinstance(task_stages, Mapping) or not task_stages:
        return parallel_trials
    if configured_tasks is not None:
        if (
            isinstance(configured_tasks, (str, bytes))
            or not isinstance(configured_tasks, Sequence)
            or not configured_tasks
        ):
            return parallel_trials
        samples = 1 if samples_per_task is None else samples_per_task
        if type(samples) is not int or samples <= 0:
            return parallel_trials
        expected = len(configured_tasks) * samples
    else:
        if type(total) is not int or total <= 0:
            return parallel_trials
        expected = total
    if len(task_stages) != expected:
        return parallel_trials
    remaining = sum(
        1
        for stage in task_stages.values()
        if not (isinstance(stage, str) and stage in TERMINAL_TASK_STAGES)
    )
    return min(parallel_trials, remaining)


def input_dir(root, digest: str) -> Path:
    """Content-addressed input snapshot under a platform or node root."""
    path = Path(root) / "inputs" / digest
    # Resolve the snapshot link once so readers can use relative_to on children.
    return path.resolve() if path.is_symlink() else path
