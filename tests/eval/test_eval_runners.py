"""Local Docker builds and run cleanup."""

import asyncio
import gzip
import os
import sys
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch
from urllib.parse import urlsplit

import pytest

from phai_eval.contracts.images.mirror_args import PREFIX, TRUSTED_HOST
from phai_eval.contracts.packages.harness_manifest import discover_harnesses
from phai_eval.runners import harbor_sandbox
from phai_eval.runners.constants import RUN_LABEL


def _result(stdout="", error=""):
    return CompletedProcess(["docker"], int(bool(error)), stdout, error)


def test_sweep_container_removal_in_progress():
    error = "Error response from daemon: removal of container abc is already in progress"
    responses = [_result("abc"), _result(error=error), _result(), _result()]
    with patch.object(harbor_sandbox, "_docker", side_effect=responses) as docker:
        harbor_sandbox.sweep("run")
    label = f"label={RUN_LABEL}=run"
    containers = call("container", "ls", "-q", "-a", "--filter", label)
    assert docker.call_args_list == [
        containers,
        call("container", "rm", "--force", "abc"),
        containers,
        call("network", "ls", "-q", "--filter", label),
    ]


def test_sweep_resources_disappeared_before_removal():
    responses = [
        _result("abc"),
        _result(error="No such container: abc"),
        _result(),
        _result("def"),
        _result(error="network def not found"),
        _result(),
    ]
    with patch.object(harbor_sandbox, "_docker", side_effect=responses) as docker:
        harbor_sandbox.sweep("run")
    assert docker.call_args_list[-2:] == [
        call("network", "rm", "def"),
        call("network", "ls", "-q", "--filter", f"label={RUN_LABEL}=run"),
    ]


def test_sweep_retries_only_remaining_networks():
    responses = [
        _result(),
        _result("abc\ndef"),
        _result(error="network def has active endpoints\nexit status 1"),
        _result("def"),
        _result("def"),
        _result(),
        _result(),
    ]
    with patch.object(harbor_sandbox, "_docker", side_effect=responses) as docker:
        harbor_sandbox.sweep("run")
    assert docker.call_args_list[-2] == call("network", "rm", "def")
    assert docker.call_args_list[-1].args[:2] == ("network", "ls")


def test_sweep_fails_if_container_persists():
    attempts = 0

    def docker(resource, command, *args):
        nonlocal attempts
        if command == "ls":
            return _result("abc")
        attempts += 1
        assert attempts < 20
        return _result(error="removal of container abc is already in progress")

    with (
        patch.object(harbor_sandbox, "_docker", side_effect=docker),
        patch("time.sleep"),
        pytest.raises(RuntimeError, match="abc"),
    ):
        harbor_sandbox.sweep("run")
    assert attempts > 1


def test_sweep_propagates_docker_errors():
    responses = [
        _result("abc\ndef"),
        _result(error="No such container: abc\nError removing def: permission denied"),
        _result(),
        _result(),
    ]
    with (
        patch.object(harbor_sandbox, "_docker", side_effect=responses),
        pytest.raises(RuntimeError, match="permission denied"),
    ):
        harbor_sandbox.sweep("run")


def test_sweep_waits_for_busy_daemon():
    elapsed = 0

    def wait(delay):
        nonlocal elapsed
        elapsed += delay

    def docker(resource, command, *args):
        if command == "ls":
            return _result("abc" if elapsed < 20 else "")
        return _result(error="removal of container abc is already in progress")

    with patch.object(harbor_sandbox, "_docker", side_effect=docker), patch("time.sleep", wait):
        harbor_sandbox.sweep("run")
    assert 20 <= elapsed <= 22


@pytest.mark.parametrize(
    "error",
    [
        "No such container: abc\n  \nexit status 1",
        " WARNING: daemon busy\nNo such container: abc\nexit status 2",
        "container abc is dead or marked for removal",
    ],
)
def test_sweep_normalizes_race_errors(error):
    responses = [_result("abc"), _result(error=error), _result(), _result()]
    with (
        patch.object(harbor_sandbox, "_docker", side_effect=responses),
        patch("time.sleep") as sleep,
    ):
        harbor_sandbox.sweep("run")
    sleep.assert_not_called()


