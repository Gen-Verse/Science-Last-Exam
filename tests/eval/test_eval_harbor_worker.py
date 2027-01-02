import asyncio
import json
import os
import re
import threading
from contextlib import nullcontext
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from phai_eval.contracts.packages.harness_manifest import discover_harnesses
from phai_eval.contracts.packages.trial_status import capture_complete
from phai_eval.metrics.scores import score_row
from phai_eval.relay.capture import MODEL_CAPTURE_FILE
from phai_eval.relay.credentials import CredentialAndRedactionSource
from phai_eval.runners import harbor_worker as worker

PACKAGES = discover_harnesses(Path(__file__).resolve().parents[2] / "harnesses")
PROTOCOL_AGENTS = {
    root: manifest["model"]
    for root, manifest in PACKAGES.items()
    if manifest.get("model", {}).get("agent_protocol")
}


def _request(url, token, model="placeholder"):
    with httpx.Client(trust_env=False) as client:
        return client.post(
            url + "/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={"model": model, "messages": [{"role": "user", "content": token}]},
        ).status_code


class _Audit:
    def configure(self):
        pass

    def before_request(self, body):
        return body

    def validate_response(self, body, **kwargs):
        return [{"type": "Checked"}]


def _dual_role_trial(tmp_path, agent, *, capture_off=False):
    seen = []
    secrets = ["upstream-agent-key", "upstream-judge-key"]

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            auth = self.headers["Authorization"]
            seen.append((body["model"], auth))
            self.send_response(200)
            self.end_headers()
            usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
            self.wfile.write(json.dumps({"echo": auth, "usage": usage}).encode())

        def log_message(self, *args):
            pass

    async def create(options, spec, *, controller):
        agent_config = options["agent"]
        env = os.environ if agent == "terminus-2" else agent_config["env"]
        assert not any(key.startswith("PHAI_JUDGE_") for key in agent_config.get("env", {}))
        agent_url, agent_key = env["OPENAI_BASE_URL"], env["OPENAI_API_KEY"]
        secrets.append(agent_key)
        verifier = SimpleNamespace(env={})

        async def verify():
            status = _request(agent_url, agent_key)
            assert status == 401, f"agent token returned HTTP {status} during verification"
            judge = verifier.env
            assert judge["PHAI_JUDGE_MODEL"] == "judge"
            secrets.append(judge["PHAI_JUDGE_API_KEY"])
            assert _request(judge["PHAI_JUDGE_BASE_URL"], secrets[-1]) == 200
            return judge["PHAI_JUDGE_BASE_URL"]

        async def run():
            assert not verifier.env
            assert _request(agent_url, agent_key, "agent" if capture_off else "placeholder") == 200
            if agent == "terminus-2":
                judge_url = await trial._run_separate_verifier()
            else:
                judge_url = await trial._run_shared_verifier()
            assert not verifier.env
            assert _request(judge_url, secrets[-1]) == 401
            directory = Path(options["trials_dir"]) / options["trial_name"] / "agent"
            directory.mkdir(parents=True)
            (directory / "trajectory.json").write_text(json.dumps({"steps": secrets}))
            return SimpleNamespace(
                exception_info=None,
                verifier_result=SimpleNamespace(rewards={"reward": 1}),
                model_dump_json=lambda: json.dumps({"log": secrets}),
            )

        trial = SimpleNamespace(
            config=SimpleNamespace(verifier=verifier),
            agent=SimpleNamespace(setup=None),
            run=run,
            _run_shared_verifier=verify,
            _run_separate_verifier=verify,
        )
        return trial

    network = SimpleNamespace(gateway="127.0.0.1", enforcement="docker-internal", options={})
    with (
        ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server,
        patch.object(worker, "_create_trial", create),
        patch.object(worker, "trial_network", return_value=nullcontext(network)),
        patch.object(worker, "_network_plan"),
    ):
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = {
                "harness": {"agent": agent},
                "models": {
                    role: dict(
                        name=role,
                        provider="openai-chat",
                        base_url=f"http://127.0.0.1:{server.server_port}/v1",
                        api_key=secret,
                    )
                    for role, secret in zip(["agent", "judge"], secrets, strict=True)
                },
            }
            if capture_off:
                config["execution"] = {"capture": "off"}
                config["models"]["agent"]["hooks"] = __name__ + ":_Audit"
            source = CredentialAndRedactionSource()
            receipt = worker.run_trial(config, source, "test", tmp_path, tmp_path, "toy")
        finally:
            server.shutdown()
            thread.join()
    assert seen == [("agent", "Bearer " + secrets[0]), ("judge", "Bearer " + secrets[1])], receipt
    assert receipt.get("score") == 1, receipt
    assert receipt["network_enforcement"] == network.enforcement
    if capture_off:
        assert not (tmp_path / MODEL_CAPTURE_FILE).exists()
        summary = receipt["model_capture"]
        assert summary["calls"] == 0
        assert summary["forwarded_requests"] == receipt["stream_timing"]["completed_requests"] == 2
        assert not capture_complete(receipt)
        assert not score_row(receipt, mode="rollout")["sampled"]
        assert summary["hook_event_counts"] == {"Checked": 1}
        assert not summary["truncated"]
        for role, field in (("agent", "model_relay"), ("judge", "judge_relay")):
            assert summary["usage"][role] == receipt[field]["usage"]
            assert receipt[field]["usage"]["total"] == 5
            assert receipt[field]["timing"]["total_requests"] == 1
            assert receipt[field]["forwarded_requests"] == 1
            assert "capture_calls" not in receipt[field]
            assert "capture_truncated" not in receipt[field]
    else:
        assert capture_complete(receipt)
        assert receipt["model_capture"]["calls"] == 2
        capture = (tmp_path / MODEL_CAPTURE_FILE).read_text()
        assert [json.loads(line)["role"] for line in capture.splitlines()] == ["agent", "judge"]
    for path in [tmp_path / "result.json", tmp_path / "trajectory.json"]:
        assert "[REDACTED]" in path.read_text()
    saved = json.dumps(receipt) + "".join(path.read_text() for path in tmp_path.iterdir())
    assert len(secrets) == 4 and all(secret not in saved for secret in secrets)


