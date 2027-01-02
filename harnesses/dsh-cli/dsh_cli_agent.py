"""Harbor DeepSeek Harness (dsh) CLI adapter using native OpenAI Chat Completions."""

import asyncio
import json
import os
import re
import shlex
import tempfile
from contextlib import suppress
from pathlib import Path

import phai_dsh_runtime
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent, NonZeroAgentExitCodeError
from phai_dsh_runtime.archive import (
    ensure_dsh_bundle,
    fallback_installation,
    native_installation,
)
from phai_dsh_runtime.environment import launch, policy_config, resolve_model_id
from phai_dsh_runtime.parameters import consume_parameters
from phai_dsh_runtime.stream import build_dsh_trajectory, failed_stream_summary

from phai_eval.sdk.atif import write_atif_trajectory
from phai_eval.sdk.harness_runtime import install_runtime
from phai_relay.shared.harness_version import package_version


class PlatformDshCli(BaseInstalledAgent):
    capabilities = AgentCapabilities(atif=True)

    @staticmethod
    def name():
        return "dsh-cli"

    def __init__(self, *args, **kwargs):
        self.effective_parameters = consume_parameters(kwargs)
        kwargs["version"] = self.effective_parameters["version"]
        super().__init__(*args, **kwargs)
        self.setup_download_env = None
        self._instruction = ""
        self._installation = None

    def version(self):
        return package_version(phai_dsh_runtime.__file__)

    def configure_setup_downloads(self, download_env, route_lock):
        self.setup_download_env = dict(download_env)

    async def install(self, environment):
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phai/dsh-cli"
        bundle = await asyncio.to_thread(
            ensure_dsh_bundle,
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
        base_url = self._extra_env.get("OPENAI_BASE_URL") or self._extra_env.get("OPENAI_API_BASE")
        token = self._extra_env.get("OPENAI_API_KEY")
        if not base_url or not token:
            raise ValueError(
                "DSH CLI requires OPENAI_BASE_URL and OPENAI_API_KEY from the trial relay"
            )
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        observed = {}
        remote = self.environment_logs_dir.as_posix()
        remote_policy = f"{remote}/dsh-home/policy.yml"
        remote_prompt = f"{remote}/dsh-home/prompt.txt"
        try:
            path_result = await self.exec_as_agent(environment, command='printf %s "$PATH"')
            task_path = (path_result.stdout or "").strip()
            if path_result.return_code or not task_path:
                raise RuntimeError("Unable to read task-container PATH")
            install_root, argv, env = launch(
                token,
                remote,
                remote_policy,
                self.effective_parameters,
                installation=self._installation,
            )
            env["PATH"] = f"{install_root}:{task_path}"
            observed.update(
                {
                    "argv": argv,
                    "env": {
                        key: ("[REDACTED]" if key == "DSH_RELAY_KEY" else value)
                        for key, value in env.items()
                    },
                }
            )
            policy = policy_config(base_url, self.model_name, self.effective_parameters)
            await self.exec_as_agent(
                environment,
                command="mkdir -p "
                + shlex.quote(env["HOME"])
                + " "
                + shlex.quote(env["DSH_HOME"])
                + " "
                + shlex.quote(env["XDG_CONFIG_HOME"])
                + " "
                + shlex.quote(env["XDG_CACHE_HOME"]),
            )
            try:
                with tempfile.TemporaryDirectory() as folder:
                    local_policy = Path(folder) / "policy.yml"
                    local_policy.write_text(json.dumps(policy))
                    local_policy.chmod(0o644)
                    await environment.upload_file(local_policy, remote_policy)

                    local_prompt = Path(folder) / "prompt.txt"
                    local_prompt.write_text(instruction)
                    local_prompt.chmod(0o644)
                    await environment.upload_file(local_prompt, remote_prompt)

                assignments = " ".join(key + '="$' + key + '"' for key in env)
                script = (
                    "env -i "
                    + assignments
                    + " "
                    + shlex.join(argv)
                    + " < "
                    + shlex.quote(remote_prompt)
                    + " > "
                    + shlex.quote(remote + "/dsh-cli.jsonl")
                    + " 2> "
                    + shlex.quote(remote + "/dsh-stderr.txt")
                )
                command = "bash -o pipefail -ec " + shlex.quote(script)
                with environment.scoped_exec_env(env):
                    await self.exec_as_agent(environment, command=command, env=env)
            except NonZeroAgentExitCodeError as err:
                logs = {}
                for name in ("dsh-cli.jsonl", "dsh-stderr.txt"):
                    try:
                        path = self.logs_dir / name
                        await environment.download_file(remote + "/" + name, path)
                        logs[name] = path.read_text(errors="replace")
                    except Exception:
                        self.logger.exception("Unable to retrieve DSH failure log %s", name)
                        logs[name] = ""
                status = re.match(r"Command failed \(exit (-?\d+)\):", str(err))
                diagnostic = failed_stream_summary(
                    logs["dsh-cli.jsonl"],
                    int(status[1]) if status else "unknown",
                    logs["dsh-stderr.txt"],
                    sensitive_values=(token, instruction),
                )
                raise NonZeroAgentExitCodeError(diagnostic) from err
            finally:
                with suppress(Exception):
                    await self.exec_as_agent(
                        environment, command="rm -f -- " + shlex.quote(remote_prompt)
                    )
            await environment.download_file(
                remote + "/dsh-cli.jsonl", self.logs_dir / "dsh-cli.jsonl"
            )
            with suppress(Exception):
                await environment.download_file(
                    remote + "/dsh-stderr.txt", self.logs_dir / "dsh-stderr.txt"
                )
        finally:
            (self.logs_dir / "phai-dsh.json").write_text(
                json.dumps(
                    {
                        "dsh_version": self._version,
                        "model": resolve_model_id(self.model_name) if self.model_name else None,
                        "model_relay_receipt": "execute.model_relay",
                        "effective_parameters": self.effective_parameters,
                        "observed": observed,
                    },
                    indent=2,
                )
            )

    def populate_context_post_run(self, context):
        path = self.logs_dir / "dsh-cli.jsonl"
        if not path.is_file():
            return
        raw = path.read_text(errors="replace")
        model_id = resolve_model_id(self.model_name) if self.model_name else self.model_name
        trajectory, usage = build_dsh_trajectory(
            raw,
            instruction=self._instruction,
            model_name=model_id,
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
            "dsh_version": self._version,
            "trajectory_format": trajectory["schema_version"],
        }
