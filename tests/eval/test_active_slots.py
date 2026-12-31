"""Fail-closed tail-draining slot accounting in ``phai_eval.contracts.base.layout``."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import MappingProxyType

import pytest

from phai_eval.contracts.base.layout import TERMINAL_TASK_STAGES, RunState, active_slots


def test_terminal_task_stages_contract():
    assert isinstance(TERMINAL_TASK_STAGES, frozenset)
    assert TERMINAL_TASK_STAGES == frozenset({"success", "failed", "not_attempted", "unknown"})


def test_stdlib_isolated_import():
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-I",
            "-S",
            "-c",
            """
import sys
sys.path.insert(0, "src")
from phai_eval.contracts.base.layout import TERMINAL_TASK_STAGES, active_slots

assert TERMINAL_TASK_STAGES == frozenset({"success", "failed", "not_attempted", "unknown"})
assert (
    active_slots(
        "running",
        4,
        task_stages={"a": "execute", "b": "success"},
        configured_tasks=["a", "b"],
    )
    == 1
)
forbidden = ("phai_relay", "pydantic")
assert not any(name.startswith(forbidden) for name in sys.modules)
""",
        ],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
    )


@pytest.mark.parametrize("bad_parallel", [0, -1, -5, True, False, 1.0, 2.5, "4", None])
def test_invalid_parallel_trials_raises_value_error(bad_parallel):
    with pytest.raises(ValueError, match="parallel_trials"):
        active_slots(RunState.RUNNING, bad_parallel)


@pytest.mark.parametrize(
    "state",
    [
        RunState.SUCCESS,
        RunState.FAILED,
        RunState.CANCELLED,
        "success",
        "failed",
        "cancelled",
    ],
)
def test_terminal_state_releases_slots_only_when_cleanup_confirmed(state):
    assert active_slots(state, 4, cleanup_confirmed=True) == 0
    assert active_slots(state, 4, cleanup_confirmed=False) == 4
    assert active_slots(state, 4) == 4
    # Strict bool check: truthy non-bool values must fail closed.
    for truthy in (1, "confirmed", "yes"):
        assert active_slots(state, 4, cleanup_confirmed=truthy) == 4


@pytest.mark.parametrize(
    "state",
    [RunState.QUEUED, "queued", RunState.PREPARING, "preparing", "unknown", "", None],
)
def test_non_running_states_fail_closed(state):
    stages = {"t1": "success", "t2": "success"}
    assert active_slots(state, 4, task_stages=stages, configured_tasks=["t1", "t2"]) == 4
    assert active_slots(state, 4, task_stages=stages, total=2, cleanup_confirmed=True) == 4


def test_running_ignores_cleanup_confirmed_and_drains_tail():
    tasks = ["t1", "t2", "t3", "t4", "t5"]
    full_active = {
        "t1": "waiting",
        "t2": "waiting_build",
        "t3": "waiting_execution",
        "t4": "build",
        "t5": "execute",
    }
    assert (
        active_slots(
            RunState.RUNNING,
            3,
            task_stages=full_active,
            configured_tasks=tasks,
            cleanup_confirmed=True,
        )
        == 3
    )
    three_remaining = {
        "t1": "success",
        "t2": "failed",
        "t3": "execute",
        "t4": "build",
        "t5": "waiting_execution",
    }
    assert active_slots("running", 3, task_stages=three_remaining, configured_tasks=tasks) == 3

    two_remaining = {
        "t1": "success",
        "t2": "failed",
        "t3": "not_attempted",
        "t4": "execute",
        "t5": "waiting_execution",
    }
    assert (
        active_slots(
            RunState.RUNNING,
            3,
            task_stages=MappingProxyType(two_remaining),
            configured_tasks=tuple(tasks),
        )
        == 2
    )

    one_remaining = {
        "t1": "success",
        "t2": "failed",
        "t3": "not_attempted",
        "t4": "unknown",
        "t5": "execute",
    }
    assert active_slots("running", 3, task_stages=one_remaining, configured_tasks=tasks) == 1

    all_terminal = {
        "t1": "success",
        "t2": "failed",
        "t3": "not_attempted",
        "t4": "unknown",
        "t5": "success",
    }
    assert active_slots("running", 3, task_stages=all_terminal, configured_tasks=tasks) == 0

    unfamiliar_stage = {**all_terminal, "t5": "retrying"}
    assert active_slots("running", 3, task_stages=unfamiliar_stage, configured_tasks=tasks) == 1


@pytest.mark.parametrize("unhashable", [["bad"], {"stage": "execute"}, {"execute"}])
def test_unhashable_stage_values_fail_closed_as_active(unhashable):
    assert (
        active_slots(
            RunState.RUNNING,
            4,
            task_stages={"t1": unhashable, "t2": "success"},
            configured_tasks=["t1", "t2"],
        )
        == 1
    )


def test_samples_per_task_gt_one_and_none_default():
    stages = {
        "t1#1": "success",
        "t1#2": "failed",
        "t1#3": "not_attempted",
        "t2#1": "unknown",
        "t2#2": "execute",
        "t2#3": "waiting_execution",
    }
    assert (
        active_slots(
            RunState.RUNNING,
            4,
            task_stages=stages,
            configured_tasks=["t1", "t2"],
            samples_per_task=3,
        )
        == 2
    )
    # Missing or extra entries fail closed.
    incomplete = dict(list(stages.items())[:-1])
    assert (
        active_slots(
            RunState.RUNNING,
            4,
            task_stages=incomplete,
            configured_tasks=["t1", "t2"],
            samples_per_task=3,
        )
        == 4
    )
    extra = {**stages, "t3#1": "success"}
    assert (
        active_slots(
            RunState.RUNNING,
            4,
            task_stages=extra,
            configured_tasks=["t1", "t2"],
            samples_per_task=3,
        )
        == 4
    )
    # None defaults to 1 sample per task.
    assert (
        active_slots(
            RunState.RUNNING,
            4,
            task_stages={"t1": "success", "t2": "execute"},
            configured_tasks=["t1", "t2"],
            samples_per_task=None,
        )
        == 1
    )


def test_total_fallback_when_configured_tasks_omitted():
    stages = {
        "t1": "success",
        "t2": "failed",
        "t3": "execute",
        "t4": "waiting_execution",
    }
    assert active_slots(RunState.RUNNING, 3, task_stages=stages, total=4) == 2
    assert active_slots(RunState.RUNNING, 3, task_stages=stages, total=5) == 3
    assert active_slots(RunState.RUNNING, 3, task_stages=stages, total=3) == 3


@pytest.mark.parametrize("bad_stages", [None, {}, [], "running", 42])
def test_fail_closed_on_missing_or_malformed_task_stages(bad_stages):
    assert (
        active_slots(
            RunState.RUNNING,
            4,
            task_stages=bad_stages,
            configured_tasks=["t1"],
            total=1,
        )
        == 4
    )


@pytest.mark.parametrize("bad_tasks", [[], (), "t1", b"t1", 123, {"t1": 1}])
def test_fail_closed_on_malformed_or_empty_configured_tasks(bad_tasks):
    assert (
        active_slots(
            RunState.RUNNING,
            4,
            task_stages={"t1": "success"},
            configured_tasks=bad_tasks,
            total=1,
        )
        == 4
    )


@pytest.mark.parametrize("bad_samples", [0, -1, True, False, 1.5, "2"])
def test_fail_closed_on_invalid_samples_per_task(bad_samples):
    assert (
        active_slots(
            RunState.RUNNING,
            4,
            task_stages={"t1": "success"},
            configured_tasks=["t1"],
            samples_per_task=bad_samples,
        )
        == 4
    )


@pytest.mark.parametrize("bad_total", [None, 0, -2, True, False, 4.0, "4"])
def test_fail_closed_on_invalid_total(bad_total):
    assert (
        active_slots(
            RunState.RUNNING,
            4,
            task_stages={"t1": "success"},
            total=bad_total,
        )
        == 4
    )
