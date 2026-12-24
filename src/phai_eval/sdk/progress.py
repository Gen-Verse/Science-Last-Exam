"""Coalesce native progress projections while keeping task evidence independent."""

import asyncio
import math
import time

from phai_eval.sdk.atomic import atomic_json


def terminal_result(row, document, *, progress=False):
    """Observed v2 samples do not prove their enclosing task has finished."""
    if document.get("result_schema_version") != 2 or not progress:
        return True
    status = row.get("status", document.get("task_statuses", {}).get(row["task_id"]))
    return status in {"scored", "infra_error", "scorer_error"}


class ProgressWriter:
    """Publish start/end snapshots and at most one intermediate snapshot per interval.

    Use ``async with`` for a timer that flushes even while tasks await I/O. In
    synchronous runners, ``changed()`` checks the deadline at each transition.
    The builder and changes must run on the owning thread/event loop. Exit only
    after task producers have stopped, so the final snapshot cannot become stale.
    """

    def __init__(self, path, build, *, interval=10.0):
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("progress interval must be positive and finite")
        self.path, self.build, self.interval = path, build, interval
        self.dirty = False
        self.deadline = None
        self.flusher = None

    def _write(self):
        atomic_json(self.path, self.build())
        self.dirty = False
        self.deadline = time.monotonic() + self.interval

    def changed(self):
        self.dirty = True
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self._write()

    def __enter__(self):
        if self.deadline is None:
            self._write()
        return self

    def __exit__(self, *exc):
        self._write()
        self.deadline = None

    async def _flush(self):
        while True:
            await asyncio.sleep(max(0, self.deadline - time.monotonic()))
            if time.monotonic() < self.deadline:
                continue
            if self.dirty:
                self._write()
            else:
                # An idle projection needs no writes and no busy polling.
                self.deadline = time.monotonic() + self.interval

    async def __aenter__(self):
        self.__enter__()
        self.flusher = asyncio.create_task(self._flush())
        return self

    async def __aexit__(self, *exc):
        self.flusher.cancel()
        try:
            await self.flusher
        except asyncio.CancelledError:
            pass
        finally:
            self.__exit__(*exc)
