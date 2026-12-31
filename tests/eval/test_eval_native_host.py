import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from phai_eval.contracts.config.config_loading import load_config
from phai_eval.contracts.config.config_schema import Execution
from phai_eval.relay.capture import MODEL_CAPTURE_FILE
from phai_eval.relay.credentials import CredentialAndRedactionSource
from phai_eval.runners import native_evaluation, native_host
from phai_eval.runners.constants import PYPI_INDEX, RUN_LABEL
from phai_eval.runners.native_evaluation import LocalEvaluationContainer, evaluation_command
from phai_eval.runners.native_host import LocalNativeHost
from phai_eval.runners.native_trajectories import convert_exchanges
from phai_eval.sdk.constants import MODEL_RELAY_TOKEN_PREFIX
from phai_eval.sdk.exchanges import ExchangeRecorder, task_stream_timing
from phai_eval.sdk.wire_codec import CodecError, load_exchanges

_PACKAGE = """
import json
import os
import sys
from pathlib import Path
from phai_eval.sdk.atomic import atomic_json
from phai_eval.sdk.exchanges import ExchangeRecorder
from phai_eval.sdk.redaction import BLOCK_SIZE

spec = json.loads(Path(os.environ['PHAI_NATIVE_SPEC']).read_text())
out = Path(spec['output_dir'])
with (out / 'launches').open('a') as f:
    print(json.dumps([spec['selected_ids'], spec['concurrency'], os.environ['PYTHONPATH']]), file=f)
assert 'TEST_MODEL_KEY' not in os.environ
assert 'UV_INDEX_URL' not in os.environ
assert sys.executable == os.environ['PHAI_NATIVE_RUNTIME']
token = spec['models']['agent']['api_key']
print(token)
print(token, file=sys.stderr)
(out / "unsafe").symlink_to(os.environ["PHAI_NATIVE_SPEC"])
(out / "parent").symlink_to(out.parent, target_is_directory=True)
(out / "progress.json").write_text(" " * (BLOCK_SIZE - 1) + token)
os.mkfifo(out / "fifo")
rows = []
for task in spec['selected_ids']:
    samples = []
    for i in range(1, spec['kwargs']['samples_per_task'] + 1):
        recorder = ExchangeRecorder(out, task, i)
        request = {'model': 'stub', 'messages': [{'role': 'user', 'content': token}]}
        with recorder.call(request, role='judge') as call:
            call.response = {'choices': [{'message': {'content': 'judge'}}]}
        with recorder.call(request) as call:
            if spec['kwargs'].get('probe'):
                from urllib.request import Request, urlopen
                url = spec['models']['agent']['base_url'] + '/chat/completions'
                headers = {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}
                call.stream = True
                with urlopen(Request(url, json.dumps(request).encode(), headers), timeout=10) as r:
                    call.first_token()
                    call.response = json.load(r)
            else:
                call.response = {'choices': [{'message': {'content': 'answer'}}]}
        if spec['kwargs'].get('kill'):
            os.kill(os.getpid(), 9)
        samples.append({'sample_index': i, 'status': 'scored', 'metrics': {'quality': i % 2},
                        'execution_outcome': 'completed', 'trajectory': recorder.trajectory})
    rows.append({'task_id': task, 'samples': samples, 'note': token})
atomic_json(out / 'results.json', {'result_schema_version': 2, 'results': rows})
if spec['kwargs'].get('fail'):
    if os.environ['PHAI_CAPTURE'] == 'on':
        (out / 'trajectories/a/.sample-3.recording.json').write_text('invalid')
    sys.exit(7)
"""


def _fixture_host(root, *, fail=False):
    package = root / "package"
    benchmark = root / "benchmark"
    package.mkdir()
    benchmark.mkdir()
    (benchmark / "tasks.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tasks": [{"id": "a"}, {"id": "b"}, {"id": "omitted"}],
            }
        )
    )
    (package / "run.py").write_text(_PACKAGE)
    (package / "phai-harness.toml").write_text(
        """schema_version = 1
kind = "native"
version = "fixture"
[entry]
command = ["python", "run.py"]
[roles]
required = ["agent"]
[metrics]
schema_version = 1
sampling = { fixed = 2 }
[[metrics.scopes]]
primary = "quality"
score_type = "binary"
denominator = "all_tasks"
headline = [{ name = "pass", kind = "task_mean", value = "success" }]
"""
    )
    path = root / "run.phai"
    path.write_text(
        """[benchmark]
path = "benchmark"
[harness]
path = "package"
[harness.kwargs]
samples_per_task = 2
[model]
base_url = "http://127.0.0.1:1/v1"
name = "stub"
auth_env = "TEST_MODEL_KEY"
"""
    )
    config = load_config(path, require_identity=False)
    config["harness"]["kwargs"]["fail"] = fail
    return LocalNativeHost(config, CredentialAndRedactionSource(), root / "out", "run", 3)