@pytest.mark.parametrize(
    ("resource", "error"),
    [
        ("container", "network abc not found"),
        ("network", "No such container: abc"),
        ("container", "WARNING: No such container: abc"),
        ("container", "exit status 1"),
        ("network", ""),
    ],
)
def test_sweep_rejects_unrelated_errors(resource, error):
    responses = [_result()] if resource == "network" else []
    responses.extend([_result("abc"), CompletedProcess(["docker"], 1, "", error)])
    with (
        patch.object(harbor_sandbox, "_docker", side_effect=responses),
        pytest.raises(RuntimeError, match=f"docker {resource} rm"),
    ):
        harbor_sandbox.sweep("run")


def _local_trial(tmp_path, harness, **model_options):
    pytest.importorskip("harbor")
    from harbor.agents.factory import AgentFactory
    from harbor.models.trial.paths import TrialPaths
    from harbor.trial.trial import Trial

    from phai_eval.relay.credentials import CredentialAndRedactionSource
    from phai_eval.relay.server import LOOPBACK
    from phai_eval.runners import harbor_worker as worker

    async def create(config):
        extra = {}
        if config.agent.name == "oracle":
            extra = {"task_dir": tmp_path, "trial_paths": TrialPaths(trial_dir=tmp_path)}
        agent = AgentFactory.create_agent_from_config(config.agent, tmp_path, **extra)
        trial = Mock(agent=agent, config=config, _run_step_agent=AsyncMock())

        async def run():
            await trial._run_step_agent()
            await trial._run_step_agent()
            return trial

        trial.run = run
        return trial

    model = {"name": "test", "base_url": "https://example.org", "context_window": 200000}
    config = {"harness": harness, "model": {**model, **model_options}}
    network = SimpleNamespace(gateway=LOOPBACK, options={})
    before = sys.path
    with (
        # A built-in agent may append the working directory on its first import.
        patch.object(sys, "path", before.copy()),
        patch.object(Trial, "create", side_effect=create),
        patch.object(worker, "_execute_trial", wraps=worker._execute_trial) as execute,
        patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.example", "OPENAI_API_KEY": "host"}),
    ):
        os.environ.pop("https_proxy", None)
        trial, _ = worker._run(
            config,
            CredentialAndRedactionSource(),
            "run",
            tmp_path,
            tmp_path,
            network,
            tmp_path / "capture",
        )
        if harness.get("path"):
            assert sys.path == before
    _, token, relay, *_ = execute.call_args.args
    return trial, token, relay


def test_local_agent_imports_are_scoped_to_package(tmp_path):
    for snapshot in ("first", "second"):
        root = tmp_path / snapshot
        (root / "src").mkdir(parents=True)
        (root / "src/local_adapter.py").write_text(
            "from harbor.agents.installed.codex import Codex\n"
            f"class Adapter(Codex):\n    snapshot = {snapshot!r}\n"
        )
        harness = {"path": str(root), "agent": "local_adapter:Adapter"}
        trial, _, _ = _local_trial(tmp_path, harness)
        assert trial.agent.snapshot == snapshot


def test_local_agent_rejects_incompatible_provider(tmp_path):
    root = Path(__file__).resolve().parents[2] / "harnesses/claude-code"
    with pytest.raises(ValueError, match="cannot use provider=openai-responses"):
        _local_trial(tmp_path, {"path": str(root)}, provider="openai-responses")


def _packaged_agents():
    packages = discover_harnesses(Path(__file__).resolve().parents[2] / "harnesses")
    for root, manifest in packages.items():
        binding = manifest.get("model", {})
        if (
            not binding.get("agent_protocol")
            or binding.get("hooks")
            or not binding.get("capabilities")
        ):
            continue
        selections = ["omitted", "manifest"]
        if binding["capabilities"] in {"codex", "claude"}:
            selections.append("alias")
        for selection in selections:
            yield pytest.param(root, manifest, selection, id=f"{root.name}-{selection}")


