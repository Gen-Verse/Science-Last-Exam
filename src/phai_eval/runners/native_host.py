"""Run a native package once for the selected task IDs."""

import logging
import os
import stat
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

from phai_eval.contracts.config.config_schema import Execution
from phai_eval.contracts.config.native_contract import describe_native
from phai_eval.contracts.models.model_capabilities import resolve_capabilities
from phai_eval.contracts.models.model_configs import models_from
from phai_eval.contracts.models.model_protocols import get_protocol
from phai_eval.contracts.models.model_routing import model_url_key, routing_env_key
from phai_eval.contracts.packages.native_parameters import benchmark_parameters
from phai_eval.metrics.metric_context import freeze_metric_context, resolve_metric_contract
from phai_eval.metrics.native_results import result_receipt, validate_results
from phai_eval.relay.capture import MODEL_CAPTURE_FILE
from phai_eval.relay.credentials import CredentialAndRedactionSource
from phai_eval.relay.server import ModelRelay
from phai_eval.runners.native_evaluation import LocalEvaluationContainer
from phai_eval.runners.native_trajectories import convert_exchanges
from phai_eval.runners.report import local_report
from phai_eval.runners.uv_runtime import _environment, sync_environment
from phai_eval.sdk.atomic import atomic_json
from phai_eval.sdk.exchanges import task_stream_timing
from phai_eval.sdk.primitives import kill_group, read_regular_json
from phai_eval.sdk.redaction import publish_output
from phai_eval.sdk.subprocess_output import OutputThreads

_SOURCE = Path(__file__).resolve().parents[2]


def _runtime(package, runtime, private):
    if runtime["kind"] != "uv":
        return sys.executable
    # Keep the user's environment and the package's own checkout untouched.
    environment = private / "venv"
    return sync_environment(package, runtime, environment)


class PackageFailure(RuntimeError):
    """A nonzero exit remains a failure even if the package finished scoring."""

    report: dict | None = None


