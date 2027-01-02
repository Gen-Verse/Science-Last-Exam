import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from unittest.mock import patch

import httpx

from phai_eval.relay.credentials import CredentialAndRedactionSource
from phai_eval.relay.server import LOOPBACK, ModelRelay


class UdsRelayTests(unittest.TestCase):
    def test_bridge_uses_container_null_device_on_any_host(self):
        from phai_eval.runners.uds_relay import bridge_start_command

        with patch.object(os, "devnull", "nul"):
            command = bridge_start_command()
        self.assertIn(">" + str(PurePosixPath("/", "dev", "null")), command)
        self.assertNotIn(">nul", command)

    def test_long_temporary_root_still_allows_socket_bind(self):
        from phai_eval.runners.uds_relay import UdsRelayDir

        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            deep = Path(root) / ("a" * 100)
            deep.mkdir()
            with patch.object(tempfile, "tempdir", str(deep)):
                directory = UdsRelayDir.create()
            try:
                with ModelRelay({}, CredentialAndRedactionSource(), uds_path=directory.socket_path):
                    self.assertTrue(directory.socket_path.is_socket())
            finally:
                directory.cleanup()
            self.assertFalse(list(deep.iterdir()))

    def test_shutdown_does_not_wait_for_an_idle_socket_client(self):
        accepted = threading.Event()

        class Relay(ModelRelay):
            async def _handle(self, reader, writer):
                accepted.set()
                await super()._handle(reader, writer)

        with (
            tempfile.TemporaryDirectory(dir="/tmp") as root,
            socket.socket(socket.AF_UNIX) as client,
        ):
            path = Path(root) / "idle.sock"
            expired = threading.Event()

            def release():
                expired.set()
                client.close()

            timer = threading.Timer(2, release)
            try:
                with Relay({}, CredentialAndRedactionSource(), uds_path=path):
                    client.connect(str(path))
                    self.assertTrue(accepted.wait(timeout=2))
                    timer.start()
                self.assertFalse(expired.is_set())
                self.assertFalse(path.exists())
            finally:
                timer.cancel()

    def test_unix_and_tcp_listeners_share_token_revocation(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path = Path(root) / "model.sock"
            model = {"name": "test", "base_url": "http://localhost"}
            with ModelRelay(
                {"agent": model}, CredentialAndRedactionSource(), uds_path=path
            ) as relay:
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o666)
                headers = {"Authorization": "Bearer " + relay.mint_token("agent")}
                with (
                    httpx.Client(transport=httpx.HTTPTransport(uds=str(path))) as uds,
                    httpx.Client(trust_env=False) as tcp,
                ):
                    for client in (uds, tcp):
                        self.assertEqual(
                            client.post(relay.base_url, headers=headers).status_code, 404
                        )
                    relay.revoke_agent_token()
                    for client in (uds, tcp):
                        self.assertEqual(
                            client.post(relay.base_url, headers=headers).status_code, 401
                        )
            self.assertFalse(path.exists())

    def test_failed_bind_preserves_existing_file(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path = Path(root) / "occupied"
            path.write_text("existing")
            with (
                self.assertRaises(OSError),
                ModelRelay({}, CredentialAndRedactionSource(), uds_path=path),
            ):
                self.fail("Unexpected bind")
            self.assertEqual(path.read_text(), "existing")

    def test_loopback_bridge_streaming_and_cleanup(self):
        from phai_eval.runners.uds_relay import BRIDGE_SCRIPT, UdsRelayDir

        seen = []

        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, body["model"], self.headers["Authorization"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"provider-secret"}}]}\n\n')
                self.wfile.write(b"data: [DONE]\n\n")

            def log_message(self, *args):
                pass

        with socket.create_server((LOOPBACK, 0)) as probe:
            port = probe.getsockname()[1]
        public = f"http://{LOOPBACK}:{port}"
        with ThreadingHTTPServer((LOOPBACK, 0), Upstream) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            model = {
                "name": "bound",
                "base_url": f"http://{LOOPBACK}:{server.server_port}/v1",
                "api_key": "provider-secret",
            }
            directory = UdsRelayDir.create()
            try:
                self.assertEqual(stat.S_IMODE(directory.parent.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(directory.mount_dir.stat().st_mode), 0o711)
                with ModelRelay(
                    {"agent": model},
                    CredentialAndRedactionSource(),
                    uds_path=directory.socket_path,
                    public_base_url=public,
                ) as relay:
                    self.assertEqual(relay.api_root, public)
                    bridge = subprocess.Popen(
                        [
                            sys.executable,
                            "-B",
                            "-c",
                            BRIDGE_SCRIPT,
                            str(port),
                            str(directory.socket_path),
                        ]
                    )
                    try:
                        with httpx.Client(trust_env=False, timeout=3) as client:
                            url = relay.base_url + "/chat/completions"
                            deadline = time.monotonic() + 5
                            while True:
                                try:
                                    result = client.post(url)
                                    break
                                except httpx.ConnectError:
                                    if time.monotonic() >= deadline or bridge.poll() is not None:
                                        raise
                                    time.sleep(0.02)
                            self.assertEqual(result.status_code, 401)
                            headers = {"Authorization": "Bearer " + relay.mint_token("agent")}
                            response = client.post(
                                url, headers=headers, json={"stream": True, "messages": []}
                            )
                            self.assertEqual(response.status_code, 200)
                            self.assertIn("[DONE]", response.text)
                            self.assertNotIn("provider-secret", response.text)
                            self.assertIn("[REDACTED]", response.text)
                            relay.revoke_agent_token()
                            self.assertEqual(client.post(url, headers=headers).status_code, 401)
                            self.assertEqual(
                                seen, [("/v1/chat/completions", "bound", "Bearer provider-secret")]
                            )
                    finally:
                        bridge.terminate()
                        bridge.wait(timeout=5)
                self.assertFalse(directory.socket_path.exists())
            finally:
                directory.cleanup()
                server.shutdown()
                thread.join()
            self.assertFalse(directory.parent.exists())
