"""Tests for shared ATIF SDK helper and native google-gemini protocol in phai_eval."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from phai_eval.contracts.models.model_configs import Model
from phai_eval.contracts.models.model_protocols import (
    GeminiProtocol,
    get_agent_protocol,
    get_protocol,
)
from phai_eval.contracts.packages.harness_manifest import HarnessModel
from phai_eval.relay.credentials import CredentialAndRedactionSource
from phai_eval.relay.server import ModelRelay as LocalModelRelay
from phai_eval.sdk.atif import build_atif_trajectory, write_atif_trajectory
from phai_eval.sdk.stream_timing import FirstTokenScanner


def test_atif_module_imports_under_isolated_stdlib_python():
    src = Path(__file__).resolve().parents[2] / "src"
    done = subprocess.run(
        [
            sys.executable,
            "-B",
            "-I",
            "-S",
            "-c",
            f"import sys; sys.path.insert(0, {str(src)!r}); "
            "from phai_eval.sdk.atif import build_atif_trajectory; "
            "doc = build_atif_trajectory(session_id='s1', agent_name='test', "
            "agent_version='1.0', model_name='m1', steps=[{'source': 'user', 'message': 'hi'}]); "
            "assert doc['schema_version'] == 'ATIF-v1.6' and len(doc['steps']) == 1",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


def test_atif_document_passes_harbor_validator(tmp_path):
    from harbor.utils.trajectory_validator import validate_trajectory

    doc = build_atif_trajectory(
        session_id="sess-1",
        agent_name="kimi-code",
        agent_version="2.11.0",
        model_name="deepseek-v4.1-flash",
        steps=[
            {"source": "user", "message": "Reverse record.txt"},
            {
                "source": "agent",
                "model_name": "deepseek-v4.1-flash",
                "message": "Done",
                "reasoning_content": "Checked file",
                "metrics": {"prompt_tokens": 10, "completion_tokens": 5, "cached_tokens": 2},
            },
        ],
        final_metrics={"total_prompt_tokens": 10, "total_completion_tokens": 5},
    )
    path = write_atif_trajectory(tmp_path / "trajectory.json", doc)
    assert validate_trajectory(path)
    assert doc["final_metrics"]["total_cost_usd"] is None


def test_gemini_protocol_contract_usage_and_probes():
    proto = get_protocol("google-gemini")
    assert isinstance(proto, GeminiProtocol)
    assert proto.url("https://example.invalid") == "https://example.invalid/v1beta/models"
    assert (
        proto.url("https://example.invalid", "test-model")
        == "https://example.invalid/v1beta/models/test-model:generateContent"
    )
    with pytest.raises(ValueError, match="drop /v1beta"):
        proto.url("https://example.invalid/v1beta")
    assert proto.matches_path("/v1beta/models/test-model:streamGenerateContent") == (
        "test-model",
        ":streamGenerateContent",
    )
    assert proto.matches_path("/v1/chat/completions") is None
    invalid_segments = [("", "a"), ("a", ""), ("a", "", "b"), ("a", "..", "b"), ("a", ".", "b")]
    invalid_ids = [
        "",
        ".",
        "..",
        "a%2Fb",
        "a?b",
        "a#b",
        "foo%3Fbar",
        "foo%23bar",
        "foo\\bar",
        "a:b",
        "a b",
        "a/é",
    ]
    invalid_ids.extend("/".join(segments) for segments in invalid_segments)
    for bad_model in invalid_ids:
        assert proto.matches_path(f"/v1beta/models/{bad_model}:generateContent") is None
        with pytest.raises(ValueError, match="invalid Gemini model ID"):
            Model(base_url="https://example.invalid", name=bad_model, provider="google-gemini")
    assert proto.headers("k1") == {"x-goog-api-key": "k1"}
    assert get_agent_protocol("google-gemini", "google-gemini") is proto
    with pytest.raises(ValueError):
        get_agent_protocol("openai-chat", "google-gemini")

    sample = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": "thinking", "thought": True}, {"text": "OK"}],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 32,
            "candidatesTokenCount": 10,
            "thoughtsTokenCount": 7,
            "cachedContentTokenCount": 4,
            "totalTokenCount": 49,
        },
    }
    assert proto.text(sample) == "OK"
    proto.validate_text(sample)
    assert proto.usage(sample) == {
        "prompt": 32,
        "completion": 17,
        "reasoning": 7,
        "cached": 4,
        "total": 49,
    }
    scanner = FirstTokenScanner("google-gemini")
    assert scanner.feed(f"data: {json.dumps(sample)}\n\n".encode())


@pytest.mark.parametrize(
    "model_id",
    [
        "a/b",
        "google/gemini-2.5-pro",
        "google/gemini-4-neon",
        "publishers/google/models/gemini-2.5-pro",
    ],
)
def test_gemini_model_ids_preserve_path_segments(model_id):
    model = Model(base_url="https://example.invalid", name=model_id, provider="google-gemini")
    assert model.name == model_id
    for action in (":generateContent", ":streamGenerateContent"):
        assert GeminiProtocol.matches_path(f"{GeminiProtocol.request_path}/{model_id}{action}") == (
            model_id,
            action,
        )


def test_model_and_harness_manifest_accept_google_gemini():
    model = Model(
        base_url="https://example.invalid",
        name="test-model",
        provider="google-gemini",
    )
    assert model.provider == "google-gemini"
    binding = HarnessModel(
        protocols=["google-gemini"],
        agent_protocol="google-gemini",
        connection="gemini",
    )
    assert binding.connection == "gemini"
    with pytest.raises(ValueError):
        HarnessModel(protocols=["google-gemini"], connection="openai")


def test_local_model_relay_routes_google_gemini_with_x_goog_api_key(tmp_path):
    async def run():
        seen = []
        import http.server
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                self.rfile.read(length)
                seen.append((self.path, self.headers.get("x-goog-api-key")))
                payload = {
                    "candidates": [{"content": {"role": "model", "parts": [{"text": "OK"}]}}],
                    "usageMetadata": {
                        "promptTokenCount": 5,
                        "candidatesTokenCount": 2,
                        "totalTokenCount": 7,
                    },
                }
                raw = json.dumps(payload).encode()
                stream = self.path.endswith(":streamGenerateContent?alt=sse")
                if stream:
                    raw = b"data: " + raw + b"\n\n"
                self.send_response(200)
                self.send_header(
                    "Content-Type", "text/event-stream" if stream else "application/json"
                )
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:

            class EmptyCreds:
                def get(self, name):
                    return None

            source = CredentialAndRedactionSource(EmptyCreds())
            base_url = f"http://127.0.0.1:{port}"
            prefix = "gateway"
            model = {
                "base_url": base_url,
                "name": "test-model",
                "provider": "google-gemini",
                "api_key": "local-gemini-secret",
                "agent_protocol": "google-gemini",
            }
            with LocalModelRelay(
                {
                    "agent": {
                        **model,
                        "base_url": f"{base_url}/{prefix}",
                        "name": "google/gemini-2.5-pro",
                    },
                    "judge": model,
                },
                source,
                tmp_path / "capture.jsonl",
                enforce_model=True,
            ) as local_relay:
                token = local_relay.mint_token("agent")
                async with httpx.AsyncClient() as client:
                    models = f"{local_relay.api_root}/v1beta/models"
                    headers = {"x-goog-api-key": token}
                    body = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
                    judge = await client.post(
                        f"{models}/test-model:generateContent",
                        headers={"x-goog-api-key": local_relay.mint_token("judge")},
                        json=body,
                    )
                    assert judge.status_code == 200
                    resp = await client.post(
                        f"{models}/google/gemini-2.5-pro:generateContent",
                        headers=headers,
                        json=body,
                    )
                    assert resp.status_code == 200
                    stream = await client.post(
                        f"{models}/google/gemini-2.5-pro:streamGenerateContent?alt=sse",
                        headers=headers,
                        json=body,
                    )
                    assert stream.status_code == 200
                    assert stream.content.startswith(b"data: ")
                    for bad_model in ("..", "foo%2Fbar", "foo%3Fbar", "foo%23bar"):
                        bad = await client.post(
                            f"{models}/{bad_model}:generateContent",
                            headers=headers,
                            json={"contents": []},
                        )
                        assert bad.status_code == 404
                    wrong = await client.post(
                        f"{models}/other/gemini-2.5-pro:generateContent", headers=headers, json=body
                    )
                    assert wrong.status_code == 400
            upstream = f"/{prefix}/v1beta/models/google/gemini-2.5-pro"
            assert seen == [
                ("/v1beta/models/test-model:generateContent", "local-gemini-secret"),
                (f"{upstream}:generateContent", "local-gemini-secret"),
                (f"{upstream}:streamGenerateContent?alt=sse", "local-gemini-secret"),
            ]
        finally:
            server.shutdown()

    asyncio.run(run())
