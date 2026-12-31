"""Harbor MiniMax Code adapter with an isolated pinned native Node/mcode bundle."""

import asyncio
import json
import os
import re
import shlex
import tempfile
from contextlib import suppress
from pathlib import Path

import phai_minimax_runtime
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent, NonZeroAgentExitCodeError
from phai_minimax_runtime.archive import ensure_minimax_bundle, native_installation
from phai_minimax_runtime.environment import launch, provider_config
from phai_minimax_runtime.parameters import consume_parameters
from phai_minimax_runtime.stream import build_minimax_trajectory, failed_stream_summary

from phai_eval.sdk.atif import write_atif_trajectory
from phai_relay.shared.harness_version import package_version


class PlatformMiniMaxCode(BaseInstalledAgent):
    capabilities = AgentCapabilities(atif=True)

    @staticmethod
    def name():
        return "minimax-code"

    def __init__(self, *args, **kwargs):
        self.effective_parameters = consume_parameters(kwargs)
        kwargs["version"] = self.effective_parameters["version"]
        super().__init__(*args, **kwargs)
        self.setup_download_env = None
        self._instruction = ""

    def version(self):
        return package_version(phai_minimax_runtime.__file__)

    def configure_setup_downloads(self, download_env, route_lock):
        self.setup_download_env = dict(download_env)

    async def install(self, environment):
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phai/minimax-code"
        bundle = await asyncio.to_thread(
            ensure_minimax_bundle,
            cache,
            version=self._version,
            download_env=self.setup_download_env,
        )
        root, node_bin, mcode_bin = native_installation(self._version)
        remote_tar = f"/tmp/phai-minimax-{self._version}.tar.gz"
        await environment.upload_file(bundle, remote_tar)
        script = (
            f"mkdir -p {shlex.quote(root)}"
            f" && tar xzf {shlex.quote(remote_tar)} --no-same-owner -C {shlex.quote(root)}"
            f" && rm -f {shlex.quote(remote_tar)}"
            f" && chmod -R a+rX {shlex.quote(root)}"
            f" && {shlex.quote(node_bin)} {shlex.quote(mcode_bin)} --version"
        )
        result = await self.exec_as_root(environment, command="sh -ec " + shlex.quote(script))
        stdout = (result.stdout or "").strip()
        if result.return_code or not re.search(
            r"(?<![0-9.])" + re.escape(self._version) + r"(?![0-9.])", stdout
        ):
            raise RuntimeError(f"Uploaded MiniMax Code version mismatch: {stdout[:200]}")

    async def run(self, instruction, environment, context):
        self._instruction = instruction
        base_url = self._extra_env.get("ANTHROPIC_BASE_URL")
        token = self._extra_env.get("ANTHROPIC_AUTH_TOKEN")
        if not base_url or not token:
            raise ValueError(
                "MiniMax Code requires the platform trial relay BASE_URL and AUTH_TOKEN"
            )
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        observed = {}
        remote = self.environment_logs_dir.as_posix()
        remote_cfg = f"{remote}/minimax-data/config.yaml"
        try:
            path_result = await self.exec_as_agent(environment, command='printf %s "$PATH"')
            task_path = (path_result.stdout or "").strip()
            if path_result.return_code or not task_path:
                raise RuntimeError("Unable to read task-container PATH")
            argv, env = launch(self.model_name, remote, self.effective_parameters)
            env["PATH"] = task_path
            observed.update({"argv": argv, "env": dict(env)})
            cfg = provider_config(base_url, token, self.model_name, self.effective_parameters)
            await self.exec_as_agent(
                environment,
                command="mkdir -p "
                + shlex.quote(env["HOME"])
                + " "
                + shlex.quote(env["MINIMAX_DATA_DIR"])
                + " "
                + shlex.quote(env["XDG_CONFIG_HOME"]),
            )
            try:
                with tempfile.TemporaryDirectory() as folder:
                    local_cfg = Path(folder) / "config.yaml"
                    local_cfg.write_text(json.dumps(cfg))
                    local_cfg.chmod(0o600)
                    await environment.upload_file(local_cfg, remote_cfg)
                assignments = " ".join(key + '="$' + key + '"' for key in env)
                script = (
                    'prompt="$PHAI_MINIMAX_INSTRUCTION"; unset PHAI_MINIMAX_INSTRUCTION; '
                    "env -i "
                    + assignments
                    + " "
                    + shlex.join(argv)
                    + ' "$prompt"'
                    + " > "
                    + shlex.quote(remote + "/minimax-code.jsonl")
                    + " 2> "
                    + shlex.quote(remote + "/minimax-stderr.txt")
                )
                command = "bash -o pipefail -ec " + shlex.quote(script)
                with environment.scoped_exec_env(env):
                    await self.exec_as_agent(
                        environment,
                        command=command,
                        env={**env, "PHAI_MINIMAX_INSTRUCTION": instruction},
                    )
            except NonZeroAgentExitCodeError as err:
                logs = {}
                for name in ("minimax-code.jsonl", "minimax-stderr.txt"):
                    try:
                        path = self.logs_dir / name
                        await environment.download_file(remote + "/" + name, path)
                        logs[name] = path.read_text(errors="replace")
                    except Exception:
                        self.logger.exception("Unable to retrieve MiniMax failure log %s", name)
                        logs[name] = ""
                status = re.match(r"Command failed \(exit (-?\d+)\):", str(err))
                diagnostic = failed_stream_summary(
                    logs["minimax-code.jsonl"],
                    int(status[1]) if status else "unknown",
                    logs["minimax-stderr.txt"],
                    sensitive_values=(token, instruction),
                )
                raise NonZeroAgentExitCodeError(diagnostic) from err
            finally:
                with suppress(Exception):
                    await self.exec_as_agent(
                        environment, command="rm -f -- " + shlex.quote(remote_cfg)
                    )
            await environment.download_file(
                remote + "/minimax-code.jsonl", self.logs_dir / "minimax-code.jsonl"
            )
            with suppress(Exception):
                await environment.download_file(
                    remote + "/minimax-stderr.txt", self.logs_dir / "minimax-stderr.txt"
                )
        finally:
            (self.logs_dir / "phai-minimax.json").write_text(
                json.dumps(
                    {
                        "minimax_version": self._version,
                        "model": self.model_name,
                        "model_relay_receipt": "execute.model_relay",
                        "effective_parameters": self.effective_parameters,
                        "observed": observed,
                    },
                    indent=2,
                )
            )

    def populate_context_post_run(self, context):
        path = self.logs_dir / "minimax-code.jsonl"
        if not path.is_file():
            return
        raw = path.read_text(errors="replace")
        trajectory, usage = build_minimax_trajectory(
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
            "minimax_version": self._version,
            "trajectory_format": trajectory["schema_version"],
        }
