"""Exercise Harbor's real agents and verifier across isolated worker processes."""

import asyncio
import contextlib
import os
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from phai_eval import cli


def test_separate_verifier_mounts_only_its_own_services(tmp_path, monkeypatch):
    pytest.importorskip("harbor")
    from phai_eval.runners import harbor_worker
    from phai_eval.runners.docker_local import LocalDockerEnvironment

    assert cli.main(["init", str(tmp_path / "demo.phai")]) == 0
    task = tmp_path / "benchmark/hello"
    with (task / "task.toml").open("a") as config:
        config.write('\n[verifier.environment]\ndocker_image = "verifier"\n')
    compose = task / "environment/docker-compose.yaml"
    compose.write_text("services:\n  db:\n    image: database\n")
    (task / "data").mkdir()
    (task / "phai.toml").write_text(
        '[[mounts]]\nkind="input"\nsource="data"\ntarget="/input"\nservices=["main", "db"]\n'
    )
    monkeypatch.setattr(LocalDockerEnvironment, "start", AsyncMock())
    monkeypatch.setattr(LocalDockerEnvironment, "stop", AsyncMock())
    mounts = harbor_worker._mounts(task, {})

    async def check():
        trial = await harbor_worker._create_trial(
            {
                "task": {"path": str(task)},
                "trial_name": "mounts",
                "trials_dir": str(tmp_path),
                "agent": {"name": "nop", "kwargs": {}},
                "environment": {
                    "import_path": f"{harbor_worker._DOCKER_MODULE}:LocalDockerEnvironment",
                    "kwargs": {"run_id": "run", "local_mounts": mounts, "internal_network": "test"},
                },
            }
        )
        agent = trial.agent_environment
        assert agent._compose_overlay()["services"]["db"]["volumes"] == mounts["db"]
        async with trial._separate_verifier_env(
            trial.task.config.verifier.environment, key="grade", plan=trial._network_plan()
        ) as verifier:
            services = verifier._compose_overlay()["services"]
            assert "db" not in services
            assert services["main"]["volumes"] == mounts["main"]

        compose.unlink()
        with pytest.raises(ValueError, match="Unknown mount service 'db'"):
            agent._compose_overlay()

    with harbor_worker._host_env("nop", None, None):
        asyncio.run(check())


def _mock_docker():
    from harbor.environments.base import ExecResult

    from phai_eval.runners import docker_local

    async def start(environment, **kwargs):
        overlay = environment._compose_overlay()
        assert overlay["services"]["main"]["labels"] == {"phai.eval.run_id": os.environ["RUN_ID"]}
        environment.uploads = {}

    async def upload_dir(environment, source_dir, target_dir):
        environment.uploads[str(target_dir)] = Path(source_dir)

    async def execute(environment, command, **kwargs):
        for target, directory in environment.uploads.items():
            for script in directory.glob("*.sh"):
                if target + "/" + script.name in command and "chmod" not in command:
                    body = (
                        script.read_text().replace("/app/", "./").replace("/logs/verifier/", "./")
                    )
                    subprocess.run(
                        ["sh", "-c", body], check=True, cwd=environment.trial_paths.verifier_dir
                    )
        return ExecResult(return_code=0, stdout="", stderr="")

    env = docker_local.LocalDockerEnvironment
    env.start = start
    env.stop = AsyncMock()
    env.prepare_logs_for_host = AsyncMock()
    env._apply_network_policy = AsyncMock()
    env.exec = execute
    env.upload_dir = upload_dir

    def network(run_id, root):
        os.environ["RUN_ID"] = run_id
        return contextlib.nullcontext(
            docker_local.TrialNetwork(
                "docker-internal",
                "127.0.0.1",
                {"internal_network": "offline", "public_network": "setup"},
            )
        )

    docker_local.trial_network = network
