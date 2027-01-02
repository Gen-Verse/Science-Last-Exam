"""Local HTTP relay. Only configured routes can receive provider credentials."""

import asyncio
import copy
import json
import secrets
import socket
import threading
from contextlib import ExitStack, aclosing
from importlib import import_module
from pathlib import Path
from urllib.parse import urlsplit

import h11
import httpx

from phai_eval.contracts.models.model_protocols import (
    GeminiProtocol,
    get_agent_protocol,
    get_protocol,
)
from phai_eval.relay.capture import ModelRelayCapture
from phai_eval.sdk.chat_sse import MAX_READ_TIMEOUT_SEC, socket_timeout, streaming_payload
from phai_eval.sdk.constants import MODEL_RELAY_TOKEN_PREFIX
from phai_eval.sdk.hooks import RESPONSE_LIMIT, HookRejected, HookSession
from phai_eval.sdk.redaction import OutputRedactor

LOOPBACK = "127.0.0.1"
_API_PREFIX = "/v1"
_ROUTES = {
    get_protocol(provider).url("" if provider == "anthropic-messages" else _API_PREFIX): provider
    for provider in ("openai-chat", "openai-responses", "anthropic-messages")
}


class _LocalHookSession(HookSession):
    def __init__(self, policy, capture):
        super().__init__(policy, evidence=capture.hooks, secrets=capture.source.secrets())
        self.source = capture.source

    def configure(self, **options):
        # The GUI controller starts after the relay. Also redact its token from
        # the raw upstream capture when a response is rejected for echoing it.
        self.source.register(options.get("controller_token"))
        super().configure(**options)