@pytest.mark.parametrize("agent", ["terminus-2", "codex-cli"])
def test_agent_revoked_before_verifier_and_judge_confined_to_verification(tmp_path, agent):
    _dual_role_trial(tmp_path, agent)


def test_capture_off_preserves_agent_and_judge_accounting(tmp_path):
    _dual_role_trial(tmp_path, "terminus-2", capture_off=True)


def test_assets_require_explicit_read_only_sources(tmp_path):
    paths = {}
    for key in ("primary", "refs"):
        path = tmp_path / key
        path.mkdir()
        paths[key] = str(path)
    (tmp_path / "phai.toml").write_text(
        '[[mounts]]\nkind="asset"\nasset="primary"\ntarget="/data"\n'
        '[[mounts]]\nkind="asset"\nasset="secondary"\ntarget="/refs"\n'
    )
    with pytest.raises(ValueError, match="/refs"):
        worker._mounts(tmp_path, paths)
    paths["/refs"] = paths.pop("refs")
    rows = worker._mounts(tmp_path, paths)["main"]
    assert [(row["source"], row["target"]) for row in rows] == [
        (paths["primary"], "/data"),
        (paths["/refs"], "/refs"),
    ]
    assert all(row["read_only"] and not row["bind"]["create_host_path"] for row in rows)


