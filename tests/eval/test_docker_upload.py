"""Standalone local Docker upload fallback and separate-verifier tests upload."""

from __future__ import annotations

import asyncio
import logging
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest


class _LocalTransport:
    """Exercise Harbor's real cp -> tar chain on LocalDockerEnvironment."""

    def __init__(self, source: Path, target: str, *, user="agent"):
        from harbor.constants import MAIN_SERVICE_NAME
        from harbor.environments.docker.docker_unix import UnixOps

        from phai_eval.runners.docker_local import LocalDockerEnvironment

        self.main_service = MAIN_SERVICE_NAME
        self.env = object.__new__(LocalDockerEnvironment)
        self.env._platform = UnixOps(self.env)
        self.env.logger = logging.getLogger(__name__)
        self.env.default_user = user
        self.env._run_docker_compose_command = self.compose
        self.source = source
        self.target = target
        directory, member = UnixOps._container_file_target(source, target, Path(target).is_dir())
        self.cp = (
            f"Error response from daemon: Could not find the file {directory} in container abc"
        )
        self.tar = f"tar: {member}: Cannot open: Permission denied"
        self.private_owner = None
        self.probed_dirs: list[str] = []
        self.retries: list[list[str]] = []
        self.uid = "1000"

    def upload(self):
        asyncio.run(self.env.upload_file(self.source, self.target))

    async def compose(self, args, *, check=True, stdin_data=None):
        from harbor.environments.base import ExecResult

        if args[0] == "cp":
            if self.cp is None:
                return ExecResult(return_code=0)
            self.fail(args, self.cp)
        if args[:4] == ["exec", "-T", "-u", "root"]:
            if args[5] == "test":
                return ExecResult(return_code=int(not Path(self.target).is_dir()))
            if args[5] == "mkdir":
                return ExecResult(return_code=0)
            if args[5] == "tar":
                if callable(self.tar):
                    await self.tar()
                if isinstance(self.tar, BaseException):
                    raise self.tar
                self.fail(args, self.tar)
            if args[5] == "sh":
                self.probed_dirs.append(args[-1])
                stdout = f"{self.private_owner}:700\n" if self.private_owner else ""
                return ExecResult(return_code=0, stdout=stdout)

        self.retries.append(args)
        user = self.env.default_user
        expected = ["exec", "-T"]
        if user is not None:
            expected += ["-u", str(user)]
        expected += [self.main_service, "sh", "-ec"]
        assert check and args[: len(expected)] == expected
        script, *params = args[len(expected) :]
        assert params[0] == "_"
        result = subprocess.run(
            ["sh", "-ec", f"id() {{ echo {self.uid}; }}\n" + script, *params],
            input=stdin_data,
            capture_output=True,
        )
        if result.returncode:
            self.fail(args, result.stderr.decode())
        return ExecResult(return_code=0)

    @staticmethod
    def fail(args, diagnostic):
        stdout = f"{diagnostic}\n" if diagnostic else "None"
        raise RuntimeError(
            "Docker compose command failed for environment test. "
            f"Command: docker compose {' '.join(args)}. "
            f"Return code: 1. Stdout: {stdout}. Stderr: None. "
        )


async def _raise_event_loop_broken_pipe():
    proc = await asyncio.create_subprocess_exec(
        "sh",
        "-c",
        "sleep 0.02; exit 2",
        stdin=asyncio.subprocess.PIPE,
    )
    try:
        proc.stdin.write(b"x" * 2_000_000)
        await proc.stdin.drain()
    finally:
        proc.stdin.close()
        await proc.wait()


def test_local_docker_upload_recovers_non_root_tmpfs_permission_failure(tmp_path):
    pytest.importorskip("harbor")
    source = tmp_path / "payload"
    payload = b"binary\x00\xff" * 1024
    source.write_bytes(payload)
    source.chmod(0o640)
    dest = tmp_path / "runtime" / "uploaded"
    transfer = _LocalTransport(source, str(dest), user="agent")

    transfer.upload()

    assert len(transfer.retries) == 1
    assert dest.read_bytes() == payload
    assert dest.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("tar_kind", ["asyncio-broken-pipe", "sync-broken-pipe", "gnu-fatal"])
