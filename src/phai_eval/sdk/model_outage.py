"""Run-wide outage holds at native model request boundaries (standard library only)."""

import asyncio
import json
import time
from pathlib import Path

from phai_eval.sdk.atomic import atomic_json


def write_outage_state(path, roles, *, expired=None, **platform):
    """The one serialization of model-outage.json; readers never see a partial file."""
    if not isinstance(roles, dict):
        raise TypeError("roles must be a dict")
    if expired is not None and not isinstance(expired, str):
        raise TypeError("expired must be a str or None")
    atomic_json(path, {"roles": roles, "expired": expired, **platform})


class OutageLimitError(RuntimeError):
    """The platform's model outage budget expired; stop the native run."""


def _status_code(exc):
    response = getattr(exc, "response", None)
    return getattr(exc, "status_code", getattr(response, "status_code", None))


def _relay_connection_error(exc):
    if _status_code(exc) != 502:
        return False
    response = getattr(exc, "response", None)
    body = getattr(exc, "body", None)
    if not isinstance(body, dict) and response is not None:
        try:
            body = response.json()
        except (ValueError, AttributeError, TypeError):
            return False
    if isinstance(body, dict) and "error" in body:
        body = body["error"]
    return (
        isinstance(body, dict)
        and body.get("type") == "phai_model_relay_error"
        and body.get("message")
        in {
            "model service unreachable: " + name
            for name in ("ConnectError", "ConnectTimeout", "ReadError", "WriteError")
        }
    )


def _connection_failure(exc):
    if _status_code(exc) != 502:
        return False
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if _relay_connection_error(exc):
            return True
        # LiteLLM reconstructs BadGatewayError without the original response.
        # The chained SDK error still carries the relay's structured envelope.
        exc = exc.__cause__ or exc.__context__
    return False


class OutageHold:
    """Wait across all roles, replaying only relay pre-response connection failures."""

    def __init__(self, path, *, sleep=time.sleep, async_sleep=asyncio.sleep):
        self.path = Path(path) if path else None
        self.sleep, self.async_sleep = sleep, async_sleep

    def _holding(self):
        state = (
            json.loads(self.path.read_text())
            if self.path is not None and self.path.exists()
            else {"roles": {}}
        )
        if state.get("expired"):
            raise OutageLimitError(f"model {state['expired']} outage limit exceeded")
        return bool(state["roles"])

    def _retry(self, exc):
        return self.path is not None and self.path.exists() and _connection_failure(exc)

    def call(self, request, *args, **kwargs):
        """Guard one synchronous SDK call, including calls made in worker threads."""
        while True:
            if self._holding():
                self.sleep(1)
                continue
            try:
                return request(*args, **kwargs)
            except Exception as exc:
                if not self._retry(exc):
                    raise

    async def call_async(self, request, *args, **kwargs):
        """Guard one asynchronous SDK call; cancellation always propagates."""
        while True:
            if self._holding():
                await self.async_sleep(1)
                continue
            try:
                return await request(*args, **kwargs)
            except Exception as exc:
                if not self._retry(exc):
                    raise

    def post_sync(self, client, *args, **kwargs):
        """Guard an HTTP POST and status check in a synchronous client."""

        def request():
            response = client.post(*args, **kwargs)
            response.raise_for_status()
            return response

        return self.call(request)

    async def post(self, client, *args, request_timeout=None, **kwargs):
        """Guard an HTTP POST and status check, with a deadline per attempt."""

        async def request():
            response = await asyncio.wait_for(client.post(*args, **kwargs), request_timeout)
            response.raise_for_status()
            return response

        return await self.call_async(request)