def _exercise_compose(root, sidecar):
    from harbor.environments.base import ExecResult
    from harbor.models.task.config import EnvironmentConfig, NetworkMode, NetworkPolicy
    from harbor.models.trial.paths import TrialPaths

    from phai_eval.runners import docker_local as docker

    directory = root / "environment"
    directory.mkdir()
    (directory / "Dockerfile").write_text("FROM scratch\n")
    options = (
        {"sidecar_image": "sidecar"}
        if sidecar
        else {"internal_network": "internal", "public_network": "outbound"}
    )
    commands, actions = [], []

    async def compose(self, command):
        commands.append(command)
        if command[0] == "up":
            overlay = json.loads(self._docker_compose_paths[-1].read_text())
            main = overlay["services"]["main"]
            assert main["image"] == self._main_image_name
            assert main["image"] == f"hb__{self.environment_id}"
            default = overlay["networks"]["default"]
            if sidecar:
                assert default["labels"] == main["labels"]
                assert (
                    overlay["services"][self._EGRESS_CONTROL_SERVICE_NAME]["labels"]
                    == main["labels"]
                )
            else:
                assert default == {"name": "internal", "external": True}
        return ExecResult(return_code=0, stdout="trial-container")

    async def run():
        for i in range(2):
            env = docker.LocalDockerEnvironment(
                environment_dir=directory,
                environment_name="hello",
                session_id=str(i),
                trial_paths=TrialPaths(trial_dir=root),
                task_env_config=EnvironmentConfig(),
                run_id="run",
                local_mounts={},
                **options,
            )
            await env.start(force_build=False)
            await env.set_network_policy(NetworkPolicy(network_mode=NetworkMode.NO_NETWORK))
            await env.stop(delete=True)

    with (
        patch.object(docker, "_docker", side_effect=lambda *args: actions.append(args)),
        patch.object(docker, "user_cache_path", return_value=root),
        patch.object(docker, "docker_image_exists", AsyncMock(side_effect=[False, True])),
        patch.object(docker.DockerEnvironment, "_run_docker_compose_command", compose),
        patch.object(docker.DockerEnvironment, "_validate_daemon_mode"),
        patch.object(docker.DockerEnvironment, "_validate_image_os", AsyncMock()),
        patch.object(docker.DockerEnvironment, "ensure_dirs", AsyncMock()),
        patch.object(docker.DockerEnvironment, "prepare_logs_for_host", AsyncMock()),
        patch.dict(os.environ, {"HTTP_PROXY": "private-proxy"}),
    ):
        asyncio.run(run())
    builds = [cmd for cmd in commands if cmd[0] == "build"]
    assert len(builds) == 1 and "HTTP_PROXY" in builds[0] and "private-proxy" not in str(builds)
    assert [cmd for cmd in commands if cmd[0] == "up"] == [
        ["up", "--detach", "--wait", "--no-build"]
    ] * 2
    if sidecar:
        assert sum(cmd[-1] == "deny-all" for cmd in commands) == 2
    else:
        assert [args[1] for args in actions] == ["connect", "disconnect"] * 2


@pytest.mark.parametrize("sidecar", [True, False])
def test_build_reused_across_trials_and_offline_phase_enforced(tmp_path, sidecar):
    pytest.importorskip("harbor")
    _exercise_compose(tmp_path, sidecar)


async def _setup_scope(agent):
    from harbor.models.task.config import NetworkMode, NetworkPolicy
    from harbor.trial.trial import Trial

    baseline = NetworkPolicy(network_mode=NetworkMode.NO_NETWORK)
    env = SimpleNamespace(network_policy=baseline, scoped_exec_env=lambda env: nullcontext())
    changes = []

    async def change(policy):
        changes.append(policy.network_mode)
        env.network_policy = policy

    async def setup(environment):
        if agent not in {"oracle", "nop"}:
            assert environment.network_policy.network_mode == NetworkMode.PUBLIC
        raise RuntimeError("setup failure")

    env.set_network_policy = change
    trial = SimpleNamespace(
        agent=SimpleNamespace(setup=setup),
        _phase_network_policy=partial(Trial._phase_network_policy, None),
    )
    worker._agent_setup(trial, agent)
    with pytest.raises(RuntimeError, match="setup failure"):
        await trial.agent.setup(env)
    assert env.network_policy == baseline
    expected = (
        [NetworkMode.PUBLIC, NetworkMode.NO_NETWORK] if agent not in {"oracle", "nop"} else []
    )
    assert changes == expected


@pytest.mark.parametrize(
    "agent",
    ["codex", "claude-code", "terminus-2", "mini-swe-agent", worker.PINNED_MINI, "oracle", "nop"],
)
def test_only_installed_agent_setup_receives_temporary_network_access(agent):
    pytest.importorskip("harbor")
    asyncio.run(_setup_scope(agent))


def test_codex_cli_versions_select_distinct_verified_archives():
    from phai_eval.contracts.packages.evaluation_parameters import read_parameters

    root = Path(__file__).resolve().parents[2] / "harnesses/codex-cli"
    versions = read_parameters(root / "parameters.toml")["version"]
    with worker._package_imports(root):
        from phai_codex_runtime import archive

        assert archive.CODEX_VERSION == versions["default"]
        assert set(archive.ARCHIVES) == set(versions["enum"])
        digests = set()
        for version in versions["enum"]:
            spec = archive.archive_spec(version)
            assert Path(spec["path"]).name == f"codex-{version}-linux-x64.tgz"
            assert re.fullmatch(r"[0-9a-f]{128}", spec["sha512"])
            assert {"bin/codex", "bin/codex-code-mode-host", "codex-path/rg"} <= set(
                spec["binaries"]
            )
            command = archive.codex_archive_download_command(version)
            assert spec["path"] in command and spec["sha512"] in command
            digests.add(spec["sha512"])
        assert len(digests) == len(versions["enum"])