@pytest.mark.parametrize("cp_order", ["closed-pipe-last", "daemon-last"])
def test_local_docker_upload_recovers_cp_line_order_and_asyncio_broken_pipe(
    tmp_path, tar_kind, cp_order
):
    pytest.importorskip("harbor")
    source = tmp_path / "runtime.tgz"
    source.write_bytes(b"runtime-payload\x00\xff")
    source.chmod(0o444)
    dest = tmp_path / "private-dir" / "runtime.tgz"
    dest.parent.mkdir(mode=0o700)
    transfer = _LocalTransport(source, str(dest), user=None)
    copying = f" main copy {source} to main:{dest} Copying"
    daemon = f"Error response from daemon: Could not find the file {dest.parent} in container abc"
    pipe_noise = (
        'time="2026-12-31" level=error '
        f'msg="Can\'t add file {source} to tar: io: read/write on closed pipe"'
    )
    transfer.cp = (
        f"{copying}\n{daemon}\n{pipe_noise}"
        if cp_order == "closed-pipe-last"
        else f"{copying}\n{pipe_noise}\n{daemon}"
    )
    if tar_kind == "asyncio-broken-pipe":
        transfer.tar = _raise_event_loop_broken_pipe
    elif tar_kind == "sync-broken-pipe":
        transfer.tar = BrokenPipeError()
    else:
        transfer.tar = (
            f"tar: {dest.parent}: Cannot open: Permission denied\n"
            "tar: Error is not recoverable: exiting now"
        )
    transfer.private_owner = "1000"

    transfer.upload()

    assert transfer.probed_dirs == [str(dest.parent)]
    assert len(transfer.retries) == 1
    assert dest.read_bytes() == source.read_bytes()
    assert dest.stat().st_mode & 0o777 == 0o444


def test_local_docker_upload_rejects_unverified_private_dir_and_extra_cp_errors(tmp_path):
    pytest.importorskip("harbor")
    source = tmp_path / "runtime.tgz"
    source.write_bytes(b"runtime-payload")
    dest = tmp_path / "private-dir" / "runtime.tgz"
    dest.parent.mkdir(mode=0o700)
    transfer = _LocalTransport(source, str(dest), user=None)
    transfer.cp = (
        f" main copy {source} to main:{dest} Copying\n"
        "No space left on device\n"
        f"Error response from daemon: Could not find the file {dest.parent} in container abc"
    )
    transfer.tar = _raise_event_loop_broken_pipe
    transfer.private_owner = "1000"

    with pytest.raises(RuntimeError, match="tar upload fallback"):
        transfer.upload()

    assert not transfer.probed_dirs
    assert not transfer.retries
    assert not dest.exists()


@pytest.mark.parametrize(
    ("role_dir", "session_id", "upload_tests", "expect_super", "expect_tests_upload"),
    [
        ("tests", "trial__verifier__final", True, False, True),
        ("tests", "trial__verifier__final", False, False, False),
        ("environment", "trial", True, True, False),
    ],
    ids=["verifier-reused-agent", "verifier-baked-image", "agent-environment"],
)
def test_local_docker_post_start_uploads_separate_verifier_tests_only_to_tests_dir(
    tmp_path, monkeypatch, role_dir, session_id, upload_tests, expect_super, expect_tests_upload
):
    pytest.importorskip("harbor")
    from harbor.environments.docker.docker import DockerEnvironment
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import EnvironmentPaths, TrialPaths

    from phai_eval.runners.docker_local import LocalDockerEnvironment

    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir(parents=True)
    (task / "tests/test.sh").write_text("#!/bin/sh\necho 1\n")
    env = LocalDockerEnvironment(
        environment_dir=task / role_dir,
        environment_name="task",
        session_id=session_id,
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(docker_image="agent-prebuilt:1"),
        run_id="run",
        local_mounts={},
        verifier_upload_tests=upload_tests,
    )
    super_calls = []
    uploads = []

    async def fake_super_upload(self):
        super_calls.append(self.environment_dir)

    async def fake_upload_dir(self, source_dir, target_dir):
        uploads.append((Path(source_dir), str(target_dir)))

    monkeypatch.setattr(DockerEnvironment, "_upload_environment_dir_after_start", fake_super_upload)
    monkeypatch.setattr(DockerEnvironment, "upload_dir", fake_upload_dir)

    asyncio.run(env._upload_environment_dir_after_start())

    expected_tests_dir = str(EnvironmentPaths.for_os(env.os).tests_dir)
    assert bool(super_calls) is expect_super
    if expect_tests_upload:
        assert uploads == [(task / "tests", expected_tests_dir)]
    else:
        assert uploads == []


