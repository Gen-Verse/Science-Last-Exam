"""Harbor MiMo Code adapter with an isolated pinned native Linux x64 binary."""

import asyncio
import json
import os
import re
import shlex
import tempfile
from contextlib import suppress
from pathlib import Path, PurePosixPath

import phai_mimo_runtime
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent, NonZeroAgentExitCodeError
from phai_mimo_runtime.archive import (
    ensure_mimo,
    fallback_installation,
    native_installation,
)
from phai_mimo_runtime.environment import launch, provider_config
from phai_mimo_runtime.parameters import consume_parameters
from phai_mimo_runtime.stream import build_mimo_trajectory, failed_stream_summary

from phai_eval.sdk.atif import write_atif_trajectory
from phai_eval.sdk.harness_runtime import install_runtime
from phai_relay.shared.harness_version import package_version


class PlatformMiMoCode(BaseInstalledAgent):
    capabilities = AgentCapabilities(atif=True)

    @staticmethod
    def name():
        return "mimo-code"

    def __init__(self, *args, **kwargs):
        self.effective_parameters = consume_parameters(kwargs)
        kwargs["version"] = self.effective_parameters["version"]
        super().__init__(*args, **kwargs)
        self.setup_download_env = None
        self._instruction = ""
        self._executable = None

    def version(self):
        return package_version(phai_mimo_runtime.__file__)

    def configure_setup_downloads(self, download_env, route_lock):
        self.setup_download_env = dict(download_env)

    async def install(self, environment):
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phai/mimo-code"
        binary = await asyncio.to_thread(
            ensure_mimo,
            cache,
            version=self._version,
            download_env=self.setup_download_env,
        )
        root, executable, expected = native_installation(self._version)
        binary_name = PurePosixPath(executable).name
        stage = await install_runtime(
            binary,
            scratch_dir=cache,
            primary_root=root,
            fallback_root=fallback_installation(self._version)[0],
            exec_as_root=lambda command: self.exec_as_root(environment, command=command),
            exec_as_agent=lambda command: self.exec_as_agent(environment, command=command),
            upload_file=environment.upload_file,
            version_argv=lambda stage: [f"{stage}/{binary_name}", "--version"],
            expected_version=expected,
            binary_name=binary_name,
            exit_errors=(NonZeroAgentExitCodeError,),
        )
        self._executable = f"{stage}/{binary_name}"

    async def run(self, instruction, environment, context):
        self._instruction = instruction
        base_url = self._extra_env.get("OPENAI_BASE_URL") or self._extra_env.get("OPENAI_API_BASE")
        token = self._extra_env.get("OPENAI_API_KEY")
        if not base_url or not token:
            raise ValueError("MiMo Code requires OPENAI_BASE_URL and OPENAI_API_KEY from the relay")
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        observed = {}
        remote = self.environment_logs_dir.as_posix()
        try:
            path_result = await self.exec_as_agent(environment, command='printf %s "$PATH"')
            task_path = (path_result.stdout or "").strip()
            if path_result.return_code or not task_path:
                raise RuntimeError("Unable to read task-container PATH")
            argv, env = launch(
                token,
                self.model_name,
                remote,
                self.effective_parameters,
                executable=self._executable,
            )
            env["PATH"] = task_path
            observed.update(
                {
                    "argv": argv,
                    "env": {
                        key: ("[REDACTED]" if key == "OPENAI_API_KEY" else value)
                        for key, value in env.items()
                    },
                }
            )
            cfg = provider_config(base_url, self.model_name, self.effective_parameters)
            remote_cfg = env["MIMOCODE_CONFIG"]
            await self.exec_as_agent(
                environment,
                command="mkdir -p "
                + " ".join(
                    shlex.quote(env[key])
                    for key in (
                        "HOME",
                        "XDG_CONFIG_HOME",
                        "XDG_CACHE_HOME",
                        "XDG_DATA_HOME",
                        "XDG_STATE_HOME",
                        "MIMOCODE_HOME",
                    )
                ),
            )
            with tempfile.TemporaryDirectory() as folder:
                local_cfg = Path(folder) / "mimocode.json"
                local_cfg.write_text(json.dumps(cfg))
                # mimocode.json contains no secret (uses {env:OPENAI_API_KEY}); 0644
                # ensures non-root agent UIDs can read it when upload_file lands as 0:0.
                local_cfg.chmod(0o644)
                await environment.upload_file(local_cfg, remote_cfg)
            assignments = " ".join(key + '="$' + key + '"' for key in env)
            script = (
                'prompt="$PHAI_MIMO_INSTRUCTION"; unset PHAI_MIMO_INSTRUCTION; '
                "env -i "
                + assignments
                + " "
                + shlex.join(argv)
                + ' -- "$prompt"'
                + " > "
                + shlex.quote(remote + "/mimo-code.jsonl")
                + " 2> "
                + shlex.quote(remote + "/mimo-stderr.txt")
            )
            command = "bash -o pipefail -ec " + shlex.quote(script)
            try:
                with environment.scoped_exec_env(env):
                    await self.exec_as_agent(
                        environment,
                        command=command,
                        env={**env, "PHAI_MIMO_INSTRUCTION": instruction},
                    )
            except NonZeroAgentExitCodeError as err:
                logs = {}
                for name in ("mimo-code.jsonl", "mimo-stderr.txt"):
                    try:
                        path = self.logs_dir / name
                        await environment.download_file(remote + "/" + name, path)
                        logs[name] = path.read_text(errors="replace")
                    except Exception:
                        self.logger.exception("Unable to retrieve MiMo failure log %s", name)
                        logs[name] = ""
                status = re.match(r"Command failed \(exit (-?\d+)\):", str(err))
                diagnostic = failed_stream_summary(
                    logs["mimo-code.jsonl"],
                    int(status[1]) if status else "unknown",
                    logs["mimo-stderr.txt"],
                    sensitive_values=(token, instruction),
                )
                raise NonZeroAgentExitCodeError(diagnostic) from err
            await environment.download_file(
                remote + "/mimo-code.jsonl", self.logs_dir / "mimo-code.jsonl"
            )
            with suppress(Exception):
                await environment.download_file(
                    remote + "/mimo-stderr.txt", self.logs_dir / "mimo-stderr.txt"
                )
        finally:
            (self.logs_dir / "phai-mimo.json").write_text(
                json.dumps(
                    {
                        "mimo_version": self._version,
                        "model": self.model_name,
                        "model_relay_receipt": "execute.model_relay",
                        "effective_parameters": self.effective_parameters,
                        "observed": observed,
                    },
                    indent=2,
                )
            )

    def populate_context_post_run(self, context):
        path = self.logs_dir / "mimo-code.jsonl"
        if not path.is_file():
            return
        raw = path.read_text(errors="replace")
        trajectory, usage = build_mimo_trajectory(
            raw,
            instruction=self._instruction,
            model_name=self.model_name,
            version=self._version,
        )
        write_atif_trajectory(self.logs_dir / "trajectory.json", trajectory)
        if usage:
            context.n_input_tokens = usage["input_tokens"]
            context.n_output_tokens = usage["output_tokens"]
            context.n_cache_tokens = usage["cached_tokens"]
        context.cost_usd = None
        context.metadata = {
            **(context.metadata or {}),
            "mimo_version": self._version,
            "trajectory_format": trajectory["schema_version"],
        }