@pytest.mark.parametrize(("root", "manifest", "selection"), _packaged_agents())
def test_packaged_harbor_agent(tmp_path, root, manifest, selection):
    from phai_eval.contracts.packages.evaluation_parameters import read_parameters

    name = manifest["agent"]
    binding = manifest["model"]
    family = binding["capabilities"]
    kwargs = {}
    if family == "claude":
        kwargs = {"permission_mode": "manual", "stream_idle_timeout_ms": 300000}
    elif family == "codex":
        kwargs = {
            "upstream_api": "chat",
            "supports_system_message": False,
            "request_max_retries": 2,
            "stream_max_retries": 1,
        }
    harness = {
        "path": str(root),
        "kwargs": {**kwargs, "override_timeout_sec": 45, "agent_timeout_multiplier": 2},
    }
    if selection != "omitted":
        harness["agent"] = name if selection == "manifest" else root.name
    trial, token, relay = _local_trial(tmp_path, harness)
    agent = trial.agent
    assert type(agent).__name__ == name.split(":")[1], type(agent)
    assert trial.config.agent.import_path == name
    assert trial.config.agent.override_timeout_sec == 45
    assert trial.config.agent_timeout_multiplier == 2
    assert kwargs.items() <= agent.effective_parameters.items()
    env = agent.setup_download_env
    assert env["HTTPS_PROXY"] == env["https_proxy"] == "http://proxy.example"
    assert urlsplit(env["NPM_CONFIG_REGISTRY"]).scheme == "https"
    assert token not in env.values() and "OPENAI_API_KEY" not in env
    model = relay._models["agent"][0]
    if family != "codex":
        assert agent.effective_parameters["context_window"] == 200000
        assert (
            agent.effective_parameters["version"]
            == read_parameters(root / "parameters.toml")["version"]["default"]
        )
    if binding["connection"] == "anthropic":
        assert agent.model_name == "test"
        assert model["provider"] == "anthropic-messages"
        assert agent._extra_env["ANTHROPIC_BASE_URL"] == relay.api_root
        key = "ANTHROPIC_AUTH_TOKEN"
    elif binding["connection"] == "gemini":
        assert agent.model_name == "test"
        assert model["provider"] == "google-gemini"
        assert agent._extra_env["GOOGLE_GEMINI_BASE_URL"] == relay.api_root
        key = "GEMINI_API_KEY"
    else:
        assert agent.model_name == "openai/test"
        assert model.get("provider", "openai-chat") == "openai-chat"
        assert (
            agent._extra_env["OPENAI_BASE_URL"]
            == agent._extra_env["OPENAI_API_BASE"]
            == relay.base_url
        )
        if family == "codex":
            assert model["supports_system_message"] is False
            assert (
                agent._build_effective_config()["model_providers"]["phai"]["base_url"]
                == relay.base_url
            )
        key = "OPENAI_API_KEY"
    assert trial.config.agent.env[key] == token
    assert agent._extra_env[key] and agent._extra_env[key] != token


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("claude-code", "ClaudeCode"),
        ("codex-cli", "Codex"),
        ("oracle", "OracleAgent"),
        ("nop", "NopAgent"),
    ],
)
def test_bare_and_self_check_agents(tmp_path, name, expected):
    harness = {"agent": name}
    if name in {"oracle", "nop"}:
        harness["path"] = str(Path(__file__).resolve().parents[2] / "harnesses/claude-code")
        (tmp_path / "task.toml").write_text("")
        (tmp_path / "instruction.md").write_text("demo")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests/test.sh").touch()
    trial, _, relay = _local_trial(tmp_path, harness)
    assert type(trial.agent).__name__ == expected
    if name in {"oracle", "nop"}:
        assert relay is None


@pytest.fixture
def local_docker(monkeypatch, tmp_path):
    pytest.importorskip("harbor")
    from phai_eval.runners import docker_local

    monkeypatch.setattr(docker_local, "_SIDECAR_CACHE", {})
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/docker.sock")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    return docker_local


def test_kernel_config_support(local_docker, tmp_path):
    config = tmp_path / "config.gz"
    support = local_docker._local_kernel_egress_support
    assert support(config)
    for value in (b"y", b"m"):
        config.write_bytes(gzip.compress(b"CONFIG_NFT_FIB_INET=" + value + b"\n"))
        assert support(config)
    config.write_bytes(config.read_bytes()[:-4])
    assert not support(config)
    config.write_bytes(gzip.compress(b"CONFIG_NFT_FIB_INET=n\n"))
    assert not support(config)
    config.write_bytes(b"corrupt")
    assert not support(config)
    with patch.object(Path, "read_bytes", side_effect=PermissionError):
        assert not support(config)