@pytest.mark.parametrize(
    "root",
    [
        root
        for root, binding in PROTOCOL_AGENTS.items()
        if not binding.get("hooks") and binding.get("capabilities") in {"codex", "claude"}
    ],
    ids=lambda root: root.name,
)
@pytest.mark.parametrize("override", [False, True])
def test_installed_agent_accepts_entire_package_vocabulary(tmp_path, root, override):
    pytest.importorskip("harbor")
    from harbor.agents.factory import AgentFactory
    from harbor.models.trial.config import AgentConfig

    from phai_eval.contracts.packages.evaluation_parameters import read_parameters

    family = PROTOCOL_AGENTS[root]["capabilities"]
    declarations = read_parameters(root / "parameters.toml")
    kwargs = {key: item["default"] for key, item in declarations.items() if "default" in item}
    if family == "codex":
        kwargs.update(
            request_max_retries=2,
            stream_max_retries=3,
            reasoning_effort="high",
            reasoning_summary="auto",
            web_search="disabled",
            config={},
            prompt_template_path=str(tmp_path / "prompt.j2"),
        )
    else:
        kwargs.update(
            permission_mode="manual",
            max_turns=2,
            max_output_tokens=256,
            max_thinking_tokens=0,
            reasoning_effort="high",
            api_timeout_ms=400000,
            stream_idle_timeout_ms=300000,
        )
    if override:
        kwargs["subagents"] = not kwargs["subagents"]
        if family == "codex":
            kwargs.update(reasoning_effort="ultra", config={"features": {"goals": False}})
    assert kwargs.keys() == declarations.keys()
    relay = SimpleNamespace(api_root="http://localhost", base_url="http://localhost/v1")
    name = "codex" if family == "codex" else root.name
    model = {"name": "test", "context_window": 200000}
    config = worker._agent_config({"agent": name, "kwargs": kwargs}, name, model, relay, "key")
    agent = AgentFactory.create_agent_from_config(AgentConfig.model_validate(config), tmp_path)
    if kwargs["reasoning_effort"] != "ultra":
        assert agent.options.reasoning_effort == "high"
    if name == "codex":
        effective = agent._build_effective_config(relay.base_url)
        assert effective["features"]["multi_agent"] is kwargs["subagents"]
        if override:
            assert effective["features"]["goals"] is False
            assert effective["model_reasoning_effort"] == "ultra"
            assert agent.options.reasoning_effort is None
        assert effective["model_context_window"] == 200000
        assert effective["model_auto_compact_token_limit"] == 180000
        provider = effective["model_providers"][effective["model_provider"]]
        assert provider["base_url"] == relay.base_url
        for key in ("request_max_retries", "stream_max_retries"):
            assert provider[key] == kwargs[key]
    else:
        if kwargs["subagents"]:
            assert agent.extra_env["CLAUDE_CODE_SUBAGENT_MODEL"] == model["name"]
            assert "CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS" not in agent.extra_env
        else:
            assert agent.extra_env["CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS"] == "1"
            assert agent.extra_env["CLAUDE_CODE_DISABLE_EXPLORE_PLAN_AGENTS"] == "1"
            assert agent.options.disallowed_tools == "Agent"
        assert agent.options.permission_mode == "default"
        assert agent.extra_env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == str(kwargs["context_window"])


@pytest.mark.parametrize("name", ["codex", "codex-cli", "claude-code"])
def test_bare_agent_uses_native_wire_protocol(tmp_path, name):
    from phai_eval.contracts.models.model_protocols import get_protocol
    from phai_eval.relay.server import LOOPBACK

    expected = "anthropic-messages" if name == "claude-code" else "openai-responses"
    observed = []

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            observed.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    def execute(options, token, relay, *_):
        with httpx.Client(trust_env=False) as client:
            base = relay.api_root if name == "claude-code" else relay.base_url
            body = (
                {"messages": [{"role": "user", "content": "prompt"}], "max_tokens": 8}
                if name == "claude-code"
                else {"input": "prompt"}
            )
            response = client.post(
                get_protocol(expected).url(base),
                headers={"Authorization": f"Bearer {token}"},
                json={"model": "test", **body},
            )
            assert response.status_code == 200

    with (
        ThreadingHTTPServer((LOOPBACK, 0), Upstream) as server,
        patch.object(worker, "_execute_trial", execute),
    ):
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            url = f"http://{LOOPBACK}:{server.server_port}"
            config = {"harness": {"agent": name}, "model": {"name": "test", "base_url": url}}
            network = SimpleNamespace(gateway=LOOPBACK, options={})
            worker._run(
                config,
                CredentialAndRedactionSource(),
                "run",
                tmp_path,
                tmp_path,
                network,
                tmp_path / MODEL_CAPTURE_FILE,
            )
        finally:
            server.shutdown()
            thread.join()
    assert observed == [get_protocol(expected).request_path]


