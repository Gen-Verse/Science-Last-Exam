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
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phai/dsh-cli"
        bundle = await asyncio.to_thread(
            ensure_dsh_bundle,
            cache,
            version=self._version,
            download_env=self.setup_download_env,
        )
        root, node_bin, dsh_bin = native_installation(self._version)
        use_fallback = False
        prepared, _ = await self._try_exec(
            self.exec_as_root, environment, "mkdir -p " + shlex.quote(root)
        )
        if prepared is None:
            # Read-only rootfs containers cannot write /opt; install into an agent-owned
            # executable tree under /tmp so cap_drop: [ALL] + non-root containers succeed.
            fallback_root, fallback_node, fallback_dsh = fallback_installation(self._version)
            prepared, _ = await self._try_exec(
                self.exec_as_agent,
                environment,
                "mkdir -p -m 755 " + shlex.quote(fallback_root),
            )
            if prepared is None:
                raise RuntimeError("Cannot create DSH installation directory")
            root, node_bin, dsh_bin = fallback_root, fallback_node, fallback_dsh
            use_fallback = True

        remote_tar = (
            f"{root}/.phai-bundle.tar.gz"
            if use_fallback
            else f"/tmp/phai-dsh-{self._version}.tar.gz"
        )
        await environment.upload_file(bundle, remote_tar)
        q_root = shlex.quote(root)
        q_tar = shlex.quote(remote_tar)
        q_node = shlex.quote(node_bin)
        q_dsh = shlex.quote(dsh_bin)
        extract_cmd = (
            f"sh -ec {shlex.quote(f'tar xzf {q_tar} --no-same-owner -C {q_root} && rm -f {q_tar}')}"
        )

        if use_fallback:
            extracted, extract_detail = await self._try_exec(
                self.exec_as_agent, environment, extract_cmd
            )
            if extracted is None:
                with suppress(Exception):
                    await self._try_exec(self.exec_as_agent, environment, "rm -f " + q_tar)
                raise RuntimeError(f"Cannot extract DSH bundle: {extract_detail[:200]}")
            chmod_cmd = "chmod -R a+rX " + q_root
            chmod_res, chmod_detail = await self._try_exec(
                self.exec_as_agent, environment, chmod_cmd
            )
            if chmod_res is None:
                chmod_res, chmod_detail = await self._try_exec(
                    self.exec_as_root, environment, chmod_cmd
                )
            if chmod_res is None:
                raise RuntimeError(f"Cannot mark DSH bundle executable: {chmod_detail[:200]}")
            result, version_detail = await self._try_exec(
                self.exec_as_agent, environment, f"{q_node} {q_dsh} --version"
            )
        else:
            install_script = (
                f"tar xzf {q_tar} --no-same-owner -C {q_root}"
                f" && rm -f {q_tar}"
                f" && chmod -R a+rX {q_root}"
                f" && {q_node} {q_dsh} --version"
            )
            result, version_detail = await self._try_exec(
                self.exec_as_root, environment, "sh -ec " + shlex.quote(install_script)
            )
            if result is None:
                with suppress(Exception):
                    await self._try_exec(self.exec_as_root, environment, "rm -f " + q_tar)

        stdout = (result.stdout or "").strip() if result is not None else version_detail
        if result is None or not re.search(
            r"(?<![0-9.])" + re.escape(self._version) + r"(?![0-9.])", stdout
        ):
            raise RuntimeError(f"Uploaded DSH CLI version mismatch: {stdout[:200]}")
        self._installation = (root, node_bin, dsh_bin)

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
