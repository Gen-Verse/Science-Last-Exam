"""Harbor MiMo Code adapter with an isolated pinned native Linux x64 binary."""

import asyncio
import json
import os
import re
import shlex
import tempfile
from contextlib import suppress
from pathlib import Path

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

    async def _try_exec(self, runner, environment, command):
        """Return (result, '') on exit 0, or (None, detail) on non-zero exit."""
        try:
            result = await runner(environment, command=command)
        except NonZeroAgentExitCodeError as err:
            return None, str(err)
        if result.return_code != 0:
            detail = (result.stderr or result.stdout or f"exit {result.return_code}").strip()
            return None, detail
        return result, ""

    async def install(self, environment):
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phai/mimo-code"
        binary = await asyncio.to_thread(
            ensure_mimo,
            cache,
            version=self._version,
            download_env=self.setup_download_env,
        )
        root, executable, expected = native_installation(self._version)
        use_fallback = False
        prepared, _ = await self._try_exec(
            self.exec_as_root, environment, "mkdir -p " + shlex.quote(root)
        )
        if prepared is None:
            # Read-only rootfs containers cannot write /opt; create an agent-owned
            # executable directory under /tmp so uploads and chmod work under cap_drop.
            root, executable, _ = fallback_installation(self._version)
            prepared, _ = await self._try_exec(
                self.exec_as_agent,
                environment,
                "mkdir -p -m 755 " + shlex.quote(root),
            )
            if prepared is None:
                raise RuntimeError("Cannot create MiMo Code installation directory")
            use_fallback = True

        await environment.upload_file(binary, executable)
        quoted = shlex.quote(executable)
        if use_fallback:
            chmod_cmd = "chmod 555 " + quoted
            chmod_result, chmod_detail = await self._try_exec(
                self.exec_as_agent, environment, chmod_cmd
            )
            if chmod_result is None:
                chmod_result, chmod_detail = await self._try_exec(
                    self.exec_as_root, environment, chmod_cmd
                )
            if chmod_result is None:
                raise RuntimeError(f"Cannot mark MiMo Code binary executable: {chmod_detail[:200]}")
            result, version_detail = await self._try_exec(
                self.exec_as_agent, environment, quoted + " --version"
            )
        else:
            result, version_detail = await self._try_exec(
                self.exec_as_root,
                environment,
                "chmod 555 " + quoted + " && " + quoted + " --version",
            )
        stdout = (result.stdout or "").strip() if result is not None else version_detail
        if result is None or not re.search(
            r"(?<![0-9.])" + re.escape(expected) + r"(?![0-9.])", stdout
        ):
            raise RuntimeError(f"Uploaded MiMo Code binary version mismatch: {stdout[:200]}")
        self._executable = executable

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