@pytest.mark.parametrize("relative", ["verifier", "run", "var/run", "var/run/docker.sock", "var"])
def test_reserved_mounts(tmp_path, relative):
    with pytest.raises(ValueError, match="Protected mount target"):
        worker._mounts(tmp_path, {"/" + relative: str(tmp_path)})


def test_null_docker_runtimes_report_required_gpu(tmp_path):
    from phai_eval.runners import harbor_sandbox

    (tmp_path / "task.toml").write_text("[environment]\ngpus=1\n")
    with (
        patch.object(harbor_sandbox, "_require", return_value="null"),
        pytest.raises(RuntimeError, match="Task toy requires 1 GPU"),
    ):
        harbor_sandbox.preflight({"toy": tmp_path})


def test_codex_explicit_context_and_chat_route(tmp_path, monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    pytest.importorskip("litellm")
    from phai_eval.relay.translation import ChatBridge

    path = tmp_path / "config.toml"
    path.write_text("model_context_window = 80000\nmodel_auto_compact_token_limit = 65000\n")
    kwargs = {"upstream_api": "chat", "supports_system_message": False, "config": str(path)}
    model = worker._agent_model("codex", {"context_window": 200000}, kwargs)
    assert model["provider"] == "openai-chat"
    options = worker._agent_config(
        {"kwargs": kwargs},
        "codex",
        {"name": "test", **model},
        SimpleNamespace(base_url="http://localhost/v1"),
        "token",
    )["kwargs"]
    assert options["config"]["model_context_window"] == 80000
    assert options["config"]["model_auto_compact_token_limit"] == 65000
    bridge = ChatBridge(
        "openai-responses",
        {"model": "test", "input": "prompt", "instructions": "guidance"},
        supports_system_message=model["supports_system_message"],
    )
    messages = bridge.request["messages"]
    assert all(message["role"] == "user" for message in messages)
    assert "guidance" in json.dumps(messages)


def test_pinned_mini_compatibility_binding():
    from phai_eval.contracts.models.model_capabilities import runtime_family
    from phai_eval.contracts.packages.evaluation_parameters import parameter_schema

    name = "phai_relay.execution.harbor.mini_swe_agent:PinnedMiniSweAgent"
    harness = {"agent": name}
    relay = SimpleNamespace(base_url="http://localhost/v1")
    model = {"name": "custom", "context_window": 80000}
    agent = worker._agent_config(harness, name, model, relay, "token")
    assert agent["import_path"] == name
    assert agent["model_name"] == "openai/custom"
    assert agent["env"]["OPENAI_API_BASE"] == relay.base_url
    assert agent["kwargs"]["litellm_model_registry"] == {
        "openai/custom": {"max_input_tokens": 80000}
    }
    assert runtime_family(harness) == "mini"
    schema, strict = parameter_schema(harness)
    assert strict and "cost_limit" in schema


def _inspection_environment(tmp_path, name):
    pytest.importorskip("harbor")
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    from phai_eval.runners import docker_local as docker

    directory = tmp_path / name
    directory.mkdir()
    (directory / "Dockerfile").write_text("FROM scratch\n")
    return docker.LocalDockerEnvironment(
        environment_dir=directory,
        environment_name="test",
        session_id="trial__verifier__1" if name == "tests" else "trial",
        trial_paths=TrialPaths(trial_dir=tmp_path),
        task_env_config=EnvironmentConfig(),
        run_id="run",
        local_mounts={},
    )


def test_service_inspection_deadline_records_timeout_and_still_removes_containers(tmp_path):
    env = _inspection_environment(tmp_path, "environment")
    from phai_eval.runners import docker_local as docker

    events = []
    receipt = {}
    timeout = asyncio.timeout

    async def compose(command, **kwargs):
        events.append(command[0])
        return SimpleNamespace(stdout="a" * 64)

    async def inspect(*args):
        events.append("inspect")
        await asyncio.sleep(0)

    with (
        docker.service_evidence(receipt),
        patch.object(env, "_run_docker_compose_command", compose),
        patch.object(env, "prepare_logs_for_host", AsyncMock()),
        patch.object(docker.asyncio, "timeout", lambda _: timeout(0)),
        patch.object(docker.asyncio, "to_thread", inspect),
    ):
        asyncio.run(env.stop(delete=True))
    assert events == ["ps", "inspect", "down"]
    assert receipt["service_inspection_errors"] == [
        {"environment": "environment", "operation": "inspect", "error_type": "TimeoutError"}
    ]


@pytest.mark.parametrize("crash", [False, True])
def test_trial_inspects_services_before_teardown_and_retains_evidence(tmp_path, monkeypatch, crash):
    env = _inspection_environment(tmp_path, "tests" if crash else "environment")
    from phai_eval.runners import docker_local as docker

    events = []
    main, sidecar = "a" * 64, "b" * 64
    source = CredentialAndRedactionSource()
    secret = source.register("fixture-private-value")

    async def compose(command, **kwargs):
        events.append(command[0])
        if command[0] == "ps":
            assert "--all" in command and "--quiet" in command
            ids = [main] if "main" in command else [main, sidecar]
            return SimpleNamespace(
                stdout="\n".join(["WARN: obsolete Compose key", *ids, "deadbeef"])
            )

    def inspect(*args, timeout):
        events.append(args[0])
        if args[-1] == main:
            raise RuntimeError(secret)
        state = {
            "Status": "exited",
            "ExitCode": 137,
            "OOMKilled": True,
            "StartedAt": "",
            "FinishedAt": "",
            "Error": secret,
        }
        return SimpleNamespace(
            stdout=json.dumps(
                {
                    "service": "helper",
                    "State": state,
                    "RestartCount": 0,
                    "Config": {"Env": ["private"]},
                }
            )
        )

    async def finish():
        if not crash:
            await env.stop_service("main")
        await env.stop(delete=True)

    def run(*args):
        asyncio.run(finish())
        if crash:
            raise RuntimeError("trial failed")
        document = {"exception_info": {"exception_type": "AgentCrash"}}
        result = SimpleNamespace(verifier_result=None, model_dump_json=lambda: json.dumps(document))
        return result, tmp_path / "missing"

    network = SimpleNamespace(enforcement="docker-internal")
    monkeypatch.setattr(docker, "trial_network", lambda *_: nullcontext(network))
    monkeypatch.setattr(docker, "_docker", inspect)
    monkeypatch.setattr(env, "_run_docker_compose_command", compose)
    monkeypatch.setattr(env, "prepare_logs_for_host", AsyncMock())
    monkeypatch.setattr(worker, "_run", run)
    receipt = worker.run_trial({}, source, "run", tmp_path, tmp_path, "task")
    early_stop = [] if crash else ["ps", "inspect", "stop"]
    assert events == [*early_stop, "ps", "inspect", "inspect", "down"]
    assert receipt["service_inspection_errors"][0]["error_type"] == "RuntimeError"
    assert secret not in json.dumps(receipt)
    (service,) = receipt["service_summary"]
    assert service["environment"] == env.environment_dir.name and service["service"] == "helper"
    assert service["state"]["Error"] == "[REDACTED]"
    assert service["state"]["ExitCode"] == 137
    assert service["state"]["OOMKilled"] is True
    assert "Config" not in service
    row = score_row(receipt)
    if crash:
        assert row["category"] == "platform_failure"
        assert row["cause"].get("exception_type") != "container_oom"
    else:
        assert row["category"] == "environment_failure"
        assert row["cause"]["exception_type"] == "container_oom"
        assert row["role"] == "service" and "helper (environment)" in row["cause"]["message"]


@pytest.mark.parametrize("failure", ["AgentTimeoutError", "NonZeroAgentExitCodeError"])
def test_verified_failures_keep_rewards_and_metadata(tmp_path, failure):
    metadata = {"subset": "physics", "raw_metric": "reward_repair"}
    (tmp_path / "task.toml").write_text(
        '[metadata]\nsubset="physics"\nraw_metric="reward_repair"\n'
    )
    rewards = {"reward_repair": 0.75, "equivalence_pass": 1, "reward": 0}
    document = {
        "exception_info": {"exception_type": failure},
        "verifier_result": {"rewards": rewards},
    }
    result = SimpleNamespace(
        verifier_result=SimpleNamespace(rewards=rewards),
        exception_info=document["exception_info"],
        model_dump_json=lambda: json.dumps(document),
    )
    network = SimpleNamespace(enforcement="docker-internal")
    with (
        patch.object(worker, "_run", return_value=(result, tmp_path / "missing.json")),
        patch.object(worker, "trial_network", return_value=nullcontext(network)),
    ):
        receipt = worker.run_trial(
            {"harness": {}}, CredentialAndRedactionSource(), "run", tmp_path, tmp_path, "task"
        )
    assert receipt["result"] == document
    assert receipt["metadata"] == metadata
    assert receipt["verifier_outcome"] == {"status": "complete"}
    assert receipt["agent_exception_type"] == failure
    assert "error" not in receipt


def test_harbor_trial_overrides_and_deadlines(tmp_path):
    pytest.importorskip("harbor")
    from phai_eval import cli

    assert cli.main(["init", str(tmp_path / "demo.phai")]) == 0
    task = tmp_path / "benchmark/hello"
    declaration = (task / "task.toml").read_text()
    spec = {
        "harness": {
            "agent": "nop",
            "harbor": {
                "trial": {"timeout_multiplier": 2.0, "environment_build_timeout_multiplier": 4.0},
                "agent": {"override_timeout_sec": 45},
            },
        },
        "benchmark": {
            "overrides": {"verifier": {"timeout_sec": 18}, "environment": {"build_timeout_sec": 7}}
        },
    }
    options = {
        "task": {"path": str(task)},
        "trial_name": "overrides",
        "trials_dir": str(tmp_path),
        "agent": {"name": "nop", "kwargs": {}},
        "environment": {
            "import_path": f"{worker._DOCKER_MODULE}:LocalDockerEnvironment",
            "kwargs": {"run_id": "test", "local_mounts": {}, "internal_network": "private"},
        },
    }
    with worker._host_env("nop", None, None):
        trial = asyncio.run(worker._create_trial(options, spec))
    try:
        assert trial._agent_timeout_sec == 90
        assert trial._verifier_timeout_sec == 36
        assert trial._environment_build_timeout_sec == 28
        resolved = spec["effective_config"]["resolved"]["harbor"]
        assert resolved["trial"]["timeout_multiplier"]["value"] == 2.0
        assert resolved["trial"]["resolved_agent_timeout_sec"]["value"] == 90
        assert resolved["agent"]["override_timeout_sec"]["value"] == 45
        assert (task / "task.toml").read_text() == declaration
    finally:
        trial._close_logger_handler()


@pytest.mark.parametrize(
    "root",
    [root for root, binding in PROTOCOL_AGENTS.items() if binding.get("hooks")],
    ids=lambda root: root.name,
)
def test_gui_controller_credentials_preflight_and_redaction(root):
    from phai_eval.relay.server import LOOPBACK
    from phai_eval.runners import gui_controller as gui

    config = {"harness": {"path": str(root)}}
    source = CredentialAndRedactionSource()
    with patch.dict(os.environ, {gui._TOKEN: "short"}, clear=True):
        with pytest.raises(ValueError, match="env/gui/compose.yaml.*" + gui._TOKEN):
            gui.controller_environment(config, source)
        os.environ[gui._TOKEN] = "test-desktop-token" * 2
        env = gui.controller_environment(config, source)
        assert env[gui._GUI_URL] == f"http://{LOOPBACK}:8090"
        assert source.redact(env[gui._GUI_TOKEN]) == "[REDACTED]"
        os.environ[gui._GUI_TOKEN] = "agent-specific-token" * 2
        env = gui.controller_environment(config, source)
        assert env[gui._TOKEN] == env[gui._GUI_TOKEN] == os.environ[gui._GUI_TOKEN]
        assert source.redact(env[gui._TOKEN]) == "[REDACTED]"
        assert gui.controller_environment({"harness": {"agent": "nop"}}, source) == {}


@pytest.mark.parametrize("sidecar", [False, True])
def test_gui_network_attached_only_to_verifier_namespace(tmp_path, sidecar):
    pytest.importorskip("harbor")
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    from phai_eval.runners import docker_local as docker

    directory = tmp_path / "tests"
    directory.mkdir()
    (directory / "Dockerfile").write_text("FROM scratch\n")
    compose = directory / "docker-compose.yaml"
    document = {
        "services": {"main": {"build": ".", "networks": ["control"]}},
        "networks": {"control": {"external": True, "name": "test-network"}},
    }
    compose.write_text(json.dumps(document))
    options = (
        {"sidecar_image": "sidecar"}
        if sidecar
        else {"internal_network": "internal", "public_network": "outbound"}
    )

    def environment(session):
        return docker.LocalDockerEnvironment(
            environment_dir=directory,
            environment_name="test",
            session_id=session,
            trial_paths=TrialPaths(trial_dir=tmp_path),
            task_env_config=EnvironmentConfig(),
            run_id="run",
            local_mounts={},
            verifier_control_network="test-network",
            **options,
        )

    with patch.object(docker, "_docker", return_value=SimpleNamespace(returncode=0)):
        with pytest.raises(ValueError, match="phase isolation"):
            environment("agent")._compose_overlay()
        verifier = environment("run__verifier__trial")
        overlay = verifier._compose_overlay()
        owner = verifier._EGRESS_CONTROL_SERVICE_NAME if sidecar else "main"
        assert overlay["services"][owner]["networks"] == ["default", "control"]
        assert overlay["networks"]["control"] == document["networks"]["control"]
        assert compose not in verifier._docker_compose_paths
        assert "main" in verifier._egress_controlled_service_names()
        if sidecar:
            assert "networks" not in overlay["services"]["main"]
        document["networks"]["control"]["name"] = "unrelated-network"
        compose.write_text(json.dumps(document))
        with pytest.raises(ValueError, match="phase isolation"):
            verifier._compose_overlay()


def test_nonfinite_auxiliary_reward_preserves_custom_primary(tmp_path):
    from phai_eval.runners.report import local_report

    rewards = {"reward": float("nan"), "reward_repair": 0.75}
    result = SimpleNamespace(
        verifier_result=SimpleNamespace(rewards=rewards),
        model_dump_json=lambda: json.dumps({"verifier_result": {"rewards": rewards}}),
    )
    metrics = {"primary": "reward_repair", "report": ["reward_repair"]}
    config = {"harness": {}, "benchmark": {"metrics": metrics}}
    network = SimpleNamespace(enforcement="docker-internal")
    with (
        patch.object(worker, "_run", return_value=(result, tmp_path / "missing.json")),
        patch.object(worker, "trial_network", return_value=nullcontext(network)),
    ):
        receipt = worker.run_trial(
            config, CredentialAndRedactionSource(), "run", tmp_path, tmp_path, "task"
        )
    assert "failure_category" not in receipt, receipt.get("error")
    assert "score" not in receipt
    report = local_report(config, [receipt], None, None, [])
    assert report["results"][0]["status"] == "scored"
    assert report["metrics"]["mean_score"] == 0.75


@pytest.mark.parametrize("root", PROTOCOL_AGENTS, ids=lambda root: root.name)
def test_package_relay_enforces_protocol_and_model(tmp_path, root):
    from phai_eval.contracts.models.model_protocols import get_protocol
    from phai_eval.relay.server import LOOPBACK

    binding = worker.package_model_binding(root)
    config = {
        "harness": {"path": str(root)},
        "model": {"name": "bound", "base_url": "http://localhost"},
    }

    def execute(options, token, relay, *_):
        base = relay.base_url if binding.connection == "openai" else relay.api_root
        protocol = get_protocol(binding.agent_protocol)
        other = "openai-responses" if protocol.name == "openai-chat" else "openai-chat"
        with httpx.Client(trust_env=False, headers={"Authorization": f"Bearer {token}"}) as client:
            wrong = client.post(get_protocol(other).url(relay.base_url), json={"model": "bound"})
            assert wrong.status_code == 400 and "Unexpected agent protocol" in wrong.text, (
                wrong.text
            )
            missing = client.post(protocol.url(base), json={})
            if binding.connection == "gemini":
                assert missing.status_code == 404
                mismatch = client.post(protocol.url(base, "other"), json={"contents": []})
            else:
                assert missing.status_code == 400 and "ModelMismatch" in missing.text
                mismatch = client.post(protocol.url(base), json={"model": "other"})
            assert mismatch.status_code == 400 and "ModelMismatch" in mismatch.text

    with (
        patch.dict(os.environ, SCIENTIFIC_GUI_CONTROLLER_TOKEN="x" * 32),
        patch.object(worker, "_execute_trial", execute),
    ):
        worker._run(
            config,
            CredentialAndRedactionSource(),
            "run",
            tmp_path,
            tmp_path,
            SimpleNamespace(gateway=LOOPBACK, options={}),
            tmp_path / MODEL_CAPTURE_FILE,
        )
