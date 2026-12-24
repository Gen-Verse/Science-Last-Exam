"""Capture individual HTTP attempts underneath model SDK retries.

A streamed response is observed, never buffered: the SDK receives each chunk as
it arrives from the network. Reading the whole body here before returning the
response would hide the arrival of the first token (TTFT would become the time
to the *last* chunk) and would move every chunk's wait out of the caller's own
``asyncio.timeout``, which is where the stream's wall-clock deadline lives.
The recorded exchange is therefore finalized when the stream closes, after this
transport has already returned.

Assembly is evidence: a chunk the assembler cannot fold stops the recording for
that call and never interrupts the bytes the SDK is reading.
"""

import json

import httpx

from phai_eval.sdk.chat_sse import MAX_STREAM_EVENTS, ChatCompletionAssembler
from phai_eval.sdk.exchanges import current_recorder


def _streamed(response):
    return "text/event-stream" in response.headers.get("content-type", "").lower()


class _Recording:
    """Fold a streamed body into one recorded call, absorbing its own failures."""

    def __init__(self, recorder, call):
        self._recorder, self._call = recorder, call
        call.stream = True
        self._assembler = ChatCompletionAssembler(
            on_first_token=call.first_token, max_events=MAX_STREAM_EVENTS
        )

    def feed(self, chunk):
        if self._assembler is None:
            return
        try:
            self._assembler.feed(chunk)
        except Exception:  # noqa: BLE001 - recording cannot interrupt forwarding
            self._assembler = None

    def failed(self, exc):
        self._recorder.finish(self._call, error=exc)

    def publish(self):
        try:
            self._call.response = None if self._assembler is None else self._assembler.finish()
        except Exception as exc:  # noqa: BLE001 - an unfinished stream is recorded as one
            self._recorder.finish(self._call, error=exc)
            return
        self._recorder.finish(self._call)


class _RecordingAsyncStream(httpx.AsyncByteStream):
    """Pass chunks straight through, folding a copy into the recorded response."""

    def __init__(self, stream, recorder, call):
        self._stream = stream
        self._recording = _Recording(recorder, call)

    async def __aiter__(self):
        try:
            async for chunk in self._stream:
                self._recording.feed(chunk)
                yield chunk
        except BaseException as exc:
            self._recording.failed(exc)
            raise

    async def aclose(self):
        try:
            self._recording.publish()
        finally:
            await self._stream.aclose()


class _RecordingSyncStream(httpx.SyncByteStream):
    def __init__(self, stream, recorder, call):
        self._stream = stream
        self._recording = _Recording(recorder, call)

    def __iter__(self):
        try:
            for chunk in self._stream:
                self._recording.feed(chunk)
                yield chunk
        except BaseException as exc:
            self._recording.failed(exc)
            raise

    def close(self):
        try:
            self._recording.publish()
        finally:
            self._stream.close()


class RecordingTransport(httpx.AsyncBaseTransport):
    def __init__(self, transport):
        self.transport = transport

    async def handle_async_request(self, request):
        recorder = current_recorder()
        if recorder is None:
            return await self.transport.handle_async_request(request)
        call = recorder.begin(json.loads(await request.aread()))
        try:
            response = await self.transport.handle_async_request(request)
        except BaseException as exc:
            recorder.finish(call, error=exc)
            raise
        if _streamed(response):
            response.stream = _RecordingAsyncStream(response.stream, recorder, call)
            return response
        try:
            await response.aread()
            call.response = response.json()
        except json.JSONDecodeError as exc:
            # Let the SDK classify non-JSON provider responses and retry them.
            recorder.finish(call, error=exc)
            return response
        except BaseException as exc:
            recorder.finish(call, error=exc)
            await response.aclose()
            raise
        recorder.finish(call)
        return response

    async def aclose(self):
        await self.transport.aclose()


class RecordingSyncTransport(httpx.BaseTransport):
    def __init__(self, transport):
        self.transport = transport

    def handle_request(self, request):
        recorder = current_recorder()
        if recorder is None:
            return self.transport.handle_request(request)
        call = recorder.begin(json.loads(request.read()))
        try:
            response = self.transport.handle_request(request)
        except BaseException as exc:
            recorder.finish(call, error=exc)
            raise
        if _streamed(response):
            response.stream = _RecordingSyncStream(response.stream, recorder, call)
            return response
        try:
            response.read()
            call.response = response.json()
        except json.JSONDecodeError as exc:
            recorder.finish(call, error=exc)
            return response
        except BaseException as exc:
            recorder.finish(call, error=exc)
            response.close()
            raise
        recorder.finish(call)
        return response

    def close(self):
        self.transport.close()