class ModelRelay:
    """An opaque credential selects exactly one role and its fixed upstream."""

    def __init__(
        self,
        models,
        source,
        capture_path: ModelRelayCapture | Path | str | None = None,
        host=LOOPBACK,
        *,
        uds_path: Path | None = None,
        public_base_url: str | None = None,
        hooks=None,
        enforce_model=False,
    ):
        self.source = source
        self.host = host
        self.uds_path = Path(uds_path) if uds_path is not None else None
        self._public_base_url = public_base_url
        self.capture = (
            capture_path
            if isinstance(capture_path, ModelRelayCapture)
            else ModelRelayCapture(capture_path, source)
        )
        self._tokens = {}
        self._lock = threading.Lock()
        self._models = {}
        self._sessions = {}
        self.enforce_model = enforce_model
        for role, model in models.items():
            auth = model.get("auth_env")
            key = source.register(model.get("api_key")) or (source.get(auth) if auth else None)
            if auth and not key:
                raise ValueError(source.credentials.missing("model", auth))
            protocol = get_protocol(model.get("provider", "openai-chat"))
            self.capture.register_role(role)
            self._models[role] = (model, protocol, protocol.url(model["base_url"]), key)

        for role, model in models.items():
            hook = (hooks or {}).get(role) or model.get("hooks")
            if hook:
                self.bind_hooks(role, hook, options=model.get("hook_options", {}))

    def bind_hooks(self, role, entrypoint, *, agent=None, options=None):
        module, factory = entrypoint.split(":")
        session = _LocalHookSession(getattr(import_module(module), factory)(), self.capture)
        if agent is None:
            session.configure(**(options or {}))
        else:
            # The GUI agent configures its controller secret when its episode starts.
            agent.configure_model_relay(session)
        self._sessions[role] = session
        return session

    def mint_token(self, role):
        with self._lock:
            if role not in self._models:
                raise ValueError(f"Unknown model role {role}")
            token = MODEL_RELAY_TOKEN_PREFIX + secrets.token_urlsafe(32)
            self.source.register(token)
            self._tokens[token] = role
            return token

    def revoke_token(self, token):
        with self._lock:
            self._tokens.pop(token, None)

    def revoke_agent_token(self):
        with self._lock:
            self._tokens = {k: v for k, v in self._tokens.items() if v != "agent"}

    def _role(self, headers):
        scheme, _, token = headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            token = headers.get("x-api-key") or headers.get("x-goog-api-key")
        with self._lock:
            return self._tokens.get(token)

    def __enter__(self):
        with ExitStack() as stack:
            self._socket = stack.enter_context(socket.create_server((self.host, 0)))
            tcp_root = f"http://{self.host}:{self._socket.getsockname()[1]}"
            self.api_root = (self._public_base_url or tcp_root).rstrip("/")
            self.base_url = self.api_root + _API_PREFIX
            self.tcp_base_url = tcp_root + _API_PREFIX
            self._unix = None
            if self.uds_path is not None:
                self._unix = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
                self._unix.bind(str(self.uds_path))
                stack.callback(self.uds_path.unlink, missing_ok=True)
                # The runner keeps the parent private. The bind mount must
                # accept arbitrary container UIDs even under a private umask.
                self.uds_path.chmod(0o666)
                self._unix.listen()
            self._loop = asyncio.new_event_loop()
            stack.callback(self._loop.close)
            self._stop = asyncio.Event()
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
            stack.callback(self._thread.join)
            stack.callback(self._loop.call_soon_threadsafe, self._stop.set)
            self._resources = stack.pop_all()
        return self

    def _run(self):
        with asyncio.Runner(loop_factory=lambda: self._loop) as runner:
            runner.run(self._serve())

    async def _serve(self):
        # Stop accepting before Runner cancels the connection handlers.
        # Waiting for idle clients to disconnect first would stall trial cleanup.
        with ExitStack() as servers:
            tcp = await asyncio.start_server(self._handle, sock=self._socket)
            servers.callback(tcp.close)
            if self._unix is not None:
                unix = await asyncio.start_unix_server(self._handle, sock=self._unix)
                servers.callback(unix.close)
            await self._stop.wait()

    def __exit__(self, *_):
        with self._resources, self._lock:
            self._tokens.clear()
            for session in self._sessions.values():
                session.revoke()

    async def _handle(self, reader, writer):
        request = _Connection(reader, writer)
        role = None
        try:
            async with asyncio.timeout(60):
                event = await request.receive()
                if not isinstance(event, h11.Request):
                    return
                headers = httpx.Headers(event.headers)
                role = self._role(headers)
                if not role:
                    self.capture.reject(role)
                    return await request.reject(401, "Invalid relay token")
                target = urlsplit(event.target.decode("ascii"))
                path = target.path
                gemini_route = GeminiProtocol.matches_path(path)
                if event.method != b"POST" or (path not in _ROUTES and gemini_route is None):
                    self.capture.reject(role)
                    return await request.reject(404, "Unknown endpoint")
                body = await request.body()
            # An upload may have started before the verifier handoff.
            role = self._role(headers)
            if not role:
                self.capture.reject(role)
                return request.error(401, "Invalid relay token")
            await self._dispatch(
                request, role, path, body, query=target.query, gemini_route=gemini_route
            )
        except (ValueError, RecursionError, h11.RemoteProtocolError):
            self.capture.reject(role)
            request.error(400, "Invalid model request")
        except ImportError:
            request.error(503, "Protocol conversion requires LiteLLM")
        except (TimeoutError, httpx.TimeoutException):
            request.error(504, "Model request timed out")
        except Exception:  # noqa: BLE001 - exceptions from providers may contain credentials
            request.error(502, "Model relay failed")
        finally:
            writer.close()

    async def _dispatch(self, client, role, path, body, *, query="", gemini_route=None):
        model, protocol, url, key = self._models[role]
        route_protocol = "google-gemini" if gemini_route is not None else _ROUTES[path]
        if model.get("agent_protocol", route_protocol) != route_protocol:
            self.capture.reject(role)
            return client.error(400, "Unexpected agent protocol")
        agent = get_agent_protocol(protocol.name, route_protocol)
        session = self._sessions.get(role)
        expected = model.get("expected_model", model["name"])
        enforce = model.get("enforce_model", self.enforce_model or "expected_model" in model)
        if agent != protocol:
            self.capture.translation(role)
        if gemini_route is not None:
            requested, action = gemini_route
            if requested != expected and enforce:
                self.capture.reject(role)
                self.capture.translation(role, "ModelMismatch")
                return client.error(400, "Model must match trial binding", "ModelMismatch")
            url = f"{url}/{model['name']}{action}" + (f"?{query}" if query else "")
            chat = dict(body)
        else:
            # Legacy Chat clients use placeholder names. Protocol agents can switch
            # subagent models, so an explicit name must agree with the binding.
            requested = body.get("model", None if enforce else expected)
            if requested != expected and (enforce or session or agent.name != "openai-chat"):
                self.capture.reject(role)
                self.capture.translation(role, "ModelMismatch")
                return client.error(400, "Model must match trial binding", "ModelMismatch")
            chat = {**body, "model": model["name"]}
        bridge = None
        if agent != protocol:
            translation = import_module("phai_eval.relay.translation")
        try:
            if agent != protocol and agent.name == "openai-responses" and session:
                chat = translation.responses_tools(chat)
            if session:
                try:
                    chat = session.before_request(copy.deepcopy(chat))
                except Exception as exc:  # noqa: BLE001 - policy exceptions may contain secrets
                    return self._hook_error(client, role, session, exc, "request")
            if agent != protocol:
                bridge = translation.ChatBridge(
                    agent.name,
                    chat,
                    supports_system_message=model.get("supports_system_message", True),
                )
                chat = bridge.request
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            self.capture.reject(role)
            self.capture.translation(role, type(exc).__name__)
            return client.error(400, "Invalid model request", "TranslationError")
        extra = model.get("extra_body", {})
        payload = {**extra, **chat}
        if bridge and "chat_template_kwargs" in chat:
            payload["chat_template_kwargs"] = {
                **extra.get("chat_template_kwargs", {}),
                **chat["chat_template_kwargs"],
            }
        if protocol.name == "openai-chat" and payload.get("stream"):
            payload = streaming_payload(payload)
        headers = protocol.headers(key) if key or protocol.auth_without_key else {}
        call = self.capture.begin(
            role, path, agent, body, protocol, payload, bridge.dropped if bridge else []
        )
        await self._exchange(client, call, session, url, headers, payload, bridge)

    async def _exchange(self, client, call, session, url, headers, payload, bridge):
        role = call.role
        complete = False
        transport_error = None
        connection_failure = False
        try:
            async with (
                httpx.AsyncClient(
                    trust_env=False, timeout=socket_timeout(MAX_READ_TIMEOUT_SEC)
                ) as http,
                http.stream("POST", url, json=payload, headers=headers) as response,
            ):
                call.status = response.status_code
                call.stream = (
                    "text/event-stream" in response.headers.get("content-type", "").lower()
                )
                if not response.is_success:
                    bridge = None
                    if session:
                        session.upstream_failure(status=call.status)
                await self._forward(client, response, call, bridge, session)
                complete = True
        except httpx.HTTPError as exc:
            transport_error = type(exc).__name__
            connection_failure = (call.status is None or call.status < 300) and isinstance(
                exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.WriteError)
            )
            if session:
                session.upstream_failure(kind=transport_error)
            raise
        except HookRejected as exc:
            complete = exc.kind != "HookBufferLimit"
            return self._hook_error(client, role, session, exc, "response")
        except Exception as exc:
            if bridge and not isinstance(exc, OSError):
                self.capture.translation(role, type(exc).__name__)
            raise
        finally:
            self.capture.finalize(
                call,
                complete,
                transport_error=transport_error,
                connection_failure=connection_failure,
            )
        client.send(h11.EndOfMessage())

    def _hook_error(self, client, role, session, exc, stage):
        failure = session.failure(exc, stage)
        self.capture.reject(role, blocked=True)
        client.error(
            failure["status"],
            "Model relay hook rejected " + stage,
            self.source.redact(failure["type"]),
        )

    async def _forward(self, client, response, call, bridge, session):
        redactor = OutputRedactor(self.source.secrets())
        media = "text/event-stream" if call.stream else "application/json"
        validate = session is not None and response.is_success
        buffered = bytearray()
        async with aclosing(_frames(response, call, bridge, validate)) as stream:
            if not validate and call.stream:
                client.start(call.status, media)
            async for block in stream:
                if validate:
                    if len(buffered) + len(block) > RESPONSE_LIMIT:
                        raise HookRejected("HookBufferLimit", status=502)
                    buffered.extend(block)
                else:
                    if not call.stream:
                        client.start(call.status, media)
                    await client.write(redactor.feed(block))
        if validate:
            try:
                session.validate_response(bytes(buffered), status=call.status, content_type=media)
            except HookRejected:
                raise
            except Exception as exc:  # noqa: BLE001 - sanitize policy exceptions
                raise HookRejected(type(exc).__name__, status=502) from None
            client.start(call.status, media)
        await client.write(redactor.feed(bytes(buffered), final=True))


