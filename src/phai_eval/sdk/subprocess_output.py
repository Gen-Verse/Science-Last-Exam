"""Concurrent subprocess drainage; only redacted bytes receive filesystem paths."""

from __future__ import annotations

from functools import partial
from inspect import isawaitable
from threading import Thread

from phai_eval.sdk.redaction import BLOCK_SIZE, OutputRedactor


class LiveOutput:
    """An unbuffered public sink with a bounded, private redactor suffix.

    SIGKILL preserves completed writes, not bytes still in the pipe or between
    read and write. ``capture`` supports APIs returning original stdout; those
    necessarily consume memory proportional to their returned strings.
    With ``output_limit``, raw/public tails stay bounded in memory and the
    public tail is written once when the stream closes.
    """

    def __init__(self, path, secrets, capture=None, on_output=None, output_limit=None):
        self.path = path
        self.redactor = OutputRedactor(secrets)
        self.capture = capture
        self.on_output = on_output
        self.output_limit = output_limit
        self.tail = bytearray()

    def write(self, target, block, *, final=False):
        if self.capture is not None:
            self.capture.extend(block)
            if self.output_limit is not None:
                del self.capture[: -self.output_limit]
        public = self.redactor.feed(block, final=final)
        if self.output_limit is not None:
            self.tail.extend(public)
            del self.tail[: -self.output_limit]
        else:
            self.persist(target, public)
        if public and self.on_output:
            return self.on_output(public)
        return None

    @staticmethod
    def persist(target, data):
        view = memoryview(data)
        while view:
            written = target.write(view)
            if not written:
                raise OSError("subprocess log write made no progress")
            view = view[written:]

    def flush(self, target):
        if self.output_limit is not None:
            self.persist(target, self.tail)
            self.tail.clear()

    def collect(self, reader):
        with self.path.open("wb", buffering=0) as target:
            try:
                while block := reader.read(BLOCK_SIZE):
                    self.write(target, block)
                self.write(target, b"", final=True)
            finally:
                self.flush(target)

    async def collect_async(self, reader, stop, *, block_size=BLOCK_SIZE):
        """Drain a pipe, awaiting optional async consumers after durable writes."""
        import asyncio

        try:
            with self.path.open("wb", buffering=0) as target:
                try:
                    while block := await reader.read(block_size):
                        result = self.write(target, block)
                        if isawaitable(result):
                            await result
                    result = self.write(target, b"", final=True)
                    if isawaitable(result):
                        await result
                finally:
                    self.flush(target)
        except (Exception, asyncio.CancelledError):  # stop producer, drain, then propagate
            stop()
            # A failed sink cannot publish more bytes. Still drain its pipe:
            # a paused asyncio transport otherwise prevents even wait() after
            # SIGKILL from completing. The other sink continues publishing.
            while await reader.read(BLOCK_SIZE):
                pass
            raise


class OutputThreads:
    """Drain both sync pipes even while the caller waits for the child leader."""

    def __init__(self, process, paths, secrets, stop, on_output=None, output_limit=None):
        self.stdout = bytearray()
        self.errors = []
        self.threads = []
        for reader, path, capture, stream in zip(
            (process.stdout, process.stderr),
            paths,
            (self.stdout, None),
            ("stdout", "stderr"),
            strict=True,
        ):
            callback = partial(on_output, stream=stream) if on_output else None
            sink = LiveOutput(path, secrets, capture, callback, output_limit)
            thread = Thread(target=self._collect, args=(sink, reader, stop), daemon=True)
            self.threads.append(thread)
            thread.start()

    def _collect(self, sink, reader, stop):
        try:
            with reader:
                sink.collect(reader)
        except BaseException as exc:  # noqa: BLE001 - propagate reader failure to caller
            self.errors.append(exc)
            stop()

    def join(self):
        for thread in self.threads:
            thread.join()
        if self.errors:
            raise self.errors[0]


async def _leader_exit(process):
    import asyncio

    # asyncio Process.wait() can wait for pipe EOF after leader exit. A
    # descendant may hold those pipes until group cleanup, so observe the
    # child watcher's returncode independently of the pipe transports.
    while process.returncode is None:
        await asyncio.sleep(0.01)
    return process.returncode


async def wait_for_output(process, readers):
    """Notice leader exit or reader failure without waiting for descendant EOF."""
    import asyncio

    leader = asyncio.create_task(_leader_exit(process))
    pending = {leader, *readers}
    try:
        while leader in pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        return process.returncode
    finally:
        leader.cancel()
        await asyncio.gather(leader, return_exceptions=True)


async def finish_readers(readers):
    """Wait for both pipes, including when one sink failed, before propagating."""
    import asyncio

    results = await asyncio.gather(*readers, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
