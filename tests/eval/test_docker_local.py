import asyncio
import json
import os
import tempfile
import unittest
from functools import partial
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import httpx

from phai_eval.relay.credentials import CredentialAndRedactionSource
from phai_eval.relay.server import LOOPBACK
from phai_eval.runners import harbor_worker as worker


@unittest.skipUnless(find_spec("harbor"), "requires Harbor")
class LocalNetworkTests(unittest.TestCase):
    def setUp(self):
        from phai_eval.runners import docker_local

        self.docker = docker_local
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.task = self.root / "task"
        self.directory = self.task / "environment"
        self.directory.mkdir(parents=True)
        (self.directory / "Dockerfile").write_text("FROM scratch\n")
        self.compose = self.directory / "docker-compose.yaml"
        self.mount = self.root / "socket"
        self.mount.mkdir()

    def environment(self, *, sidecar=False, verifier=False, **kwargs):
        from harbor.models.task.config import EnvironmentConfig
        from harbor.models.trial.paths import TrialPaths

        directory = self.task / "tests" if verifier else self.directory
        if verifier:
            directory.mkdir(exist_ok=True)
            (directory / "Dockerfile").write_text("FROM scratch\n")
        options = (
            {"sidecar_image": "sidecar"}
            if sidecar
            else {"internal_network": "private", "public_network": "public"}
        )
        return self.docker.LocalDockerEnvironment(
            environment_dir=directory,
            environment_name="case",
            session_id="case__verifier__grade" if verifier else "case",
            trial_paths=TrialPaths(trial_dir=self.root),
            task_env_config=EnvironmentConfig(),
            run_id="run",
            local_mounts={},
            **options,
            **kwargs,
        )

    def test_isolated_owner_never_gets_a_public_network(self):
        for owner in ({"network_mode": "none"}, {"networks": ["labnet"]}):
            doc = {"services": {"main": {"network_mode": "service:lab"}, "lab": owner}}
            if "networks" in owner:
                doc["networks"] = {"labnet": {"internal": True}}
            self.compose.write_text(json.dumps(doc))
            for sidecar in (True, False):
                with self.subTest(owner=owner, sidecar=sidecar):
                    env = self.environment(sidecar=sidecar, relay_uds_dir=str(self.mount))
                    overlay = env._compose_overlay()
                    self.assertTrue(env.phai_network_isolated)
                    self.assertEqual(env._egress_controlled_service_names(), [])
                    services = overlay["services"]
                    self.assertNotIn("volumes", services["lab"])
                    (volume,) = services["main"]["volumes"]
                    self.assertEqual(volume["source"], str(self.mount))
                    self.assertTrue(volume["read_only"])
                    self.assertFalse(volume["bind"]["create_host_path"])
                    if "networks" in owner:
                        self.assertEqual(
                            overlay["networks"]["labnet"]["labels"], services["main"]["labels"]
                        )
                    if not sidecar:
                        with patch.object(env, "_run_docker_compose_command", AsyncMock()) as ps:
                            asyncio.run(env._switch_internet(True))
                            ps.assert_not_called()

    def test_bridge_starts_once_after_main_and_never_in_separate_verifier(self):
        self.compose.write_text("services:\n  main:\n    network_mode: none\n")
        events = []

        async def start(env, **kwargs):
            events.append("started")

        async def execute(**kwargs):
            events.append("bridge")
            return SimpleNamespace(return_code=0)

        for verifier in (False, True):
            env = self.environment(sidecar=True, verifier=verifier, relay_uds_dir=str(self.mount))
            env.exec = execute
            with (
                patch.object(self.docker.DockerEnvironment, "start", start),
                patch.object(self.docker.DockerEnvironment, "stop", AsyncMock()),
            ):
                asyncio.run(env.start(force_build=False))
                try:
                    overlay = json.loads(env._overlay.read_text())
                    self.assertEqual("volumes" in overlay["services"]["main"], not verifier)
                finally:
                    asyncio.run(env.stop(delete=True))
        self.assertEqual(events, ["started", "bridge", "started"])

    def test_sidecar_flattens_both_sibling_directions_and_bypasses_proxy(self):
        for owner, child in (("main", "lab"), ("lab", "main")):
            self.compose.write_text(
                json.dumps({"services": {owner: {}, child: {"network_mode": f"service:{owner}"}}})
            )
            env = self.environment(sidecar=True)
            env._compose_overlay()
            self.assertEqual(set(env._egress_controlled_service_names()), {"main", "lab"})
            path = env._write_egress_control_services_compose_file()
            try:
                services = json.loads(path.read_text())["services"]
                for name in ("main", "lab"):
                    self.assertEqual(
                        services[name]["network_mode"],
                        f"service:{env._EGRESS_CONTROL_SERVICE_NAME}",
                    )
            finally:
                env._cleanup_egress_control_services_compose_file()
            merged = env._merge_env({"no_proxy": "existing"})
            for key in ("NO_PROXY", "no_proxy"):
                self.assertTrue(
                    {LOOPBACK, "localhost", "lab", "existing"} <= set(merged[key].split(","))
                )

    def test_detachable_network_only_switches_eligible_owners(self):
        self.compose.write_text(
            json.dumps(
                {
                    "services": {
                        "main": {"network_mode": "service:lab"},
                        "lab": {},
                        "offline": {"network_mode": "none"},
                    }
                }
            )
        )
        env = self.environment()
        env._compose_overlay()
        ps = AsyncMock(return_value=SimpleNamespace(stdout="owner-id"))
        with (
            patch.object(env, "_run_docker_compose_command", ps),
            patch.object(self.docker, "_docker") as docker,
        ):
            asyncio.run(env._switch_internet(True))
            ps.assert_awaited_once_with(["ps", "-q", "lab"])
            docker.assert_called_once_with("network", "connect", "public", "owner-id")

    def test_internal_default_keeps_implicit_services_off_both_public_paths(self):
        self.compose.write_text(
            "services:\n  main: {}\nnetworks:\n  default:\n    internal: true\n"
        )
        for sidecar in (False, True):
            env = self.environment(sidecar=sidecar)
            overlay = env._compose_overlay()
            self.assertTrue(env.phai_network_isolated)
            self.assertNotIn("external", overlay["networks"]["default"])
            self.assertEqual(env._egress_controlled_service_names(), [])

    def test_sibling_can_share_the_implicit_main_service(self):
        self.compose.write_text("services:\n  lab:\n    network_mode: service:main\n")
        env = self.environment(sidecar=True)
        env._compose_overlay()
        self.assertEqual(set(env._egress_controlled_service_names()), {"main", "lab"})

    def test_explicit_network_mode_does_not_inherit_internal_default(self):
        from phai_eval.runners.compose_network import main_network_isolated

        for mode in ("host", "bridge"):
            doc = {
                "networks": {"default": {"internal": True}},
                "services": {"main": {"network_mode": mode}},
            }
            with self.subTest(mode=mode):
                self.assertFalse(main_network_isolated(doc))

    def test_gpu_override_does_not_restore_a_chained_namespace(self):
        devices = [{"driver": "nvidia", "count": 1, "capabilities": ["gpu"]}]
        main = {
            "network_mode": "service:lab",
            "deploy": {"resources": {"reservations": {"devices": devices}}},
            "volumes": [{"type": "volume", "source": "scratch", "target": "/data"}],
        }
        self.compose.write_text(
            json.dumps({"services": {"main": main, "lab": {}}, "volumes": {"scratch": {}}})
        )
        env = self.environment(sidecar=True, relay_uds_dir=str(self.mount))
        with patch.dict(os.environ, CUDA_VISIBLE_DEVICES="0"):
            overlay = env._compose_overlay()
        self.assertNotIn("network_mode", overlay["services"]["main"])
        self.assertEqual(set(env._egress_controlled_service_names()), {"main", "lab"})
        self.assertEqual(len(overlay["services"]["main"]["volumes"]), 2)
        self.assertNotIn(self.compose, env._docker_compose_paths)

    def test_unsafe_networks_still_rejected(self):
        for main in (
            {"network_mode": "host"},
            {"network_mode": "service:missing"},
            {"network_mode": "service:main"},
            {"network_mode": "service:lab"},
            {"network_mode": "none", "networks": []},
            {"networks": []},
            {"networks": ["external"]},
        ):
            with self.subTest(main=main):
                self.compose.write_text(
                    json.dumps(
                        {
                            "services": {
                                "main": main,
                                "lab": {"network_mode": "service:other"},
                                "other": {},
                            }
                        }
                    )
                )
                with self.assertRaises(ValueError):
                    self.environment()._compose_overlay()

    def test_setup_temporarily_opens_harbor_policy_only_with_a_compose_route(self):
        from harbor.models.task.config import NetworkMode, NetworkPolicy
        from harbor.trial.trial import Trial

        baseline = NetworkPolicy(network_mode=NetworkMode.NO_NETWORK)
        public = NetworkPolicy(network_mode=NetworkMode.PUBLIC)

        async def setup(environment):
            return environment.network_policy, environment._merge_env(None)

        for isolated in (False, True):
            with self.subTest(compose_isolated=isolated):
                if isolated:
                    self.compose.write_text("services:\n  main:\n    network_mode: none\n")
                env = self.environment(network_policy=baseline, relay_uds_dir=str(self.mount))
                env._compose_overlay()
                trial = SimpleNamespace(
                    agent=SimpleNamespace(setup=setup),
                    _phase_network_policy=partial(Trial._phase_network_policy, None),
                )
                worker._agent_setup(trial, "codex")
                with patch.object(env, "_apply_network_policy", AsyncMock()) as apply:
                    policy, merged = asyncio.run(trial.agent.setup(env))
                self.assertEqual(policy, baseline if isolated else public)
                self.assertEqual(
                    [call.args[0] for call in apply.await_args_list],
                    [] if isolated else [public, baseline],
                )
                self.assertEqual(env.network_policy, baseline)
                for key in ("NO_PROXY", "no_proxy"):
                    self.assertIn(LOOPBACK, merged[key].split(","))
                    self.assertIn("localhost", env._merge_env(None)[key].split(","))

    def test_isolated_setup_keeps_host_downloads_out_of_the_container(self):
        self.compose.write_text("services:\n  main:\n    network_mode: none\n")
        env = self.environment()
        env._compose_overlay()

        async def setup(environment):
            merged = environment._merge_env(None) or {}
            self.assertNotIn("HTTP_PROXY", merged)
            self.assertNotIn("PIP_INDEX_URL", merged)

        trial = SimpleNamespace(
            agent=SimpleNamespace(setup=setup, configure_setup_downloads=lambda *_: None)
        )
        with patch.dict(os.environ, HTTP_PROXY="http://proxy.invalid"):
            worker._agent_setup(trial, "codex")
            asyncio.run(trial.agent.setup(env))

    def test_worker_selects_socket_for_isolated_container_agents_and_cleans_on_error(self):
        for mode, agent, isolated in (
            ("legacy", "toy:Agent", True),
            ("none", "toy:Agent", True),
            ("none", "terminus-2", False),
            ("public", "toy:Agent", False),
        ):
            with self.subTest(mode=mode, agent=agent):
                self.compose.unlink(missing_ok=True)
                if mode == "none":
                    self.compose.write_text("services:\n  main:\n    network_mode: none\n")
                declaration = "[environment]\n"
                if mode == "legacy":
                    declaration += "allow_internet = false\n"
                (self.task / "task.toml").write_text(declaration)
                self.check_worker(agent, isolated)

    def test_verifier_handoff_keeps_the_bridge_out_of_host_allowlists(self):
        from harbor.models.task.config import NetworkMode, NetworkPolicy
        from harbor.trial.network_policy import TrialNetworkPlan

        def execute(options, agent_token, relay, judge_relay, judge, *_):
            offline = NetworkPolicy(network_mode=NetworkMode.NO_NETWORK)
            policy = TrialNetworkPlan(offline, offline, offline if separate else None, offline)
            verifier = SimpleNamespace(env={})
            trial = SimpleNamespace(
                _network_plan=lambda step: policy,
                config=SimpleNamespace(verifier=verifier, environment=SimpleNamespace(kwargs={})),
            )
            worker._network_plan(trial, relay, judge_relay)
            plan = trial._network_plan()
            self.assertEqual(plan.agent_phase, offline)
            url = judge_relay.tcp_base_url if separate else relay.base_url
            self.assertEqual(
                plan.verifier_phase.allowed_hosts, [urlsplit(url).netloc] if separate else []
            )
            tokens = []

            async def verify():
                self.assertEqual(verifier.env["PHAI_JUDGE_BASE_URL"], url)
                tokens.append(verifier.env["PHAI_JUDGE_API_KEY"])
                self.assertEqual(status(agent_token), 401)
                self.assertEqual(status(tokens[0]), 404)

            transport = httpx.HTTPTransport(uds=None if separate else str(relay.uds_path))
            with httpx.Client(transport=transport) as client:

                def status(token):
                    return client.post(
                        url, headers={"Authorization": "Bearer " + token}
                    ).status_code

                hook = worker._verifier_hook(
                    trial, verify, relay, judge_relay, judge, {}, separate=separate
                )
                asyncio.run(hook())
                self.assertEqual(status(tokens[0]), 401)
            self.assertEqual(verifier.env, {})

        network = SimpleNamespace(gateway=LOOPBACK, options={})
        config = {
            "harness": {"agent": "toy:Agent"},
            "models": {
                role: {"name": role, "base_url": "http://localhost"} for role in ("agent", "judge")
            },
        }
        for separate in (True, False):
            declaration = '[environment]\nnetwork_mode = "no-network"\n'
            if separate:
                declaration += '[verifier]\nenvironment_mode = "separate"\n'
            (self.task / "task.toml").write_text(declaration)
            with self.subTest(separate=separate), patch.object(worker, "_execute_trial", execute):
                worker._run(
                    config,
                    CredentialAndRedactionSource(),
                    "run",
                    self.task,
                    self.root,
                    network,
                    None,
                )

    def check_worker(self, agent, isolated):
        directories = []

        def execute(options, token, relay, *_):
            kwargs = options["environment"]["kwargs"]
            self.assertEqual("relay_uds_dir" in kwargs, isolated)
            if isolated:
                mount = Path(kwargs["relay_uds_dir"])
                self.assertEqual(relay.uds_path.parent, mount)
                self.assertTrue(relay.uds_path.is_socket())
                directories.append(mount.parent)
                self.assertEqual(options["agent"]["env"]["OPENAI_BASE_URL"], relay.base_url)
            raise RuntimeError("trial failed")

        network = SimpleNamespace(gateway=LOOPBACK, options={})
        config = {
            "harness": {"agent": agent},
            "model": {"name": "test", "base_url": "http://localhost"},
        }
        with (
            patch.object(worker, "_execute_trial", execute),
            self.assertRaisesRegex(RuntimeError, "trial failed"),
        ):
            worker._run(
                config, CredentialAndRedactionSource(), "run", self.task, self.root, network, None
            )
        self.assertFalse(any(path.exists() for path in directories))