@pytest.mark.parametrize(
    ("case", "expect_upload", "expect_agent_image_reuse"),
    [
        ("separate-dockerfile-agent", True, True),
        ("separate-prebuilt-agent", True, False),
        ("separate-prebuilt-agent-verifier-override", True, False),
        ("separate-with-tests-dockerfile", False, False),
        ("separate-with-tests-compose", False, False),
        ("separate-with-explicit-verifier-image", False, False),
    ],
)
def test_local_trial_separate_verifier_reuses_agent_image_and_uploads_tests(
    tmp_path, monkeypatch, case, expect_upload, expect_agent_image_reuse
):
    pytest.importorskip("harbor")
    from harbor.environments.docker.docker import DockerEnvironment
    from harbor.models.trial.paths import EnvironmentPaths

    from phai_eval import cli
    from phai_eval.runners import harbor_worker
    from phai_eval.runners.docker_local import LocalDockerEnvironment

    assert cli.main(["init", str(tmp_path / "demo.phai")]) == 0
    task = tmp_path / "benchmark/hello"
    (task / "tests/verify.py").write_text("print('ok')\n")
    if case in ("separate-prebuilt-agent", "separate-prebuilt-agent-verifier-override"):
        (task / "environment/Dockerfile").unlink()
        toml = (
            '[environment]\ndocker_image = "agent-prebuilt:1"\n'
            '[verifier]\nenvironment_mode = "separate"\n'
        )
        if case == "separate-prebuilt-agent-verifier-override":
            toml += "[verifier.environment]\ncpus = 2\n"
        (task / "task.toml").write_text(toml)
    else:
        extra = '\n[verifier]\nenvironment_mode = "separate"\n'
        if case == "separate-with-explicit-verifier-image":
            extra += '[verifier.environment]\ndocker_image = "verifier-explicit:1"\n'
        elif case == "separate-with-tests-dockerfile":
            (task / "tests/Dockerfile").write_text("FROM scratch\n")
        elif case == "separate-with-tests-compose":
            (task / "tests/docker-compose.yaml").write_text(
                "services:\n  main:\n    image: scratch\n"
            )
        with (task / "task.toml").open("a") as config:
            config.write(extra)

    super_calls = []
    uploads = []

    async def fake_start(self, force_build=False):
        await self._upload_environment_dir_after_start()

    async def fake_super_upload(self):
        super_calls.append(self.environment_dir)

    async def fake_upload_dir(self, source_dir, target_dir):
        uploads.append((Path(source_dir), str(target_dir)))

    monkeypatch.setattr(LocalDockerEnvironment, "start", fake_start)
    monkeypatch.setattr(LocalDockerEnvironment, "stop", AsyncMock())
    monkeypatch.setattr(DockerEnvironment, "_upload_environment_dir_after_start", fake_super_upload)
    monkeypatch.setattr(DockerEnvironment, "upload_dir", fake_upload_dir)

    async def check():
        trial = await harbor_worker._create_trial(
            {
                "task": {"path": str(task)},
                "trial_name": "separate-verifier",
                "trials_dir": str(tmp_path),
                "agent": {"name": "nop", "kwargs": {}},
                "environment": {
                    "import_path": f"{harbor_worker._DOCKER_MODULE}:LocalDockerEnvironment",
                    "kwargs": {"run_id": "run", "local_mounts": {}, "internal_network": "test"},
                },
            }
        )
        from harbor.models.task.verifier_mode import resolve_effective_verifier_env_config

        env_config = resolve_effective_verifier_env_config(trial.task.config, None)
        assert env_config is not None
        async with trial._separate_verifier_env(
            env_config, key="final", plan=trial._network_plan()
        ) as verifier:
            if expect_agent_image_reuse:
                assert verifier.task_env_config.docker_image == (
                    trial.agent_environment._main_image_name
                )
            elif case in ("separate-prebuilt-agent", "separate-prebuilt-agent-verifier-override"):
                assert verifier.task_env_config.docker_image == "agent-prebuilt:1"
            elif case == "separate-with-explicit-verifier-image":
                assert verifier.task_env_config.docker_image == "verifier-explicit:1"
            else:
                assert verifier.task_env_config.docker_image is None
            expected_tests_dir = str(EnvironmentPaths.for_os(verifier.os).tests_dir)
            assert super_calls == []
            if expect_upload:
                assert uploads == [(task / "tests", expected_tests_dir)]
            else:
                assert uploads == []

    with harbor_worker._host_env("nop", None, None):
        asyncio.run(check())


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("separate-reused-agent", True),
        ("separate-with-dockerfile", False),
        ("separate-with-compose", False),
        ("separate-with-explicit-image", False),
        ("shared", False),
    ],
)
def test_verifier_uploads_tests_predicate(tmp_path, case, expected):
    pytest.importorskip("harbor")
    from harbor.models.task.task import Task

    from phai_eval.runners.docker_upload import verifier_uploads_tests

    task_dir = tmp_path / "task"
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "tests").mkdir(parents=True)
    (task_dir / "instruction.md").write_text("solve\n")
    (task_dir / "environment/Dockerfile").write_text("FROM scratch\n")
    (task_dir / "tests/test.sh").write_text("#!/bin/sh\necho 1\n")
    toml = "[environment]\ncpus = 1\nmemory_mb = 512\n"
    if case != "shared":
        toml += '[verifier]\nenvironment_mode = "separate"\n'
        if case == "separate-with-explicit-image":
            toml += '[verifier.environment]\ndocker_image = "verifier-explicit:1"\n'
        elif case == "separate-with-dockerfile":
            (task_dir / "tests/Dockerfile").write_text("FROM scratch\n")
        elif case == "separate-with-compose":
            (task_dir / "tests/docker-compose.yaml").write_text(
                "services:\n  main:\n    image: scratch\n"
            )
    (task_dir / "task.toml").write_text(toml)
    assert verifier_uploads_tests(Task(task_dir)) is expected
