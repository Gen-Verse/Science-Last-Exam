"""A bounded set of process-isolated Docker trials for one local run."""

import asyncio
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from phai_eval.contracts.models.model_configs import models_from
from phai_eval.contracts.models.model_routing import routing_env_key
from phai_eval.contracts.packages.gpu_passthrough import task_gpu_count
from phai_eval.contracts.packages.harbor_samples import samples, samples_per_task
from phai_eval.contracts.packages.task_discovery import discover_tasks, safe_relative
from phai_eval.metrics.metric_context import (
    freeze_metric_context,
    resolve_metric_contract,
    task_contexts,
)
from phai_eval.relay.credentials import CredentialAndRedactionSource
from phai_eval.runners.constants import RUN_LABEL
from phai_eval.runners.gui_controller import controller_environment
from phai_eval.runners.report import local_report
from phai_eval.runners.uv_runtime import harbor_python
from phai_eval.sdk.atomic import atomic_json


def _docker(*args):
    try:
        return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=600)
    except FileNotFoundError:
        raise RuntimeError(
            "Docker CLI unavailable. Install Docker with the Compose plugin."
        ) from None


def _require(*args):
    result = _docker(*args)
    if result.returncode:
        raise RuntimeError(f"docker {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _check_gpu(task_id, count, runtimes):
    if count <= 0:
        return
    if "nvidia" in runtimes:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            probe = subprocess.run(["nvidia-smi", "-L"], text=True, capture_output=True, timeout=10)
            if (
                not probe.returncode
                and sum(line.startswith("GPU ") for line in probe.stdout.splitlines()) >= count
            ):
                return
    raise RuntimeError(
        f"Task {task_id} requires {count} GPU(s). Check Docker's nvidia runtime and nvidia-smi."
    )


def _load_compose(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        import yaml
    except ModuleNotFoundError:
        return json.loads(path.read_text())
    return yaml.safe_load(path.read_text()) or {}


def _merge_toml_gpus(current: object, raw: object) -> object:
    if raw is None:
        return current
    if type(current) is int and current >= 0 and type(raw) is int and raw >= 0:
        return max(current, raw)
    return raw if current is None or (type(current) is int and current >= 0) else current


def _task_gpu_count(directory: Path) -> int:
    env_gpus: object = None
    verifier_gpus: object = None
    extra_gpus: object = None
    for name in ("task.toml", "phai.toml"):
        path = directory / name
        if not path.is_file():
            continue
        declaration = tomllib.loads(path.read_text())
        env_gpus = _merge_toml_gpus(env_gpus, declaration.get("environment", {}).get("gpus"))
        verifier_gpus = _merge_toml_gpus(
            verifier_gpus,
            declaration.get("verifier", {}).get("environment", {}).get("gpus"),
        )
        for section in (declaration, declaration.get("resources", {})):
            extra_gpus = _merge_toml_gpus(extra_gpus, section.get("gpus"))
    agent = task_gpu_count(env_gpus, _load_compose(directory / "environment/docker-compose.yaml"))
    verifier = task_gpu_count(verifier_gpus, _load_compose(directory / "tests/docker-compose.yaml"))
    extra = task_gpu_count(extra_gpus, None)
    return max(agent, verifier, extra)


def preflight(tasks):
    runtimes = json.loads(_require("info", "--format", "{{json .Runtimes}}")) or {}
    _require("compose", "version")
    images = {}
    for task_id, directory in tasks.items():
        _check_gpu(task_id, _task_gpu_count(directory), runtimes)
        for name in ("task.toml", "phai.toml"):
            path = directory / name
            if not path.exists():
                continue
            declaration = tomllib.loads(path.read_text())
            for section in (
                declaration,
                declaration.get("environment", {}),
                declaration.get("resources", {}),
            ):
                if image := section.get("docker_image"):
                    images[image] = task_id
    for image, task_id in images.items():
        if _docker("image", "inspect", "--", image).returncode:
            pull = _docker("pull", "--", image)
            if pull.returncode:
                raise RuntimeError(
                    f"Task {task_id} image unavailable: {image}. {pull.stderr.strip()}"
                )


def _teardown_race(resource, line):
    message = line.lower()
    if resource == "container":
        return any(
            text in message
            for text in ("no such container", "already in progress", "dead or marked for removal")
        )
    return (
        resource == "network"
        and "network" in message
        and ("not found" in message or "active endpoints" in message)
    )


def _removal_errors(stderr):
    lines = [line.strip() for line in stderr.splitlines()]
    lines = [line for line in lines if line and not line.startswith("WARNING:")]
    if len(lines) > 1 and re.fullmatch(r"exit status \d+", lines[-1]):
        lines.pop()
    return lines


def _sweep_resource(resource, label, *, ls_flags=(), rm_flags=()):
    listing = (resource, "ls", "-q", *ls_flags, "--filter", label)
    ids = _require(*listing).split()
    # Probe auto-removal and Compose teardown can outlive their clients.
    # Only a fresh label query establishes that cleanup is complete.
    for delay in (0.1, 0.2, 0.4, 0.8, 1.6, 3.2, 5.0, 5.0, 5.0):
        if not ids:
            return
        command = (resource, "rm", *rm_flags, *ids)
        result = _docker(*command)
        if result.returncode:
            error = result.stderr.strip()
            lines = _removal_errors(error)
            if not lines or not all(_teardown_race(resource, line) for line in lines):
                raise RuntimeError(f"docker {' '.join(command)} failed: {error}")
        if not _require(*listing).strip():
            return
        time.sleep(delay)
        ids = _require(*listing).split()
    if ids:
        raise RuntimeError(
            f"Docker {resource} cleanup incomplete for {label}: {' '.join(ids)}. "
            f"{result.stderr.strip()}"
        )


def sweep(run_id):
    label = f"label={RUN_LABEL}={run_id}"
    _sweep_resource("container", label, ls_flags=("-a",), rm_flags=("--force",))
    _sweep_resource("network", label)


def worker_main(run_trial):
    payload = json.load(sys.stdin)
    config = payload["config"]
    source = CredentialAndRedactionSource()
    for model in models_from(config).values():
        source.register(model.get("api_key"))
    directory = Path(payload["trial_dir"])
    try:
        receipt = run_trial(
            config,
            source,
            payload["run_id"],
            directory,
            Path(payload["task_dir"]),
            payload["task_id"],
        )
    except Exception as exc:  # noqa: BLE001 - emit only scrubbed diagnostics across the process boundary
        receipt = {"error": str(exc) or type(exc).__name__}
    atomic_json(directory / "receipt.json", source.redact_json(receipt))
    return int("error" in receipt)


async def _worker(payload):
    # Only the private pipe carries model credentials. Third-party loggers may
    # emit raw tokens, so the worker publishes its own sanitized receipt.
    env = {
        key: value
        for key, value in os.environ.items()
        if not routing_env_key(key)
        and not key.startswith(
            (
                "PHAI_JUDGE_",
                "CODEX_",
                "CLAUDE_",
                "SCIENTIFIC_GUI_",
                "SCIENTIFIC_SOFTWARE_OPERATION_",
            )
        )
    }
    for model in models_from(payload["config"]).values():
        if name := model.get("auth_env"):
            env.pop(name, None)
    env.update(payload.pop("controller_env", {}))
    roots = [str(Path(__file__).resolve().parents[2])]
    if env.get("PYTHONPATH"):
        roots.append(env["PYTHONPATH"])
    env.update(PYTHONPATH=os.pathsep.join(roots), PYTHONNOUSERSITE="1")
    process = await asyncio.create_subprocess_exec(
        payload.pop("python", sys.executable),
        "-m",
        "phai_eval.runners.harbor_worker",
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=env,
    )
    try:
        await process.communicate(json.dumps(payload).encode())
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
    path = Path(payload["trial_dir"]) / "receipt.json"
    if not path.exists():
        return {"error": f"Harbor worker exited {process.returncode} without a receipt"}
    return json.loads(path.read_text())


@dataclass
class LocalDockerSandbox:
    config: dict
    source: CredentialAndRedactionSource
    run_dir: Path
    run_id: str
    concurrency: int

    async def _trials(self, tasks, python, controller_env):
        limit = asyncio.Semaphore(self.concurrency)

        async def trial(identity, path):
            async with limit:
                directory = self.run_dir / "trials" / identity["task_id"]
                directory.mkdir(parents=True, mode=0o700)
                receipt = await _worker(
                    dict(
                        config=self.config,
                        python=python,
                        controller_env=controller_env,
                        run_id=self.run_id,
                        task_id=identity["task_id"],
                        trial_dir=str(directory),
                        task_dir=str(path),
                    )
                )
                # Scalar-only local workers predate full Harbor result receipts.
                if (
                    "result" not in receipt
                    and receipt.get("score") is not None
                    and not receipt.get("error")
                ):
                    receipt["result"] = {
                        "verifier_result": {"rewards": {"reward": receipt["score"]}}
                    }
                return {**receipt, **identity}

        return await asyncio.gather(
            *(
                trial(identity, path)
                for task_id, path in tasks.items()
                for identity in samples(task_id, samples_per_task(self.config))
            )
        )

    def run(self, selected_ids):
        benchmark = self.config["benchmark"]
        root = Path(benchmark["path"])
        entries = discover_tasks(root, benchmark.get("manifest"))
        paths = {row["id"]: safe_relative(root, row["path"]) for row in entries}

        contract, origin = resolve_metric_contract(self.config, root)
        if contract:
            selected = {**self.config, "benchmark": {**benchmark, "tasks": selected_ids}}
            contexts = freeze_metric_context(contract, selected, root)
        else:
            contexts = [
                {"task_id": key, **value} for key, value in task_contexts(entries, root).items()
            ]
        tasks = {key: paths[key.partition("#")[0]] for key in selected_ids}
        controller_env = controller_environment(self.config, self.source)
        preflight(tasks)
        for model in models_from(self.config).values():
            if name := model.get("auth_env"):
                model["api_key"] = self.source.get(name)
        python = harbor_python(self.config["harness"])
        try:
            rows = asyncio.run(self._trials(tasks, python, controller_env))
        finally:
            sweep(self.run_id)
        enforcement = sorted(
            {r["network_enforcement"] for r in rows if r.get("network_enforcement")}
        )
        metadata = {entry["id"]: entry.get("metadata", {}) for entry in entries}
        for row in rows:
            row.setdefault("metadata", metadata[row.get("benchmark_task_id", row["task_id"])])
        document = local_report(self.config, rows, contract, origin, contexts)
        document["network_enforcement"] = enforcement[0] if len(enforcement) == 1 else enforcement
        if error := next((r["error"] for r in rows if r.get("error")), None):
            document["error"] = error
        return document