def test_sidecar_rechecks_image_before_reuse(local_docker, tmp_path):
    with (
        patch.object(local_docker, "_local_kernel_egress_support", return_value=True),
        patch.object(local_docker, "_docker", return_value=_result()) as docker,
        patch.object(local_docker, "_sidecar_image", side_effect=["first", "rebuilt"]) as build,
        patch.object(local_docker, "docker_image_exists", side_effect=[True, False]) as exists,
    ):
        assert local_docker._probe_sidecar("a", tmp_path) == "first"
        assert local_docker._probe_sidecar("b", tmp_path) == "first"
        assert local_docker._probe_sidecar("c", tmp_path) == "rebuilt"
    assert exists.await_args_list == [call("first"), call("first")]
    assert build.await_count == 2
    assert [c.args[-2:] for c in docker.call_args_list] == [
        ("first", "deny-all"),
        ("rebuilt", "deny-all"),
    ]


def test_sidecar_checks_daemon_kernel_for_remote_targets(local_docker, tmp_path, monkeypatch):
    with (
        patch.object(local_docker, "_local_kernel_egress_support", return_value=False) as kernel,
        patch.object(
            local_docker,
            "_docker",
            side_effect=[
                _result(),
                _result(),
                _result("tcp://other"),
                _result(error="unsupported"),
            ],
        ) as docker,
        patch.object(local_docker, "_sidecar_image", return_value="image"),
    ):
        assert local_docker._probe_sidecar("local", tmp_path) is None
        docker.assert_not_called()
        monkeypatch.setenv("DOCKER_HOST", "tcp://remote")
        assert local_docker._probe_sidecar("remote", tmp_path) == "image"
        monkeypatch.setenv("DOCKER_CONTEXT", "other")
        assert local_docker._probe_sidecar("other", tmp_path) is None
    kernel.assert_called_once_with()
    script = local_docker.DockerEnvironment._EGRESS_CONTROL_KERNEL_PROBE_SCRIPT
    assert [c.args[-1] for c in docker.call_args_list if c.args[0] == "run"] == [
        script,
        "deny-all",
        script,
    ]


def test_docker_allows_busy_daemon(local_docker):
    with patch.object(local_docker.subprocess, "run") as run:
        local_docker._docker("info")
    assert run.call_args.kwargs["timeout"] == 300


def _build(root, overrides=None, cached=()):
    pytest.importorskip("harbor")
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    from phai_eval.runners import docker_local as docker

    env = docker.LocalDockerEnvironment(
        environment_dir=root,
        environment_name="demo",
        session_id="trial",
        trial_paths=TrialPaths(trial_dir=root),
        task_env_config=EnvironmentConfig(),
        run_id="run",
        local_mounts={},
    )
    env._compose_overlay()
    process = Mock(returncode=0, communicate=AsyncMock(return_value=(b"", None)))
    with (
        patch.dict(os.environ),
        patch.object(docker, "user_cache_path", return_value=root),
        patch.object(
            docker,
            "docker_image_exists",
            AsyncMock(side_effect=[name in cached for name in env._build_images]),
        ),
        patch.object(asyncio, "create_subprocess_exec", return_value=process) as spawn,
    ):
        for key in list(os.environ):
            if key.startswith(PREFIX):
                del os.environ[key]
        os.environ.update(overrides or {})
        before = dict(os.environ)
        asyncio.run(env._build_once())
        assert dict(os.environ) == before
        assert env._compose_env_vars().keys() & docker.OFFICIAL_MIRRORS.keys() <= before.keys()
    spawn.assert_awaited_once()
    argv = spawn.call_args.args
    child = spawn.call_args.kwargs["env"]
    keys = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--build-arg"]
    values = {key: child[key] for key in keys if key.startswith(PREFIX)}
    assert all(value not in " ".join(argv) for value in values.values() if value)
    return argv, values


def test_bare_mirror_args_get_official_origins(tmp_path):
    pytest.importorskip("harbor")
    from phai_eval.runners.docker_local import OFFICIAL_MIRRORS

    keys = [
        PREFIX + name
        for name in (
            "FILES_CONDA_FORGE",
            "FILES_BIOCONDA",
            "FILES_BIOCONDUCTOR",
            "FILES_CRAN",
            "PYPI",
            "APT_UBUNTU",
            "HUGGINGFACE",
        )
    ]
    (tmp_path / "Dockerfile").write_text(
        "FROM scratch\n"
        + "".join(f"ARG {key}\n" for key in [*keys, TRUSTED_HOST])
        + "RUN <<EOF\nARG PHAI_MIRROR_NPM\nEOF\n"
    )
    argv, values = _build(tmp_path)
    assert "build" in argv and argv[-1] == "main"
    assert values == {**{key: OFFICIAL_MIRRORS[key] for key in keys}, TRUSTED_HOST: ""}


