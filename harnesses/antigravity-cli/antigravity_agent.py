"""Harbor Antigravity CLI adapter using native Google Gemini Developer API."""

import asyncio
import json
import os
import re
import shlex
from contextlib import suppress
from pathlib import Path, PurePosixPath

import phai_antigravity_runtime
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent, NonZeroAgentExitCodeError
from phai_antigravity_runtime.archive import (
    ensure_antigravity,
    fallback_installation,
    native_installation,
)
from phai_antigravity_runtime.environment import launch
from phai_antigravity_runtime.parameters import consume_parameters
from phai_antigravity_runtime.stream import build_antigravity_trajectory, failed_stream_summary

from phai_eval.sdk.atif import write_atif_trajectory
from phai_eval.sdk.harness_runtime import install_runtime
from phai_relay.shared.harness_version import package_version


class PlatformAntigravity(BaseInstalledAgent):
    capabilities = AgentCapabilities(atif=True)

    @staticmethod
    def name():
        return "antigravity-cli"

    def __init__(self, *args, **kwargs):
        self.effective_parameters = consume_parameters(kwargs)
        kwargs["version"] = self.effective_parameters["version"]
        super().__init__(*args, **kwargs)
        self.setup_download_env = None
        self._instruction = ""
        self._executable = None

    def version(self):
        return package_version(phai_antigravity_runtime.__file__)

    def configure_setup_downloads(self, download_env, route_lock):
        self.setup_download_env = dict(download_env)

    async def install(self, environment):
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phai/antigravity"
        binary = await asyncio.to_thread(
            ensure_antigravity,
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
        base_url = self._extra_env.get("GOOGLE_GEMINI_BASE_URL")
        token = self._extra_env.get("GEMINI_API_KEY")
        if not base_url or not token:
            raise ValueError(
                "Antigravity CLI requires GOOGLE_GEMINI_BASE_URL and GEMINI_API_KEY from the relay"
            )
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        observed = {}
        try:
            remote = self.environment_logs_dir.as_posix()
            path_result = await self.exec_as_agent(environment, command='printf %s "$PATH"')
            task_path = (path_result.stdout or "").strip()
            if path_result.return_code or not task_path:
                raise RuntimeError("Unable to read task-container PATH")
            argv, env = launch(
                token,
                base_url,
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
                        key: ("[REDACTED]" if key == "GEMINI_API_KEY" else value)
                        for key, value in env.items()
                    },
                }
            )
            assignments = " ".join(key + '="$' + key + '"' for key in env)
            script = (
                'mkdir -p "$HOME" "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME"; '
                'prompt="$PHAI_AGY_INSTRUCTION"; unset PHAI_AGY_INSTRUCTION; '
                "env -i "
                + assignments
                + " "
                + shlex.join(argv)
                + ' --print "$prompt"'
                + " > "
                + shlex.quote(remote + "/antigravity-cli.jsonl")
                + " 2> "
                + shlex.quote(remote + "/antigravity-stderr.txt")
            )
            command = "bash -o pipefail -ec " + shlex.quote(script)
            try:
                with environment.scoped_exec_env(env):
                    await self.exec_as_agent(
                        environment,
                        command=command,
                        env={**env, "PHAI_AGY_INSTRUCTION": instruction},
                    )
            except NonZeroAgentExitCodeError as err:
                logs = {}
                for name in ("antigravity-cli.jsonl", "antigravity-stderr.txt"):
                    try:
                        path = self.logs_dir / name
                        await environment.download_file(remote + "/" + name, path)
                        logs[name] = path.read_text(errors="replace")
                    except Exception:
                        self.logger.exception("Unable to retrieve Antigravity failure log %s", name)
                        logs[name] = ""
                status = re.match(r"Command failed \(exit (-?\d+)\):", str(err))
                diagnostic = failed_stream_summary(
                    logs["antigravity-cli.jsonl"],
                    int(status[1]) if status else "unknown",
                    logs["antigravity-stderr.txt"],
                    sensitive_values=(token, instruction),
                )
                raise NonZeroAgentExitCodeError(diagnostic) from err
            await environment.download_file(
                remote + "/antigravity-cli.jsonl", self.logs_dir / "antigravity-cli.jsonl"
            )
            with suppress(Exception):
                await environment.download_file(
                    remote + "/antigravity-stderr.txt", self.logs_dir / "antigravity-stderr.txt"
                )
        finally:
            (self.logs_dir / "phai-antigravity.json").write_text(
                json.dumps(
                    {
                        "antigravity_version": self._version,
                        "model": self.model_name,
                        "model_relay_receipt": "execute.model_relay",
                        "effective_parameters": self.effective_parameters,
                        "observed": observed,
                    },
                    indent=2,
                )
            )

    def populate_context_post_run(self, context):
        path = self.logs_dir / "antigravity-cli.jsonl"
        if not path.is_file():
            return
        raw = path.read_text(errors="replace")
        trajectory, usage = build_antigravity_trajectory(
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
            "antigravity_version": self._version,
            "long_decode": self.effective_parameters["long_decode"],
            "trajectory_format": trajectory["schema_version"],
        }