def test_delta_trajectory_resume_and_timing(tmp_path):
    source = CredentialAndRedactionSource()
    secret = source.register("test-relay-credential")
    recorder = ExchangeRecorder(tmp_path, "task", 1)
    messages = [{"role": "user", "content": "q"}]
    for answer in ("a", "grade", "b"):
        role = "judge" if answer == "grade" else "agent"
        reply = {"role": "assistant", "content": answer}
        with recorder.call({"model": "m", "messages": messages}, role=role) as call:
            call.response = {"choices": [{"message": reply}]}
        if answer == "a":
            messages.extend([reply, {"role": "user", "content": secret}])
    timing = task_stream_timing(tmp_path, "task")
    assert timing["total_requests"] == 2
    raw = json.loads(recorder.path.read_text())
    assert all("request_delta" in item for item in raw[1:])
    assert load_exchanges(raw)[-1]["request"]["messages"] == messages
    assert task_stream_timing(tmp_path, "task") == timing
    resumed = ExchangeRecorder(tmp_path, "task", 1)
    assert resumed.exchanges == recorder.exchanges
    assert json.loads(recorder.path.read_text()) == raw
    convert_exchanges(tmp_path, source, "test", "1")
    text = (tmp_path / recorder.relative).read_text()
    assert secret not in text and "request_delta" not in text
    assert [(s["source"], s["message"]) for s in json.loads(text)["steps"]] == [
        ("user", "q"),
        ("agent", "a"),
        ("user", "[REDACTED]"),
        ("agent", "b"),
    ]
    with resumed.call({"messages": messages}) as call:
        call.response = {}
    assert ExchangeRecorder(tmp_path, "task", 1).exchanges == resumed.exchanges
    raw[-1]["request_delta"]["base_seq"] = 1
    recorder.path.write_text(json.dumps(raw))
    with pytest.raises(CodecError):
        ExchangeRecorder(tmp_path, "task", 1)


