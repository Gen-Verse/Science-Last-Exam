import contextlib
import io
import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

from phai_eval import cli
from phai_eval.runners import harbor_sandbox

SECRET = "sk-live-secret-12345"

PACKAGE = """
import json, os, urllib.request
from pathlib import Path
from phai_eval.sdk.exchanges import ExchangeRecorder

spec = json.loads(Path(os.environ["PHAI_NATIVE_SPEC"]).read_text())
assert spec["selected_ids"] == ["task"]
out = Path(spec["output_dir"])
agent = spec["harness"].get("agent")
if agent in ("reference", "empty"):
    assert not spec.get("models")
    score = float(agent == "reference")
else:
    model = spec["models"]["agent"]
    key = model["api_key"]
    print(key)
    assert "MOCK_SECRET" not in os.environ
    for index in range(1, spec["harness"]["kwargs"]["samples_per_task"] + 1):
        payload = dict(model=model["name"], stream=True,
                       messages=[dict(role="user", content="hello " + key)])
        req = urllib.request.Request(model["base_url"] + "/chat/completions",
            json.dumps(payload).encode(), {"Authorization":"Bearer " + key,
                                            "Content-Type":"application/json"})
        with ExchangeRecorder(out, "task", index).call(payload) as call:
            with urllib.request.urlopen(req, timeout=10) as response:
                data = response.read().decode()
                assert "[DONE]" in data and "answer" in data
                call.response = {"choices":[{"message":{"role":"assistant","content":data}}]}
    score = 0.8
(out / "results.json").write_text(json.dumps({"results":[dict(
    task_id="task", status="scored", score=score)]}))
"""


def _invoke(*args, expected=0):
    with (
        contextlib.redirect_stdout(io.StringIO()) as out,
        contextlib.redirect_stderr(io.StringIO()) as err,
    ):
        code = cli.main(["--json", *map(str, args)])
    assert code == expected, (out.getvalue(), err.getvalue())
    assert SECRET not in out.getvalue() + err.getvalue()
    return json.loads(err.getvalue() if code == 2 else out.getvalue())


def _native(root):
    package = root / "package"
    package.mkdir()
    (package / "phai-harness.toml").write_text(
        'schema_version = 1\nkind = "native"\nversion = "1"\n'
        '[roles]\nrequired = ["agent"]\n[entry]\ncommand = ["python", "run.py"]\n'
        '[self_check]\nreference_agent = "reference"\nempty_agent = "empty"\n'
    )
    (package / "run.py").write_text(PACKAGE)
    (root / "tasks.json").write_text(json.dumps({"schema_version": 1, "tasks": [{"id": "task"}]}))
    path = root / "native.phai"
    path.write_text(
        '[benchmark]\npath = "."\n[harness]\npath = "package"\n'
        "[harness.kwargs]\nsamples_per_task = 5\n"
    )
    return path


@contextlib.contextmanager
def _upstream(calls):
    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(
                (
                    self.path,
                    self.headers["Authorization"],
                    json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                )
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            event = {"choices": [{"delta": {"content": "answer " + SECRET}, "index": 0}]}
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            self.wfile.write(
                b'data: {"choices":[],"usage":{"prompt_tokens":3,'
                b'"completion_tokens":1}}\n\ndata: [DONE]\n\n'
            )

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            thread.join()


def _docker(*args):
    return subprocess.CompletedProcess(args, 0, "{}" if args[0] == "info" else "", "")


def test_harbor_starter_and_preflight(tmp_path, monkeypatch):
    path = tmp_path / "local.phai"
    assert cli.main(["init", str(path)]) == 0
    calls = []

    async def trial(payload):
        calls.append(payload)
        return {
            "score": float(payload["config"]["harness"]["agent"] == "oracle"),
            "network_enforcement": "internal",
        }

    monkeypatch.setattr(harbor_sandbox, "_worker", trial)
    with patch.object(harbor_sandbox, "_docker", side_effect=_docker) as docker:
        result = _invoke("self-check", "--local", path, "--output-dir", tmp_path / "out")
        assert result["network_enforcement"] == "internal"
        assert [p["config"]["harness"]["agent"] for p in calls] == ["oracle", "nop"]
        filters = [args.args[-1] for args in docker.call_args_list if "--filter" in args.args]
        assert filters == [f"label=phai.eval.run_id={result['run_id']}"] * 4
        task = tmp_path / "benchmark/hello/task.toml"
        with task.open("a") as stream:
            stream.write("[environment]\ngpus = 1\n")
        failed = _invoke(
            "self-check", "--local", path, "--output-dir", tmp_path / "gpu", expected=1
        )
        assert "Task hello requires 1 GPU(s)" in failed["error"]
        assert len(calls) == 2


def test_prebuilt_not_available(tmp_path):
    (tmp_path / "task.toml").write_text('[environment]\ndocker_image = "absent"\n')

    def unavailable(*args):
        if args[0] in ("image", "pull"):
            return subprocess.CompletedProcess(args, 1, "", "missing")
        return _docker(*args)

    with (
        patch.object(harbor_sandbox, "_docker", side_effect=unavailable),
        pytest.raises(RuntimeError, match="image unavailable: absent"),
    ):
        harbor_sandbox.preflight({"hello": tmp_path})


def test_inline_key_and_failure_receipt(tmp_path, monkeypatch):
    path = _native(tmp_path)
    with path.open("a") as stream:
        stream.write(f'[model]\nname="mock"\nbase_url="http://localhost"\napi_key="{SECRET}"\n')
    _invoke("validate", "--local", path)
    assert "positive" in _invoke("run", "--local", path, "--concurrency", 0, expected=2)["error"]

    def fail(host, selected):
        key = host.config["models"]["agent"]["api_key"]
        assert key == SECRET
        raise RuntimeError("upstream error " + key)

    monkeypatch.setattr("phai_eval.runners.native_host.LocalNativeHost.run", fail)
    output = tmp_path / "failed"
    summary = _invoke("run", "--local", path, "--output-dir", output, expected=1)
    assert summary["error"] == "upstream error [REDACTED]"
    assert _invoke("status", output)["state"] == "failed"
    assert _invoke("results", output)["results"] == []
    assert (output / "attempts.jsonl").is_file()


def test_self_check_rejects_incorrect_primary_score(tmp_path):
    path = _native(tmp_path)
    entry = tmp_path / "package/run.py"
    entry.write_text(PACKAGE.replace('float(agent == "reference")', "0.5"))
    output = tmp_path / "wrong"
    summary = _invoke(
        "self-check", "--local", path, "--mode", "reference", "--output-dir", output, expected=1
    )
    assert "expected score 1" in summary["error"]
    assert _invoke("results", output)["results"][0]["matched"] is False


def test_failed_package_preserves_scored_results(tmp_path):
    path = _native(tmp_path)
    (tmp_path / "package/run.py").write_text(PACKAGE + "\nraise SystemExit(7)\n")
    output = tmp_path / "failure"
    summary = _invoke(
        "self-check",
        "--local",
        path,
        "--mode",
        "reference",
        "--output-dir",
        output,
        expected=1,
    )
    assert "code 7" in summary["error"]
    assert _invoke("results", output)["results"][0]["score"] == 1.0
