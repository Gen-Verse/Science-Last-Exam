"""Harbor KimiCode adapter with an isolated pinned native Node/CLI bundle."""

import asyncio
import json
import os
import re
import shlex
from contextlib import suppress
from pathlib import Path

import phai_kimi_runtime
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent, NonZeroAgentExitCodeError
from phai_kimi_runtime.archive import (
    ensure_kimi_bundle,
    fallback_installation,
    native_installation,
)
from phai_kimi_runtime.environment import launch
from phai_kimi_runtime.parameters import consume_parameters
from phai_kimi_runtime.stream import build_kimi_trajectory, failed_stream_summary

from phai_eval.sdk.atif import write_atif_trajectory
from phai_eval.sdk.harness_runtime import install_runtime
from phai_relay.shared.harness_version import package_version


class PlatformKimiCode(BaseInstalledAgent):
    capabilities = AgentCapabilities(atif=True)

    @staticmethod
    def name():
        return "kimi-code"

    def __init__(self, *args, **kwargs):
        self.effective_parameters = consume_parameters(kwargs)
        kwargs["version"] = self.effective_parameters["version"]
        super().__init__(*args, **kwargs)
        self.setup_download_env = None
        self._instruction = ""
        self._installation = None

    def version(self):
        return package_version(phai_kimi_runtime.__file__)

    def configure_setup_downloads(self, download_env, route_lock):
        self.setup_download_env = dict(download_env)

    async def install(self, environment):
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phai/kimi-code"
        bundle = await asyncio.to_thread(
            ensure_kimi_bundle,
            cache,
            version=self._version,
            download_env=self.setup_download_env,
        )
        root, *paths = native_installation(self._version)

        def staged_paths(stage):
            return tuple(stage + path.removeprefix(root) for path in paths)

        stage = await install_runtime(
            bundle,
            scratch_dir=cache,
            primary_root=root,
            fallback_root=fallback_installation(self._version)[0],
            exec_as_root=lambda command: self.exec_as_root(environment, command=command),
            exec_as_agent=lambda command: self.exec_as_agent(environment, command=command),
            upload_file=environment.upload_file,
            version_argv=lambda stage: [*staged_paths(stage)[:2], "--version"],
            expected_version=self._version,
            exit_errors=(NonZeroAgentExitCodeError,),
        )
        self._installation = (stage, *staged_paths(stage))

    async def run(self, instruction, environment, context):
        self._instruction = instruction
        base_url = self._extra_env.get("ANTHROPIC_BASE_URL")
        token = self._extra_env.get("ANTHROPIC_AUTH_TOKEN")
        if not base_url or not token:
            raise ValueError("Kimi Code requires the platform trial relay BASE_URL and AUTH_TOKEN")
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
                installation=self._installation,
            )
            env["PATH"] = task_path
            observed.update(
                {
                    "argv": argv,
                    "env": {
                        key: ("[REDACTED]" if key == "KIMI_MODEL_API_KEY" else value)
                        for key, value in env.items()
                    },
                }
            )
            assignments = " ".join(key + '="$' + key + '"' for key in env)
            script = (
                'mkdir -p "$HOME" "$KIMI_CODE_HOME"; '
                'printf %s "$PHAI_KIMI_INSTRUCTION" | env -i '
                + assignments
                + " "
                + shlex.join(argv)
                + " > "
                + shlex.quote(remote + "/kimi-code.jsonl")
                + " 2> "
                + shlex.quote(remote + "/kimi-stderr.txt")
            )
            command = "bash -o pipefail -ec " + shlex.quote(script)
            try:
                with environment.scoped_exec_env(env):
                    await self.exec_as_agent(
                        environment,
                        command=command,
                        env={**env, "PHAI_KIMI_INSTRUCTION": instruction},
                    )
            except NonZeroAgentExitCodeError as err:
                logs = {}
                for name in ("kimi-code.jsonl", "kimi-stderr.txt"):
                    try:
                        path = self.logs_dir / name
                        await environment.download_file(remote + "/" + name, path)
                        logs[name] = path.read_text(errors="replace")
                    except Exception:
                        self.logger.exception("Unable to retrieve Kimi failure log %s", name)
                        logs[name] = ""
                status = re.match(r"Command failed \(exit (-?\d+)\):", str(err))
                diagnostic = failed_stream_summary(
                    logs["kimi-code.jsonl"],
                    int(status[1]) if status else "unknown",
                    logs["kimi-stderr.txt"],
                    sensitive_values=(token, instruction),
                )
                raise NonZeroAgentExitCodeError(diagnostic) from err
            await environment.download_file(
                remote + "/kimi-code.jsonl", self.logs_dir / "kimi-code.jsonl"
            )
            with suppress(Exception):
                await environment.download_file(
                    remote + "/kimi-stderr.txt", self.logs_dir / "kimi-stderr.txt"
                )
        finally:
            (self.logs_dir / "phai-kimi.json").write_text(
                json.dumps(
                    {
                        "kimi_version": self._version,
                        "model": self.model_name,
                        "model_relay_receipt": "execute.model_relay",
                        "effective_parameters": self.effective_parameters,
                        "observed": observed,
                    },
                    indent=2,
                )
            )

    def populate_context_post_run(self, context):
        path = self.logs_dir / "kimi-code.jsonl"
        if not path.is_file():
            return
        raw = path.read_text(errors="replace")
        trajectory, usage = build_kimi_trajectory(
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
            "kimi_version": self._version,
            "trajectory_format": trajectory["schema_version"],
        }