def test_native_one_process_and_sample_scores(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_MODEL_KEY", "provider-key-for-test")
    monkeypatch.setenv("UV_INDEX_URL", "https://unwanted.invalid")
    monkeypatch.setenv("PYTHONPATH", "foreign-source")
    host = _fixture_host(tmp_path)
    document = host.run(["b", "a"])
    out = host.run_dir
    launches = (out / "launches").read_text().splitlines()
    assert len(launches) == 1
    assert json.loads(launches[0]) == [
        ["b", "a"],
        3,
        str(Path(native_host.__file__).resolve().parents[2]),
    ]
    assert document["metrics"]["overall"]["coverage"]["scored_samples"] == 4
    assert document["headline"][0]["value"] == 0.5
    assert [row["score"] for row in document["results"]] == [0.5, 0.5]
    for path in out.rglob("*"):
        if path.is_file():
            assert "provider-key-for-test" not in path.read_text()
            assert MODEL_RELAY_TOKEN_PREFIX not in path.read_text()
    assert not list(out.rglob("package.json"))
    assert not any((out / name).exists() for name in ["parent", "unsafe", "fifo"])
    assert (out / "progress.json").read_text().strip() == "[REDACTED]"
    assert len(list(out.glob("trajectories/*/sample-*.json"))) == 4
    trajectory = json.loads((out / "trajectories/b/sample-2.json").read_text())
    assert trajectory["schema_version"].startswith("ATIF-")
    assert [step["message"] for step in trajectory["steps"]] == ["[REDACTED]", "answer"]


def test_nonzero_package_keeps_other_trajectories(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_MODEL_KEY", "provider-key-for-test")
    host = _fixture_host(tmp_path, fail=True)
    with pytest.raises(RuntimeError, match="exited with code 7"):
        host.run(["a"])
    assert (host.run_dir / "trajectories/a/sample-1.json").is_file()
    assert not (host.run_dir / "trajectories/a/sample-3.json").exists()
    assert not list(host.run_dir.rglob("package.json"))
    assert (host.run_dir / "progress.json").read_text().strip() == "[REDACTED]"


def test_frozen_sync_uses_an_isolated_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("UV_INDEX_URL", "https://unwanted.invalid")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "unrelated")
    monkeypatch.setenv("UV_OFFLINE", "1")
    calls = []

    def sync(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", sync)
    python = native_host._runtime(tmp_path, {"kind": "uv"}, tmp_path)
    ((command, kwargs),) = calls
    assert command[:3] == ["uv", "sync", "--frozen"]
    assert PYPI_INDEX in command
    assert "UV_INDEX_URL" not in kwargs["env"]
    assert kwargs["env"]["UV_OFFLINE"] == "1"
    assert kwargs["env"]["UV_PROJECT_ENVIRONMENT"] == str(tmp_path / "venv")
    assert python == str(tmp_path / "venv/bin/python")


def test_evaluation_docker_is_offline_and_rootless(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "unix:///run/test.sock")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "upstream-key")
    image = "sha256:" + "1" * 64
    calls = []

    def docker(*args, env, **kwargs):
        calls.append(args)
        assert "OPENAI_API_KEY" not in env
        return {
            "build": image,
            "image": json.dumps([{"Config": {}, "Id": image}]),
            "info": '{"SecurityOptions": ["name=rootless"], "NCPU": 2}',
            "ps": "owned",
            "rm": "",
        }[args[0]]

    monkeypatch.setattr(native_evaluation, "_docker", docker)
    benchmark = tmp_path / "benchmark"
    private = tmp_path / "private"
    for directory in (benchmark, private):
        directory.mkdir()
    container = LocalEvaluationContainer(tmp_path, benchmark, tmp_path, private, Execution(), "abc")
    evaluation = container.prepare("Dockerfile")
    assert evaluation["launcher"][-1] == "--"
    spec = json.loads(Path(evaluation["launcher"][-2]).read_text())
    command = evaluation_command(spec, "name", ["python", "-m", "score"])
    assert command[command.index("--network") + 1] == "none"
    assert command[command.index("--cpus") + 1] == "2"
    assert command[command.index("--user") + 1] == "0:0"
    assert "--read-only" in command and "--privileged" not in command
    assert "--env" not in command and "--env-file" not in command
    assert f"{RUN_LABEL}=abc" in command
    assert command.count("--mount") == 3
    assert sum(arg.endswith(",readonly") for arg in command) == 2
    assert "upstream-key" not in json.dumps(spec)
    assert os.environ["DOCKER_HOST"] == spec["docker_env"]["DOCKER_HOST"]
    with pytest.raises(ValueError, match="must not overlap"):
        evaluation_command({**spec, "benchmark_dir": spec["output_dir"]}, "name", ["score"])
    container.cleanup()
    assert calls[-1] == ("rm", "--force", "owned")


def test_worker_runtime_imports_src_layout_package(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_MODEL_KEY", "provider-key-for-test")
    monkeypatch.setenv("PYTHONPATH", "foreign-source")
    host = _fixture_host(tmp_path)
    package = tmp_path / "package"
    src = package / "src"
    src.mkdir()
    (src / "sample_module.py").write_text("value = 42\n")
    entry = package / "run.py"
    entry.write_text("import sample_module\nassert sample_module.value == 42\n" + _PACKAGE)
    host.run(["a"])
    launch = json.loads((host.run_dir / "launches").read_text())
    assert launch[2].split(os.pathsep) == [
        str(Path(native_host.__file__).resolve().parents[2]),
        str(src),
    ]


@pytest.mark.parametrize("outcome", ["success", "failure", "kill"])
def test_capture_off_keeps_native_timing_after_subprocess_exit(tmp_path, monkeypatch, outcome):
    # The private directory disappears when run() returns. Inspect it before cleanup.
    publish = native_host._publish

    def check_staging(staging, output, source):
        assert not list(staging.parent.rglob(MODEL_CAPTURE_FILE))
        publish(staging, output, source)

    monkeypatch.setattr(native_host, "_publish", check_staging)

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                b'{"choices":[{"message":{"content":"answer"}}],'
                b'"usage":{"prompt_tokens":5,"completion_tokens":4,"total_tokens":9}}'
            )

    monkeypatch.setenv("TEST_MODEL_KEY", "provider-key-for-test")
    host = _fixture_host(tmp_path, fail=outcome == "failure")
    host.config.setdefault("execution", {})["capture"] = "off"
    host.config["harness"]["kwargs"].update(probe=True, kill=outcome == "kill")
    with HTTPServer(("127.0.0.1", 0), Upstream) as server:
        host.config["model"]["base_url"] = f"http://127.0.0.1:{server.server_port}/v1"
        worker = threading.Thread(target=server.serve_forever, args=(0.02,))
        worker.start()
        try:
            if outcome == "success":
                report = host.run(["a"])
            else:
                code = -9 if outcome == "kill" else 7
                with pytest.raises(
                    native_host.PackageFailure, match=f"exited with code {code}"
                ) as exc:
                    host.run(["a"])
                report = exc.value.report
        finally:
            server.shutdown()
            worker.join()

    out = host.run_dir
    assert not list(out.rglob(MODEL_CAPTURE_FILE))
    assert not list(out.rglob("*.recording.json"))
    assert not list(out.rglob("*.timing.json"))
    assert not list(out.rglob("sample-*.json"))
    if outcome == "kill":
        assert report is None
        timing = json.loads((out / "stream-timings.json").read_text())["a"]
    else:
        assert report["tokens"]["completion"] == 8
        row = report["results"][0]
        assert row["score"] == 0.5
        assert all(sample["trajectory"] is None for sample in row["samples"])
        timing = row["stream_timing"]
    assert (
        timing["total_requests"] == timing["streamed_requests"] == (1 if outcome == "kill" else 2)
    )
    assert timing["ttft_p50_ms"] is not None and timing["decode_tps_p50"] is not None
