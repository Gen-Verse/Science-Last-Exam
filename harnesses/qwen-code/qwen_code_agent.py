"""Harbor Qwen Code adapter with an isolated pinned native Node/CLI bundle."""

import asyncio
import json
import os
import re
import shlex
import tempfile
from contextlib import suppress
from pathlib import Path

import phai_qwen_runtime
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent, NonZeroAgentExitCodeError
from phai_qwen_runtime.archive import (
    ensure_qwen_bundle,
    fallback_installation,
    native_installation,
)
from phai_qwen_runtime.environment import launch, settings_payload
from phai_qwen_runtime.parameters import consume_parameters
from phai_qwen_runtime.stream import build_qwen_trajectory, failed_stream_summary

from phai_eval.sdk.atif import write_atif_trajectory
from phai_relay.shared.harness_version import package_version


class PlatformQwenCode(BaseInstalledAgent):
    capabilities = AgentCapabilities(atif=True)

    @staticmethod
    def name():
        return "qwen-code"

    def __init__(self, *args, **kwargs):
        self.effective_parameters = consume_parameters(kwargs)
        kwargs["version"] = self.effective_parameters["version"]
        super().__init__(*args, **kwargs)
        self.setup_download_env = None
        self._instruction = ""
        self._installation = None

    def version(self):
        return package_version(phai_qwen_runtime.__file__)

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
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phai/qwen-code"
        bundle = await asyncio.to_thread(
            ensure_qwen_bundle,
            cache,
            version=self._version,
            download_env=self.setup_download_env,
        )
        root, node_bin, entry = native_installation(self._version)
        use_fallback = False
        prepared, _ = await self._try_exec(
            self.exec_as_root, environment, "mkdir -p " + shlex.quote(root)
        )
        if prepared is None:
            # Read-only rootfs containers cannot write /opt; install under /tmp so
            # extraction and chmod work even under cap_drop: [ALL] + non-root user.
            root, node_bin, entry = fallback_installation(self._version)
            prepared, _ = await self._try_exec(
                self.exec_as_agent,
                environment,
                "mkdir -p -m 755 " + shlex.quote(root),
            )
            if prepared is None:
                raise RuntimeError("Cannot create Qwen Code installation directory")
            use_fallback = True

        remote_tar = f"{root}/phai-qwen-{self._version}.tar.gz"
        await environment.upload_file(bundle, remote_tar)
        extract_script = (
            f"tar xzf {shlex.quote(remote_tar)} --no-same-owner -C {shlex.quote(root)}"
            f" && rm -f {shlex.quote(remote_tar)}"
            f" && chmod -R a+rX {shlex.quote(root)}"
        )
        if use_fallback:
            extracted, detail = await self._try_exec(
                self.exec_as_agent, environment, "sh -ec " + shlex.quote(extract_script)
            )
            if extracted is None:
                extracted, detail = await self._try_exec(
                    self.exec_as_root, environment, "sh -ec " + shlex.quote(extract_script)
                )
            if extracted is None:
                raise RuntimeError(f"Cannot extract Qwen Code bundle: {detail[:200]}")
            result, version_detail = await self._try_exec(
                self.exec_as_agent,
                environment,
                shlex.quote(node_bin) + " " + shlex.quote(entry) + " --version",
            )
        else:
            result, version_detail = await self._try_exec(
                self.exec_as_root,
                environment,
                "sh -ec "
                + shlex.quote(
                    extract_script + f" && {shlex.quote(node_bin)} {shlex.quote(entry)} --version"
                ),
            )
        stdout = (result.stdout or "").strip() if result is not None else version_detail
        if result is None or not re.search(
            r"(?<![0-9.])" + re.escape(self._version) + r"(?![0-9.])", stdout
        ):
            raise RuntimeError(f"Uploaded Qwen Code version mismatch: {stdout[:200]}")
        self._installation = (root, node_bin, entry)

    async def run(self, instruction, environment, context):
        self._instruction = instruction
        base_url = self._extra_env.get("OPENAI_BASE_URL") or self._extra_env.get("OPENAI_API_BASE")
        token = self._extra_env.get("OPENAI_API_KEY")
        if not base_url or not token:
            raise ValueError("Qwen Code requires OPENAI_BASE_URL and OPENAI_API_KEY from the relay")
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        observed = {}
        remote = self.environment_logs_dir.as_posix()
        try:
            path_result = await self.exec_as_agent(environment, command='printf %s "$PATH"')
            task_path = (path_result.stdout or "").strip()
            if path_result.return_code or not task_path:
                raise RuntimeError("Unable to read task-container PATH")
            node_bin = self._installation[1] if self._installation else None
            entry = self._installation[2] if self._installation else None
            argv, env = launch(
                token,
                base_url,
                self.model_name,
                remote,
                self.effective_parameters,
                node_bin=node_bin,
                entry=entry,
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
            cfg = settings_payload(base_url, self.model_name, self.effective_parameters)
            qwen_dir = f"{env['HOME']}/.qwen"
            remote_cfg = f"{qwen_dir}/settings.json"
            await self.exec_as_agent(
                environment,
                command="mkdir -p "
                + shlex.quote(qwen_dir)
                + " "
                + shlex.quote(env["XDG_CONFIG_HOME"])
                + " "
                + shlex.quote(env["XDG_CACHE_HOME"]),
            )
            with tempfile.TemporaryDirectory() as folder:
                local_cfg = Path(folder) / "settings.json"
                local_cfg.write_text(json.dumps(cfg))
                # settings.json contains no secret (uses envKey); 0644 ensures non-root
                # agent UIDs can read it when upload_file lands as 0:0.
                local_cfg.chmod(0o644)
                await environment.upload_file(local_cfg, remote_cfg)
            assignments = " ".join(key + '="$' + key + '"' for key in env)
            script = (
                'printf %s "$PHAI_QWEN_INSTRUCTION" | env -i '
                + assignments
                + " "
                + shlex.join(argv)
                + " > "
                + shlex.quote(remote + "/qwen-code.jsonl")
                + " 2> "
                + shlex.quote(remote + "/qwen-stderr.txt")
            )
            command = "bash -o pipefail -ec " + shlex.quote(script)
            try:
                with environment.scoped_exec_env(env):
                    await self.exec_as_agent(
                        environment,
                        command=command,
                        env={**env, "PHAI_QWEN_INSTRUCTION": instruction},
                    )
            except NonZeroAgentExitCodeError as err:
                logs = {}
                for name in ("qwen-code.jsonl", "qwen-stderr.txt"):
                    try:
                        path = self.logs_dir / name
                        await environment.download_file(remote + "/" + name, path)
                        logs[name] = path.read_text(errors="replace")
                    except Exception:
                        self.logger.exception("Unable to retrieve Qwen failure log %s", name)
                        logs[name] = ""
                status = re.match(r"Command failed \(exit (-?\d+)\):", str(err))
                diagnostic = failed_stream_summary(
                    logs["qwen-code.jsonl"],
                    int(status[1]) if status else "unknown",
                    logs["qwen-stderr.txt"],
                    sensitive_values=(token, instruction),
                )
                raise NonZeroAgentExitCodeError(diagnostic) from err
            await environment.download_file(
                remote + "/qwen-code.jsonl", self.logs_dir / "qwen-code.jsonl"
            )
            with suppress(Exception):
                await environment.download_file(
                    remote + "/qwen-stderr.txt", self.logs_dir / "qwen-stderr.txt"
                )
        finally:
            (self.logs_dir / "phai-qwen.json").write_text(
                json.dumps(
                    {
                        "qwen_version": self._version,
                        "model": self.model_name,
                        "model_relay_receipt": "execute.model_relay",
                        "effective_parameters": self.effective_parameters,
                        "observed": observed,
                    },
                    indent=2,
                )
            )

    def populate_context_post_run(self, context):
        path = self.logs_dir / "qwen-code.jsonl"
        if not path.is_file():
            return
        raw = path.read_text(errors="replace")
        trajectory, usage = build_qwen_trajectory(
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
            "qwen_version": self._version,
            "trajectory_format": trajectory["schema_version"],
        }
