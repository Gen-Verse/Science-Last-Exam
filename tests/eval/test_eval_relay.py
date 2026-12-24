import json
import socket
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from phai_eval.relay.capture import MODEL_CAPTURE_FILE, ModelRelayCapture
from phai_eval.relay.credentials import CredentialAndRedactionSource
from phai_eval.relay.server import ModelRelay
from phai_eval.sdk.wire_codec import DeltaLegDecoder


@contextmanager
def _upstream(reply):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, self.headers, body))
            self.send_response(body.get("fixture_status", 200))
            self.send_header(
                "Content-Type", "text/event-stream" if body.get("stream") else "application/json"
            )
            self.end_headers()
            for block in reply(body):
                self.wfile.write(block)

    received = []
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", received
        finally:
            server.shutdown()
            thread.join()


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_tokens_select_roles_and_revocation_precedes_upstream(tmp_path, monkeypatch):
    monkeypatch.setenv("FIXTURE_KEY", "fixture-private-value")
    source = CredentialAndRedactionSource()
    path = tmp_path / MODEL_CAPTURE_FILE
    with _upstream(lambda data: [json.dumps(data).encode()]) as (url, requests):
        models = {
            "agent": {"name": "chosen", "base_url": url + "/v1", "auth_env": "FIXTURE_KEY"},
            "judge": {"name": "scorer", "base_url": url + "/v1", "api_key": "private-judge"},
        }
        with ModelRelay(models, source, path) as relay, httpx.Client(trust_env=False) as client:
            api = relay.base_url + "/chat/completions"
            agent = relay.mint_token("agent")
            second = relay.mint_token("agent")
            judge = relay.mint_token("judge")
            assert len({agent, second, judge}) == 3
            body = {"model": "scorer", "messages": [{"role": "user", "content": agent}]}
            answer = client.post(api, headers=_auth(agent), json=body)
            assert answer.json()["model"] == "chosen"
            assert agent not in answer.text
            relay.revoke_token(agent)
            assert client.post(api, headers=_auth(agent), json=body).status_code == 401
            assert client.post(api, headers=_auth(second), json=body).status_code == 200
            relay.revoke_agent_token()
            assert client.post(api, headers=_auth(second), json=body).status_code == 401
            assert client.post(api, headers={"x-api-key": second}, json=body).status_code == 401
            assert client.post(api, headers=_auth(judge), json=body).json()["model"] == "scorer"
            assert (
                client.post(relay.base_url + "/other", headers=_auth(judge), json={}).status_code
                == 404
            )
        assert [r[1]["Authorization"] for r in requests] == [
            "Bearer fixture-private-value",
            "Bearer fixture-private-value",
            "Bearer private-judge",
        ]
    assert [json.loads(line)["role"] for line in path.read_text().splitlines()] == [
        "agent",
        "agent",
        "judge",
    ]
    for secret in (agent, second, judge, "fixture-private-value", "private-judge"):
        assert secret not in path.read_text()
        assert source.redact(secret) == "[REDACTED]"


def _data(event):
    return b"data: " + json.dumps(event).encode() + b"\n\n"


def test_capture_disabled_never_creates_parent(tmp_path):
    path = tmp_path / "not-created" / MODEL_CAPTURE_FILE
    source = CredentialAndRedactionSource()
    capture = ModelRelayCapture(path, source, enabled=False)
    assert not path.parent.exists()
    assert capture.path is None and not capture.truncated


