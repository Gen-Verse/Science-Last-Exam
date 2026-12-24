"""Offline scoring launcher for native packages."""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

from phai_eval.contracts.images.dockerfile import dockerfile_arg_names
from phai_eval.contracts.packages.task_discovery import safe_relative
from phai_eval.runners.build_args import build_args
from phai_eval.runners.constants import RUN_LABEL
from phai_eval.sdk.atomic import atomic_json
from phai_eval.sdk.primitives import read_regular_json

_PATHS = {"benchmark": "/phai/input", "generated": "/phai/generated", "output": "/phai/output"}
_IMAGE = re.compile(r"sha256:[0-9a-f]{64}")


def _docker(*args, env, timeout=60):
    result = subprocess.run(
        ["docker", *args], env=env, capture_output=True, text=True, timeout=timeout
    )
    if result.returncode:
        raise RuntimeError(f"Docker {args[0]} failed: {result.stderr[-1000:]}")
    return result.stdout.strip()


class LocalEvaluationContainer:
    def __init__(self, package, benchmark, output, private, execution, run_id):
        self.package = package
        self.benchmark = benchmark
        self.output = output
        self.private = private
        self.execution = execution
        self.run_id = run_id

    def prepare(self, reference):
        host = {
            key: os.environ[key]
            for key in ("PATH", "HOME", "XDG_RUNTIME_DIR", "DOCKER_HOST", "DOCKER_CONTEXT")
            if key in os.environ
        }
        endpoint = host.get("DOCKER_HOST")
        if not endpoint or host.get("DOCKER_CONTEXT"):
            endpoint = _docker(
                "context", "inspect", "--format", "{{.Endpoints.docker.Host}}", env=host
            )
        if not endpoint.startswith("unix://"):
            raise ValueError("local scoring requires a local Docker socket")
        # An empty CLI config prevents automatic injection of user proxy credentials.
        docker_config = self.private / "docker"
        docker_config.mkdir()
        env = {"PATH": host["PATH"], "DOCKER_HOST": endpoint, "DOCKER_CONFIG": str(docker_config)}
        self.env = env
        if "@sha256:" in reference:
            if reference.startswith("-"):
                raise ValueError("invalid evaluation image")
            _docker("pull", reference, env=env, timeout=1800)
            image = reference
        else:
            dockerfile = safe_relative(self.package, reference)
            requested = (
                dockerfile_arg_names(dockerfile.read_text()) if dockerfile.is_file() else set()
            )
            args, values = build_args(requested)
            image = _docker(
                "build",
                "--quiet",
                *args,
                "-f",
                str(dockerfile),
                str(self.package),
                env={**env, **values},
                timeout=1800,
            )
        observed = json.loads(_docker("image", "inspect", image, env=env))[0]
        if observed["Config"].get("Volumes") or not _IMAGE.fullmatch(observed["Id"]):
            raise ValueError("evaluation requires a fixed image without extra volumes")
        daemon = json.loads(_docker("info", "--format", "{{json .}}", env=env))
        # In a rootless daemon container uid 0 maps to the caller, who owns mode-0600 inputs.
        rootless = "name=rootless" in (daemon.get("SecurityOptions") or [])
        user = "0:0" if rootless else f"{os.getuid()}:{os.getgid()}"
        generated = self.output / "generated-input"
        graded = self.output / "evaluation-output"
        evidence = self.output / "evaluation-evidence"
        for path in (generated, graded, evidence):
            path.mkdir(mode=0o700)
        spec = {
            "image": observed["Id"],
            "run_id": self.run_id,
            "docker_env": env,
            "user": user,
            "cpu_cores": min(self.execution.cpu_cores, daemon["NCPU"]),
            "memory_mb": self.execution.memory_mb,
            "benchmark_dir": str(self.benchmark.resolve()),
            "input_dir": str(generated),
            "output_dir": str(graded),
            "evidence_dir": str(evidence),
        }
        path = self.private / "evaluation.json"
        atomic_json(path, spec)
        return {
            "image": spec["image"],
            "input_dir": str(generated),
            "output_dir": str(graded),
            "paths": _PATHS,
            "launcher": [
                sys.executable,
                "-m",
                "phai_eval.runners.native_evaluation",
                "--spec",
                str(path),
                "--",
            ],
        }

    def cleanup(self):
        # A terminated launcher may not have reached its own timeout handler.
        pending = _docker(
            "ps",
            "-aq",
            "--filter",
            f"label={RUN_LABEL}={self.run_id}",
            "--filter",
            "name=^/phai-evaluation-",
            env=self.env,
        )
        if pending:
            _docker("rm", "--force", *pending.splitlines(), env=self.env)


def evaluation_command(spec, name, argv):
    if not argv or not _IMAGE.fullmatch(spec["image"]):
        raise ValueError("evaluation requires a command and a fixed image")
    args = [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "--label",
        f"{RUN_LABEL}={spec['run_id']}",
        "--pull",
        "never",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        spec["user"],
        "--cpus",
        str(spec["cpu_cores"]),
        "--memory",
        f"{spec['memory_mb']}m",
        "--pids-limit",
        "256",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=256m",
        "--workdir",
        _PATHS["output"],
        "--entrypoint",
        argv[0],
    ]
    roots = []
    for key, destination in (
        ("benchmark_dir", _PATHS["benchmark"]),
        ("input_dir", _PATHS["generated"]),
        ("output_dir", _PATHS["output"]),
    ):
        path = Path(spec[key])
        if not path.is_dir() or path.resolve() != path or "," in str(path):
            raise ValueError("evaluation mount requires a canonical directory")
        if any(path.is_relative_to(p) or p.is_relative_to(path) for p in roots):
            raise ValueError("evaluation directories must not overlap")
        roots.append(path)
        mode = "" if key == "output_dir" else ",readonly"
        args.extend(["--mount", f"type=bind,src={path},dst={destination}{mode}"])
    return [*args, spec["image"], *argv[1:]]


def evaluate(spec, argv, timeout):
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("evaluation timeout must be positive")
    name = "phai-evaluation-" + uuid.uuid4().hex
    command = evaluation_command(spec, name, argv)
    evidence = Path(spec["evidence_dir"]) / f"{name}.json"
    record = {"command": command, "timeout_seconds": timeout}
    atomic_json(evidence, record)
    try:
        result = subprocess.run(command, env=spec["docker_env"], timeout=timeout)
    except BaseException:
        subprocess.run(["docker", "rm", "--force", name], env=spec["docker_env"], timeout=30)
        raise
    atomic_json(evidence, {**record, "returncode": result.returncode})
    return result.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=3600)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    argv = args.command[1:] if args.command[:1] == ["--"] else args.command
    try:
        return evaluate(read_regular_json(args.spec), argv, args.timeout)
    except subprocess.TimeoutExpired:
        print("evaluation failed: TimeoutError", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