async def _frames(response, call, bridge, validate):
    if call.stream:
        blocks = _observe(response, call)
        async with aclosing(bridge.frames(blocks) if bridge else blocks) as stream:
            async for block in stream:
                yield block
    else:
        data = bytearray()
        async for block in response.aiter_bytes():
            if validate and len(data) + len(block) > RESPONSE_LIMIT:
                raise HookRejected("HookBufferLimit", status=502)
            data.extend(block)
            call.feed(block)
        if bridge:
            yield json.dumps(bridge.document(json.loads(data)), ensure_ascii=False).encode()
        else:
            yield bytes(data)


async def _observe(response, call):
    async for block in response.aiter_bytes():
        call.feed(block)
        yield block
        if call.terminated:
            return


class _Connection:
    """One request per connection, including chunked uploads and live SSE."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.wire = h11.Connection(h11.SERVER)

    async def receive(self):
        while (event := self.wire.next_event()) is h11.NEED_DATA:
            self.wire.receive_data(await self.reader.read(65536))
        return event

    async def body(self):
        if self.wire.they_are_waiting_for_100_continue:
            self.send(h11.InformationalResponse(status_code=100, headers=[]))
        data = bytearray()
        while isinstance(event := await self.receive(), h11.Data):
            data.extend(event.data)
            if len(data) > 128 * 1024 * 1024:
                raise ValueError("Request too large")
        body = json.loads(data)
        if not isinstance(body, dict):
            raise ValueError("Expected an object")
        return body

    def send(self, event):
        self.writer.write(self.wire.send(event))

    def start(self, status, media):
        headers = [("content-type", media), ("connection", "close")]
        self.send(h11.Response(status_code=status, headers=headers))

    async def write(self, data):
        if data:
            self.send(h11.Data(data=data))
            await self.writer.drain()

    def error(self, status, message, kind=None):
        if self.wire.our_state in (h11.IDLE, h11.SEND_RESPONSE):
            self.start(status, "application/json")
            error = {"message": message}
            if kind:
                error["type"] = kind
            self.send(h11.Data(data=json.dumps({"error": error}).encode()))
            self.send(h11.EndOfMessage())

    async def reject(self, status, message):
        # Reply immediately, then drain the upload. Closing with unread bytes
        # causes TCP to reset the connection and can discard the rejection.
        self.error(status, message)
        await self.writer.drain()
        while isinstance(await self.receive(), h11.Data):
            pass