def _package_process(command, package, python, path, output, source, *, runtime, capture):
    if command[0] in {"python", "python3"}:
        command = [python, *command[1:]]
    env = _environment()
    roots = [_SOURCE]
    if runtime == "worker" and (package / "src").is_dir():
        roots.append(package / "src")
    env.update(
        PATH=os.pathsep.join((str(Path(python).parent), env["PATH"])),
        PYTHONPATH=os.pathsep.join(map(str, roots)),
        PYTHONNOUSERSITE="1",
        PYTHONDONTWRITEBYTECODE="1",
        PHAI_NATIVE_SPEC=str(path),
        PHAI_NATIVE_RUNTIME=python,
        PHAI_CAPTURE=capture,
    )
    process = subprocess.Popen(
        command,
        cwd=package,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    def stop():
        kill_group(process.pid)

    streams = OutputThreads(
        process,
        (output / "stdout.log", output / "stderr.log"),
        source.secrets(),
        stop,
        output_limit=65536,
    )
    try:
        code = process.wait()
    finally:
        stop()
        process.wait()
        streams.join()
    if code:
        raise PackageFailure(f"native package exited with code {code}; see stderr.log")


def _publish(staging, output, source):
    """Only regular files from the completed package cross into the run."""
    reserved = {
        "summary.json",
        "results.json",
        "status.json",
        "attempts.jsonl",
        "native-results.json",
        "stream-timings.json",
        MODEL_CAPTURE_FILE,
        "stdout.log",
        "stderr.log",
    }
    for directory, _, files, parent in os.fwalk(staging):
        for name in files:
            relative = (Path(directory) / name).relative_to(staging)
            if (
                relative.parts[0] in reserved
                or name.endswith((".recording.json", ".timing.json"))
                or name.startswith(".sample-")
                and name.endswith(".tmp")
            ):
                continue
            if source.redact(str(relative)) != str(relative):
                continue
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                continue
            target = output / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                publish_output(stream, target, secrets=source.secrets())


def _parameters(value, *, env=False):
    """Keep connection settings exclusively in role-bound routes."""
    if isinstance(value, list):
        return [_parameters(item, env=env) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        upper = key.upper()
        if model_url_key(key) or upper in {"API_KEY", "AUTH_ENV"} or routing_env_key(key):
            continue
        if env and (upper.endswith("_KEY") or "TOKEN" in upper or "SECRET" in upper):
            continue
        result[key] = _parameters(item, env=upper == "ENV")
    return result


def _package_options(config, declaration):
    kwargs, _, _ = resolve_capabilities(
        config["harness"], models_from(config), kwargs=declaration["kwargs"]
    )
    kwargs = _parameters(kwargs)
    overrides = _parameters(config["benchmark"].get("overrides", {}))
    if declaration.get("parameter_delivery", {}).get("benchmark_args"):
        for key in benchmark_parameters(declaration):
            if key in kwargs:
                overrides.setdefault(key, kwargs.pop(key))
        return kwargs, overrides
    return {**kwargs, **overrides}, {}


def _routes(relay, models):
    return {
        role: {
            "base_url": relay.base_url.removesuffix(
                get_protocol(model.get("provider", "openai-chat")).forbidden_suffix
            ),
            "api_key": relay.mint_token(role),
            "name": model["name"],
            "provider": model.get("provider", "openai-chat"),
            "source_base_url": model["base_url"],
            "extra_body": model.get("extra_body", {}),
        }
        for role, model in models.items()
    }


def _scores(document, selected, declaration, config, contract, origin, tasks, relays, timings):
    headline = declaration.get("headline")
    rows = validate_results(document, selected, headline=headline)
    receipts = [
        result_receipt(
            {
                **row,
                "result_schema_version": document.get("result_schema_version", 1),
                "stream_timing": timings[row["task_id"]],
            }
        )
        for row in rows
    ]
    return local_report(config, receipts, contract, origin, tasks, headline=headline, relays=relays)


@dataclass
class LocalNativeHost:
    config: dict
    source: CredentialAndRedactionSource
    run_dir: Path
    run_id: str
    concurrency: int

    def run(self, selected_ids):
        harness = self.config["harness"]
        declaration = describe_native(harness)
        package = Path(harness["path"]).resolve()
        benchmark = Path(self.config["benchmark"]["path"]).resolve()
        contract, origin = resolve_metric_contract(self.config, benchmark, package)
        selected = {**self.config["benchmark"], "tasks": selected_ids}
        tasks = (
            freeze_metric_context(
                contract, {**self.config, "benchmark": selected}, benchmark, package
            )
            if contract
            else []
        )
        self.run_dir = self.run_dir.resolve()
        self.run_dir.mkdir(exist_ok=True, parents=True, mode=0o700)
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            staging = private / "output"
            staging.mkdir()
            spec = self._spec(declaration, selected_ids, benchmark, staging)
            container = None
            if reference := declaration.get("evaluation", {}).get("container"):
                container = LocalEvaluationContainer(
                    package,
                    benchmark,
                    staging,
                    private,
                    Execution.model_validate(self.config.get("execution", {})),
                    self.run_id,
                )
                spec["evaluation"] = container.prepare(reference)
            python = _runtime(package, declaration["runtime"], private)
            models = models_from(self.config)
            capture = self.config.get("execution", {}).get("capture", "on")
            capture_path = None if capture == "off" else self.run_dir / MODEL_CAPTURE_FILE
            failure = None
            completed = False
            try:
                with ModelRelay(models, self.source, capture_path) as relay:
                    spec["models"] = _routes(relay, models)
                    path = private / "package.json"
                    atomic_json(path, spec)
                    _package_process(
                        declaration["entry"]["command"],
                        package,
                        python,
                        path,
                        self.run_dir,
                        self.source,
                        runtime=declaration["runtime"]["kind"],
                        capture=capture,
                    )
                    completed = True
            except PackageFailure as exc:
                failure = exc
            finally:
                try:
                    if container:
                        container.cleanup()
                finally:
                    timings = {task: task_stream_timing(staging, task) for task in selected_ids}
                    if not completed and any(t["total_requests"] for t in timings.values()):
                        # A killed package may have no results to carry the summaries.
                        atomic_json(
                            self.run_dir / "stream-timings.json", self.source.redact_json(timings)
                        )
                    if capture != "off":
                        self._trajectories(package, declaration, staging)
                    _publish(staging, self.run_dir, self.source)
            try:
                document = self.source.redact_json(read_regular_json(staging / "results.json"))
                atomic_json(self.run_dir / "native-results.json", document)
                relays = {role: relay.capture.role_receipt(role) for role in models}
                report = _scores(
                    document,
                    selected_ids,
                    declaration,
                    self.config,
                    contract,
                    origin,
                    tasks,
                    relays,
                    timings,
                )
            except (OSError, ValueError, KeyError, TypeError):
                if failure:
                    raise failure from None
                raise
            if failure:
                failure.report = report
                raise failure
            return report

    def _spec(self, declaration, selected_ids, benchmark, staging):
        kwargs, benchmark_args = _package_options(self.config, declaration)
        return {
            "root": str(staging.parent),
            "run_id": self.run_id,
            "run_dir": str(staging),
            "concurrency": self.concurrency,
            "harness": {**self.config["harness"], "kwargs": kwargs},
            "input_dir": str(benchmark),
            "output_dir": str(staging),
            "selected_ids": selected_ids,
            "pending_task_ids": selected_ids,
            "completed_task_ids": [],
            "model_outage_path": str(staging / "model-outage.json"),
            "kwargs": kwargs,
            "benchmark_args": benchmark_args,
        }

    def _trajectories(self, package, declaration, staging):
        try:
            project = package / "pyproject.toml"
            metadata = (
                tomllib.loads(project.read_text()).get("project", {}) if project.is_file() else {}
            )
            convert_exchanges(
                staging,
                self.source,
                metadata.get("name", package.name),
                declaration["version"],
            )
        except Exception:  # noqa: BLE001 - optional evidence must not mask package failure
            logging.getLogger(__name__).warning("Could not convert native trajectories")