def test_mirror_overrides_and_trusted_hosts(tmp_path):
    overrides = {
        PREFIX + "FILES_CONDA_FORGE": "http://127.0.0.1:8000/private",
        PREFIX + "PYPI": "http://127.0.0.1:8001/simple",
        PREFIX + "PYPI_INDEX_EXTRA": "http://127.0.0.1:8002/simple",
    }
    (tmp_path / "Dockerfile").write_text(
        "FROM scratch\n" + "".join(f"ARG {key}\n" for key in [*overrides, TRUSTED_HOST])
    )
    for key, url in overrides.items():
        _, values = _build(tmp_path, {key: url})
        assert values[key] == url
        assert values[TRUSTED_HOST] == urlsplit(url).hostname
    overrides[TRUSTED_HOST] = "explicit"
    assert _build(tmp_path, overrides)[1] == overrides


def test_compose_only_scans_missing_services(tmp_path):
    (tmp_path / "docker-compose.yaml").write_text(
        """services:
  main:
    build: ./app
  worker:
    build:
      context: backend
      dockerfile: Worker
  cached:
    build: .
  db:
    image: database
"""
    )
    (tmp_path / "Dockerfile").write_text("FROM scratch\nARG PHAI_MIRROR_PYPI\n")
    (tmp_path / "app").mkdir()
    (tmp_path / "app/Dockerfile").write_text("FROM scratch\nARG PHAI_MIRROR_NPM\n")
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend/Worker").write_text("FROM scratch\nARG PHAI_MIRROR_GO\n")
    argv, values = _build(tmp_path, cached=("cached",))
    assert argv[-2:] == ("main", "worker")
    assert set(values) == {PREFIX + "NPM", PREFIX + "GO"}


def test_evaluation_build_passes_only_declared_mirrors_and_proxies(tmp_path, monkeypatch):
    from phai_eval.runners import native_evaluation as native
    from phai_eval.runners.build_args import OFFICIAL_MIRRORS

    source, official = PREFIX + "PYPI", PREFIX + "NPM"
    monkeypatch.setenv("DOCKER_HOST", "unix:" + "/" * 3 + "docker.sock")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv(TRUSTED_HOST, raising=False)
    monkeypatch.delenv(official, raising=False)
    monkeypatch.setenv(source, "http://user:secret@mirror.example/simple")
    monkeypatch.setenv("HTTPS_PROXY", "http://secret@proxy.example")
    (tmp_path / "Dockerfile").write_text(
        "FROM scratch\n" + "".join(f"ARG {key}\n" for key in (source, official, TRUSTED_HOST))
    )
    container = native.LocalEvaluationContainer(tmp_path, tmp_path, tmp_path, tmp_path, None, "run")
    with patch.object(native, "_docker", side_effect=RuntimeError("stop after build")) as docker:
        with pytest.raises(RuntimeError, match="stop after build"):
            container.prepare("Dockerfile")
    args, kwargs = docker.call_args
    assert args[0] == "build" and "secret" not in " ".join(args)
    keys = {args[i + 1] for i, arg in enumerate(args) if arg == "--build-arg"}
    assert {k for k in keys if k.startswith(PREFIX)} == {source, official, TRUSTED_HOST}
    assert "HTTPS_PROXY" in keys
    env = kwargs["env"]
    assert env[source] == os.environ[source] and env[official] == OFFICIAL_MIRRORS[official]
    assert env[TRUSTED_HOST] == "mirror.example" and env["HTTPS_PROXY"] == os.environ["HTTPS_PROXY"]
    assert not keys.intersection(container.env)


@pytest.mark.parametrize("agent", ["mini-swe-agent", "terminus-2"])
def test_builtin_agent_uses_portable_adapter(tmp_path, agent):
    trial, token, relay = _local_trial(tmp_path, {"agent": agent})
    if agent == "mini-swe-agent":
        from phai_eval.sdk.mini_swe_pins import PinnedMiniSweAgent

        assert type(trial.agent) is PinnedMiniSweAgent
        assert trial.agent.model_connection.base_url == relay.base_url
        assert trial.agent.model_connection.api_key not in (None, "host", token)
        registry = trial.agent.options.litellm_model_registry
        assert registry["openai/test"]["max_input_tokens"] == 200000
    else:
        from phai_eval.runners.terminus_compat import VerifiedFailureTerminus2

        assert type(trial.agent) is VerifiedFailureTerminus2
        assert trial.agent._phai_context_recovery_installed