def test_no_capture_path_still_observes_stream_usage():
    def reply(body):
        yield _data({"choices": [{"index": 0, "delta": {"content": "hello"}}]})
        yield _data({"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2}})
        yield b"data: [DONE]\n\n"

    with _upstream(reply) as (url, _):
        models = {"agent": {"base_url": url, "name": "chosen"}}
        with ModelRelay(models, CredentialAndRedactionSource(), capture_path=None) as relay:
            result = httpx.post(
                relay.base_url + "/chat/completions",
                headers=_auth(relay.mint_token("agent")),
                json={"model": "chosen", "messages": [], "stream": True},
                trust_env=False,
            )
    assert result.status_code == 200 and "hello" in result.text
    summary = relay.capture.receipt()
    assert summary["usage"]["agent"] == {"prompt": 7, "completion": 2}
    assert summary["stream_timing"]["streamed_requests"] == 1
    assert summary["calls"] == 0 and not summary["truncated"]
    role = relay.capture.role_receipt("agent")
    assert "capture_calls" not in role and "capture_truncated" not in role


def test_revoked_upload_gets_immediate_401_without_connection_reset(tmp_path):
    path = tmp_path / MODEL_CAPTURE_FILE
    model = {"base_url": "http://unused.invalid", "name": "fixture"}
    with ModelRelay({"agent": model}, CredentialAndRedactionSource(), path) as relay:
        token = relay.mint_token("agent")
        relay.revoke_agent_token()
        url = httpx.URL(relay.base_url + "/chat/completions")
        with socket.create_connection((url.host, url.port), timeout=3) as sock:
            part = b"x" * 4096
            count = 64
            sock.sendall(
                f"POST {url.path} HTTP/1.1\r\nHost: fixture\r\nAuthorization: Bearer {token}\r\n"
                f"Content-Length: {len(part) * count}\r\n\r\n".encode()
            )
            with sock.makefile("rb") as response:
                assert response.readline().startswith(b"HTTP/1.1 401")
                for _ in range(count):
                    sock.sendall(part)
                assert b"Invalid relay token" in response.read()


def test_chat_sse_is_live_measured_and_redacted(tmp_path):
    released = threading.Event()
    buffered = threading.Event()
    key = "private-provider-value"

    def reply(body):
        yield _data({"choices": [{"delta": {"role": "assistant"}}]})
        yield _data({"choices": [{"delta": {"content": "first"}}]})
        if not released.wait(timeout=3):
            buffered.set()
        event = _data({"choices": [{"delta": {"content": key}}]})
        index = event.index(key.encode()) + 4
        yield event[:index]
        yield event[index:]
        yield _data({"usage": {"prompt_tokens": 3, "completion_tokens": 2}})
        yield b"data: [DONE]\n\n"

    path = tmp_path / MODEL_CAPTURE_FILE
    with _upstream(reply) as (url, requests):
        model = {"base_url": url, "name": "fixture", "api_key": key}
        with ModelRelay({"agent": model}, CredentialAndRedactionSource(), path) as relay:
            headers = _auth(relay.mint_token("agent"))
            with httpx.stream(
                "POST",
                relay.base_url + "/chat/completions",
                json={"messages": [], "stream": True},
                headers=headers,
                trust_env=False,
            ) as response:
                lines = response.iter_lines()
                assert "first" in next(line for line in lines if "first" in line)
                released.set()
                wire = "\n".join(lines)
                assert key not in wire and "[REDACTED]" in wire and "[DONE]" in wire
        assert not buffered.is_set()
        assert requests[0][2]["stream_options"] == {"include_usage": True}
    assert key not in path.read_text()
    row = json.loads(path.read_text())
    assert "request" not in row["harness"] and "request" not in row["upstream"]
    assert DeltaLegDecoder().decode(1, row["upstream"]) == requests[0][2]
    assert "stream_options" not in row["harness"]["settings"]
    assert row["upstream"]["complete"] and row["first_token_at"]
    assert row["timing"]["prompt_tokens"] == 3 and row["timing"]["completion_tokens"] == 2
    assert 0 <= row["timing"]["ttft_ms"] <= row["timing"]["e2e_ms"]


def test_messages_captures_tool_with_type_property(tmp_path):
    field = {"type": "string", "description": "image or code file type"}
    tool = {"name": "Grep", "input_schema": {"type": "object", "properties": {"type": field}}}
    body = {
        "messages": [{"role": "user", "content": "question"}],
        "tools": [tool],
        "max_tokens": 12,
    }
    with _upstream(lambda _: [b'{"type":"message","content":[]}']) as (url, requests):
        model = {"base_url": url, "name": "fixture", "provider": "anthropic-messages"}
        with ModelRelay(
            {"agent": model}, CredentialAndRedactionSource(), tmp_path / MODEL_CAPTURE_FILE
        ) as relay:
            response = httpx.post(
                relay.base_url + "/messages",
                headers=_auth(relay.mint_token("agent")),
                json=body,
                trust_env=False,
            )
        assert response.status_code == 200
        assert relay.capture.receipt()["calls"] == 1
        assert requests[0][2]["tools"] == [tool]


def test_messages_rejects_invalid_thinking_before_chat_call(tmp_path, monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    pytest.importorskip("litellm")
    path = tmp_path / MODEL_CAPTURE_FILE
    with _upstream(lambda _: []) as (url, requests):
        model = {"base_url": url, "name": "gpt-4o"}
        with ModelRelay({"agent": model}, CredentialAndRedactionSource(), path) as relay:
            headers = _auth(relay.mint_token("agent"))
            for thinking in ([], "enabled", {"type": {}}, {"type": "unknown"}):
                response = httpx.post(
                    relay.base_url + "/messages",
                    headers=headers,
                    json={
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 12,
                        "thinking": thinking,
                    },
                    trust_env=False,
                )
                assert response.status_code == 400 and "Invalid model request" in response.text
        assert not requests


@pytest.mark.parametrize("provider", ["anthropic-messages", "openai-responses"])
def test_native_stream_protocols(provider, tmp_path):
    messages = provider == "anthropic-messages"
    endpoint = "/messages" if messages else "/responses"
    events = (
        [
            {
                "type": "message_start",
                "message": {"usage": {"input_tokens": 4, "cache_read_input_tokens": 2}},
            },
            {"type": "content_block_delta", "delta": {"text": "hello"}},
            {"type": "message_delta", "usage": {"output_tokens": 3}},
            {"type": "message_stop"},
        ]
        if messages
        else [
            {"type": "response.output_text.delta", "delta": "hello"},
            {
                "type": "response.completed",
                "response": {"usage": {"input_tokens": 6, "output_tokens": 3}},
            },
        ]
    )
    path = tmp_path / MODEL_CAPTURE_FILE
    with _upstream(lambda body: map(_data, events)) as (url, requests):
        model = {
            "base_url": url if messages else url + "/v1",
            "name": "fixture",
            "provider": provider,
            "api_key": "fixture-secret",
        }
        with ModelRelay({"agent": model}, CredentialAndRedactionSource(), path) as relay:
            token = relay.mint_token("agent")
            result = httpx.post(
                relay.base_url + endpoint,
                headers={"x-api-key": token},
                json={"stream": True},
                trust_env=False,
            )
            assert "hello" in result.text
        route, headers, _ = requests[0]
        assert route == "/v1" + endpoint
        if messages:
            assert headers["x-api-key"] == "fixture-secret" and "Authorization" not in headers
        else:
            assert (
                headers["Authorization"] == "Bearer fixture-secret" and "x-api-key" not in headers
            )
    row = json.loads(path.read_text())
    assert row["first_token_at"] and row["usage"]["prompt"] == 6 and row["usage"]["completion"] == 3


def test_credentials_mask_escaped_and_overlapping_secrets(monkeypatch):
    monkeypatch.setenv("A_SECRET", 'private"secret')
    monkeypatch.setenv("B_SECRET", "secret-value")
    source = CredentialAndRedactionSource()
    source.for_config(
        {"models": {"agent": {"auth_env": "A_SECRET"}, "judge": {"auth_env": "B_SECRET"}}}
    )
    value = 'private"secret-value'
    assert source.redact_json({"x": [value, 1]}) == {"x": ["[REDACTED]", 1]}
    assert json.loads(source.redact(json.dumps(value))) == "[REDACTED]"


@pytest.mark.parametrize("messages", [True, False])
def test_translated_stream_records_one_chat_leg(messages, tmp_path, monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    pytest.importorskip("litellm")

    def reply(body):
        base = {
            "model": body["model"],
            "object": "chat.completion.chunk",
            "id": "chatcmpl-1",
            "created": 1,
        }
        yield _data(
            {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "hello"}}]}
        )
        yield _data({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        yield _data(
            {
                **base,
                "choices": [],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            }
        )
        yield b"data: [DONE]\n\n"

    body = (
        {
            "messages": [{"role": "user", "content": "question"}],
            "max_tokens": 12,
            "thinking": {"type": "enabled", "budget_tokens": 4},
        }
        if messages
        else {"input": "question", "reasoning": {"summary": "auto"}}
    )
    endpoint = "/messages" if messages else "/responses"
    path = tmp_path / MODEL_CAPTURE_FILE
    with _upstream(reply) as (url, requests):
        models = {"agent": {"base_url": url + "/v1", "name": "gpt-4o"}}
        with ModelRelay(models, CredentialAndRedactionSource(), path) as relay:
            response = httpx.post(
                relay.base_url + endpoint,
                headers=_auth(relay.mint_token("agent")),
                json={**body, "stream": True},
                trust_env=False,
                timeout=30,
            )
        assert response.status_code == 200 and "hello" in response.text
        assert ("event: message_stop" if messages else "event: response.completed") in response.text
        assert len(requests) == 1 and requests[0][0] == "/v1/chat/completions"
    row = json.loads(path.read_text())
    assert "request" not in row["upstream"]
    assert DeltaLegDecoder().decode(1, row["upstream"]) == requests[0][2]
    assert row["upstream"]["body_format"] == "assembled_json"
    assert json.loads(row["upstream"]["body"])["usage"]["total_tokens"] == 7
    assert row["translation_dropped"] == [
        "thinking.budget_tokens" if messages else "reasoning.summary"
    ]
    assert row["usage"]["total"] == 7 and row["timing"]["stream"]


class _Policy:
    def configure(self):
        pass

    def before_request(self, body):
        from phai_eval.sdk.hooks import HookRejected

        if body.get("messages"):
            raise HookRejected("Denied")
        return {**body, "tools": []}

    def validate_response(self, body, **kwargs):
        from phai_eval.sdk.hooks import HookRejected

        if b"sensitive" in body:
            raise HookRejected("InvalidOutput", status=502)
        return [{"type": "Validated"}]


def test_hook_and_model_rejections(tmp_path):
    replies = iter([[b'{"ok":true}'], [b"data: sensitive\n\n"]])
    with _upstream(lambda _: next(replies)) as (url, requests):
        model = {"base_url": url, "name": "chosen", "hooks": __name__ + ":_Policy"}
        with (
            ModelRelay(
                {"agent": model}, CredentialAndRedactionSource(), tmp_path / MODEL_CAPTURE_FILE
            ) as relay,
            httpx.Client(trust_env=False) as client,
        ):
            api = relay.base_url + "/chat/completions"
            headers = _auth(relay.mint_token("agent"))

            def post(**body):
                return client.post(api, headers=headers, json={"model": "chosen", **body})

            bad = post(model="other")
            assert bad.status_code == 400 and bad.json()["error"]["type"] == "ModelMismatch"
            assert post(tools=[{"name": "remove"}]).status_code == 200
            blocked = post(stream=True)
            assert blocked.status_code == 502 and "sensitive" not in blocked.text
            assert post(messages=[{"role": "user", "content": "deny"}]).status_code == 403
        assert len(requests) == 2 and requests[0][2]["tools"] == []
    first = json.loads((tmp_path / MODEL_CAPTURE_FILE).read_bytes().split(b"\n")[0])
    assert first["harness"]["tools"] == [{"name": "remove"}]
    assert DeltaLegDecoder().decode(1, first["upstream"]) == requests[0][2]
    receipt = relay.capture.receipt()
    assert receipt["blocked_requests"] == 2 and receipt["rejected_requests"] == 3
    assert receipt["translation_failure_counts"] == {"ModelMismatch": 1}
    assert receipt["hook_failure_counts"] == {"Denied": 1, "InvalidOutput": 1}
    assert receipt["hook_event_counts"] == {"Validated": 1}
    assert receipt["forwarded_requests"] == 2 and receipt["upstream_status_counts"] == {"200": 2}


def test_codex_lite_tools_and_leading_instructions(monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    pytest.importorskip("litellm")
    from phai_eval.relay.translation import ChatBridge, TranslationError

    tool = {"type": "function", "name": "lookup", "parameters": {"type": "object"}}
    lite = {"type": "additional_tools", "tools": [tool]}
    user = {"role": "user", "content": "question"}
    items = [
        lite,
        {"role": "developer", "content": "a"},
        {"role": "developer", "content": [{"type": "input_text", "text": "b"}]},
        user,
    ]
    body = {"model": "gpt-4o", "input": items, "instructions": "system", "tools": []}
    chat = ChatBridge("openai-responses", body).request
    assert chat["messages"] == [{"role": "system", "content": "system\n\na\n\nb"}, user]
    assert chat["tools"][0]["function"]["name"] == "lookup"
    assert body["tools"] == []
    lite["tools"].append({"type": "freeform"})
    with pytest.raises(TranslationError):
        ChatBridge("openai-responses", body)


def test_tool_arguments_stay_adjacent_across_reasoning_and_text(monkeypatch):
    import asyncio

    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    pytest.importorskip("litellm")
    from phai_eval.relay.translation import ChatBridge

    async def blocks():
        start = {
            "index": 0,
            "type": "function",
            "id": "call_1",
            "function": {"name": "lookup", "arguments": '{"x":'},
        }
        end = {"index": 0, "function": {"arguments": "1}"}}
        for delta in [
            {"role": "assistant", "reasoning_content": "think"},
            {"tool_calls": [start]},
            {"content": "aside"},
            {"reasoning_content": "again"},
            {"tool_calls": [end]},
            {},
        ]:
            choice = {"index": 0, "delta": delta, "finish_reason": None if delta else "tool_calls"}
            yield _data(
                {
                    "model": "gpt-4o",
                    "object": "chat.completion.chunk",
                    "id": "chatcmpl-1",
                    "created": 1,
                    "choices": [choice],
                }
            )
        yield b"data: [DONE]\n\n"

    async def collect():
        bridge = ChatBridge("openai-responses", {"model": "gpt-4o", "input": "hi", "stream": True})
        return [json.loads(frame.split(b"data: ")[1]) async for frame in bridge.frames(blocks())]

    events = asyncio.run(collect())
    assert [e["delta"] for e in events if e["type"].endswith(".delta")] == [
        "think",
        '{"x":',
        "1}",
        "aside",
        "again",
    ]
    output = events[-1]["response"]["output"]
    assert [item["arguments"] for item in output if item["type"] == "function_call"] == ['{"x":1}']


def test_upstream_failures_remain_ordered_and_scoped_to_judge(tmp_path):
    from phai_eval.contracts.packages.trial_status import last_upstream_failure_blocked
    from phai_eval.metrics.grader_errors import is_judge_error

    replies = iter([b"{}", b"{}", b'{"error":{"code":"billing_error"}}'])
    with _upstream(lambda _: [next(replies)]) as (url, requests):
        models = {role: {"name": role, "base_url": url} for role in ("agent", "judge")}
        with (
            ModelRelay(
                models,
                CredentialAndRedactionSource(),
                tmp_path / MODEL_CAPTURE_FILE,
                enforce_model=True,
            ) as relay,
            httpx.Client(trust_env=False) as client,
        ):
            api = relay.base_url + "/chat/completions"
            agent = _auth(relay.mint_token("agent"))
            judge = _auth(relay.mint_token("judge"))
            assert client.post(api, headers=agent, json={"model": "other"}).status_code == 400
            assert client.post(api, headers=agent, json={"model": "agent"}).status_code == 200
            for status in (429, 503):
                body = {"model": "judge", "fixture_status": status}
                assert client.post(api, headers=judge, json=body).status_code == status
        assert len(requests) == 3
    capture = relay.capture
    receipt = capture.receipt()
    assert receipt["upstream_status_counts"] == {"200": 1, "429": 1, "503": 1}
    assert receipt["upstream_failure_counts"] == {"429": 1, "503": 1}
    assert [row["status"] for row in receipt["upstream_failures"]] == [429, 503]
    assert last_upstream_failure_blocked({"model_relay": receipt})
    assert is_judge_error({"judge_relay": capture.role_receipt("judge")})
    assert capture.role_receipt("agent")["upstream_failures"] == []


@pytest.mark.parametrize("extra_type", ["function", "freeform"])
def test_codex_lite_mixed_tool_sources(monkeypatch, extra_type):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    pytest.importorskip("litellm")
    from phai_eval.relay.translation import ChatBridge, TranslationError

    top = {"type": "function", "name": "read", "parameters": {"type": "object"}}
    extra = {"type": extra_type, "name": "write"}
    if extra_type == "function":
        extra["parameters"] = {"type": "object"}
    user = {"role": "user", "content": "question"}
    body = {
        "model": "gpt-4o",
        "tools": [top],
        "input": [{"type": "additional_tools", "tools": [extra]}, user],
    }
    if extra_type == "freeform":
        with pytest.raises(TranslationError):
            ChatBridge("openai-responses", body)
        return
    chat = ChatBridge("openai-responses", body).request
    assert [tool["function"]["name"] for tool in chat["tools"]] == ["read", "write"]
    assert chat["messages"] == [user]
    assert body["tools"] == [top]
