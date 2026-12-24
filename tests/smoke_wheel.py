"""Run from the copied example tree using the wheel environment's Python."""

import argparse
import json
import os
import re
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

PHAI = Path(sys.executable).with_name("phai")
SECRET = os.environ["SYNTHETIC_CI_KEY"]


class Model(BaseHTTPRequestHandler):
    def do_POST(self):
        if (
            self.path != "/v1/chat/completions"
            or self.headers.get("Authorization") != f"Bearer {SECRET}"
        ):
            self.send_error(403)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["stream"]
        prompt = body["messages"][-1]["content"]
        if "sensor_readings.csv" in prompt:
            assert "reading,reference" in prompt
            answer = '{"slope":2.0,"intercept":1.0}'
        else:
            assert body["max_tokens"] == 512
            match = re.search(r"^([A-D])\) (?:4 m/s|Carbon dioxide)$", prompt, re.M)
            assert match, prompt
            answer = f"Answer: {match[1]}"
        # Echo the probe in metadata so the saved upstream body must actually be redacted.
        chunk = {
            "id": SECRET,
            "object": "chat.completion.chunk",
            "model": body["model"],
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": answer},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
        }
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())


def phai(*args, cwd=None):
    print(PHAI, *args, flush=True)
    process = subprocess.run([PHAI, *args], cwd=cwd, text=True, stdout=subprocess.PIPE)
    if process.returncode:
        print(process.stdout)
        process.check_returncode()
    return json.loads(process.stdout)


def trajectory(path):
    data = json.loads(path.read_text())
    assert data["schema_version"].startswith("ATIF-") and data["steps"]
    print(path, data["schema_version"])


def exercise(kind, url):
    recipe = Path(f"examples/{kind}-smoke.phai").resolve()
    checks = Path(f"{kind}-checks")
    run = Path(f"{kind}-run").resolve()
    assert phai("validate", recipe)["valid"]
    phai("self-check", recipe, "--output-dir", checks)
    rows = phai("results", checks)["results"]
    assert {(r["mode"], r["score"]) for r in rows} == {("reference", 1), ("empty", 0)}
    print(kind, "reference 1, empty 0")
    overrides = ["--set", f"model.base_url={url}"]
    cwd = None
    if kind == "harbor":
        cwd = recipe.with_suffix("")
        overrides.extend(
            [
                "--set",
                'harness={"agent":"mock_agent:SmokeAgent"}',
                "--set",
                "model.provider=openai-chat",
                "--set",
                "model.name=smoke",
                "--set",
                "model.auth_env=OPENAI_API_KEY",
            ]
        )
    phai("run", recipe, "--output-dir", run, *overrides, cwd=cwd)
    assert phai("status", run)["state"] == "success"
    results = phai("results", run)
    assert results == json.loads((run / "results.json").read_text())
    assert json.loads((run / "summary.json").read_text())["state"] == "success"
    if kind == "native":
        assert results["headline"][0]["value"] == 1.0
        assert len(results["results"]) == 2
        for task in ("cart-speed", "leaf-gas"):
            trajectory(run / "trajectories" / task / "sample-1.json")
        capture_dir = run
    else:
        assert results["metrics"]["mean_score"] == 1.0
        capture_dir = run / "trials/linear-fit-calibration"
        trajectory(capture_dir / "trajectory.json")
    calls = (capture_dir / ".phai-model-capture.jsonl").read_text().splitlines()
    assert len(calls) == len(results["results"])
    for line in calls:
        call = json.loads(line)
        upstream = call["upstream"]
        assert call["role"] == "agent" and upstream["status"] == 200
        assert upstream["complete"] is True and upstream["stream"] is True
        assert upstream.get("body_format") == "assembled_json"
        body = json.loads(upstream["body"])
        assert body["choices"][0]["finish_reason"] == "stop"
        assert body["id"] == "[REDACTED]"
    for path in run.rglob("*"):
        if path.is_file():
            assert SECRET.encode() not in path.read_bytes(), path
    print(kind, "score 1.0,", len(calls), "completed relay calls, no leaked key")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--native-only", action="store_true")
    args = parser.parse_args()
    os.environ["OPENAI_API_KEY"] = SECRET
    del os.environ["SYNTHETIC_CI_KEY"]
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/v1"
            exercise("native", url)
            if not args.native_only:
                exercise("harbor", url)
        finally:
            server.shutdown()


if __name__ == "__main__":
    main()
