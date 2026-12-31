"""Harbor ZCode CLI adapter using native OpenAI Chat Completions."""

import asyncio
import json
import os
import re
import shlex
import tempfile
from contextlib import suppress
from pathlib import Path

import phai_zcode_runtime
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent, NonZeroAgentExitCodeError
from phai_zcode_runtime.archive import (
    ensure_zcode_bundle,
    fallback_installation,
    native_installation,
)
from phai_zcode_runtime.environment import (
    PROMPT_BOOTSTRAP_JS,
    cli_config,
    launch,
    provider_config,
    resolve_model_id,
)
from phai_zcode_runtime.parameters import consume_parameters
from phai_zcode_runtime.stream import build_zcode_trajectory, failed_stream_summary

from phai_eval.sdk.atif import write_atif_trajectory
from phai_relay.shared.harness_version import package_version


class PlatformZCodeCli(BaseInstalledAgent):
    capabilities = AgentCapabilities(atif=True)

    @staticmethod
    def name():
        return "zcode-cli"

    def __init__(self, *args, **kwargs):
        self.effective_parameters = consume_parameters(kwargs)
        kwargs["version"] = self.effective_parameters["version"]
        super().__init__(*args, **kwargs)
        self.setup_download_env = None
        self._instruction = ""
        self._installation = None

    def version(self):
        return package_version(phai_zcode_runtime.__file__)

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
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phai/zcode-cli"
        bundle = await asyncio.to_thread(
            ensure_zcode_bundle,
            cache,
            version=self._version,
            download_env=self.setup_download_env,
        )
        root, node_bin, zcode_bin, builtin_path = native_installation(self._version)
        use_fallback = False
        prepared, _ = await self._try_exec(
            self.exec_as_root, environment, "mkdir -p " + shlex.quote(root)
        )
        if prepared is None:
            # Read-only rootfs containers cannot write /opt; install into an agent-owned
            # executable tree under /tmp so cap_drop: [ALL] + non-root containers succeed.
            fallback_root, fallback_node, fallback_zcode, fallback_builtin = fallback_installation(
                self._version
            )
            prepared, _ = await self._try_exec(
                self.exec_as_agent,
                environment,
                "mkdir -p -m 755 " + shlex.quote(fallback_root),
            )
            if prepared is None:
                raise RuntimeError("Cannot create ZCode installation directory")
            root, node_bin, zcode_bin, builtin_path = (
                fallback_root,
                fallback_node,
                fallback_zcode,
                fallback_builtin,
            )
            use_fallback = True

        remote_tar = (
            f"{root}/.phai-bundle.tar.gz"
            if use_fallback
            else f"/tmp/phai-zcode-{self._version}.tar.gz"
        )
        await environment.upload_file(bundle, remote_tar)
        q_root = shlex.quote(root)
        q_tar = shlex.quote(remote_tar)
        q_node = shlex.quote(node_bin)
        q_zcode = shlex.quote(zcode_bin)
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
                raise RuntimeError(f"Cannot extract ZCode bundle: {extract_detail[:200]}")
            chmod_cmd = "chmod -R a+rX " + q_root
            chmod_res, chmod_detail = await self._try_exec(
                self.exec_as_agent, environment, chmod_cmd
            )
            if chmod_res is None:
                chmod_res, chmod_detail = await self._try_exec(
                    self.exec_as_root, environment, chmod_cmd
                )
            if chmod_res is None:
                raise RuntimeError(f"Cannot mark ZCode bundle executable: {chmod_detail[:200]}")
            result, version_detail = await self._try_exec(
                self.exec_as_agent, environment, f"{q_node} {q_zcode} --version"
            )
        else:
            install_script = (
                f"tar xzf {q_tar} --no-same-owner -C {q_root}"
                f" && rm -f {q_tar}"
                f" && chmod -R a+rX {q_root}"
                f" && {q_node} {q_zcode} --version"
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
            raise RuntimeError(f"Uploaded ZCode CLI version mismatch: {stdout[:200]}")
        self._installation = (root, node_bin, zcode_bin, builtin_path)

    async def _ensure_agent_readable_secret(self, environment, remote_path):
        """Ensure an uploaded 0600 secret file is readable by the non-root agent UID.

        Under DockerUploadEnvironment + 0700 parent dir, _write_as_agent already writes
        with agent ownership so the first check succeeds without touching root. On a
        plain docker compose cp environment (root:root 0600), chown to the agent UID.
        """
        quoted = shlex.quote(remote_path)
        readable, _ = await self._try_exec(self.exec_as_agent, environment, f"[ -r {quoted} ]")
        if readable is not None:
            return
        ident, detail = await self._try_exec(self.exec_as_agent, environment, "id -u && id -g")
        ids = (ident.stdout or "").splitlines() if ident is not None else []
        if len(ids) != 2 or not all(v.isascii() and v.isdecimal() for v in ids):
            raise RuntimeError(f"Cannot resolve ZCode container user: {detail[:200]}")
        owner = ":".join(ids)
        chowned, chown_detail = await self._try_exec(
            self.exec_as_root,
            environment,
            f"chown -h {owner} {quoted} && chmod 600 {quoted}",
        )
        if chowned is None:
            raise RuntimeError(f"Cannot grant ZCode agent access to config: {chown_detail[:200]}")
        verified, verify_detail = await self._try_exec(
            self.exec_as_agent, environment, f"[ -r {quoted} ]"
        )
        if verified is None:
            raise RuntimeError(f"ZCode config remains unreadable by agent: {verify_detail[:200]}")

    async def _stage_run_files(
        self,
        environment,
        prov_payload,
        instruction,
        *,
        remote_provider,
        remote_cli_cfg,
        remote_bootstrap,
        remote_prompt,
    ):
        staged = (
            ("provider.json", json.dumps(prov_payload), 0o600, remote_provider),
            ("config.json", json.dumps(cli_config()), 0o644, remote_cli_cfg),
            ("prompt.cjs", PROMPT_BOOTSTRAP_JS, 0o644, remote_bootstrap),
            ("prompt.txt", instruction, 0o644, remote_prompt),
        )
        with tempfile.TemporaryDirectory() as folder:
            for name, content, mode, remote_path in staged:
                local = Path(folder) / name
                local.write_text(content)
                local.chmod(mode)
                await environment.upload_file(local, remote_path)
        await self._ensure_agent_readable_secret(environment, remote_provider)

    async def _collect_outputs(self, environment, remote, zcode_home):
        await environment.download_file(
            remote + "/zcode-cli.json", self.logs_dir / "zcode-cli.json"
        )
        with suppress(Exception):
            await environment.download_file(
                remote + "/zcode-stderr.txt", self.logs_dir / "zcode-stderr.txt"
            )
        remote_rollout = f"{remote}/zcode-rollout.jsonl"
        with suppress(Exception):
            collect_cmd = "sh -c " + shlex.quote(
                f"for f in {shlex.quote(zcode_home)}/.zcode/cli/rollout/model-io-*.jsonl; do "
                f'if [ -f "$f" ]; then cp "$f" {shlex.quote(remote_rollout)}; break; fi; '
                "done"
            )
            await self.exec_as_agent(environment, command=collect_cmd)
            await environment.download_file(remote_rollout, self.logs_dir / "zcode-rollout.jsonl")

    async def run(self, instruction, environment, context):
        self._instruction = instruction
        base_url = self._extra_env.get("OPENAI_BASE_URL") or self._extra_env.get("OPENAI_API_BASE")
        token = self._extra_env.get("OPENAI_API_KEY")
        if not base_url or not token:
            raise ValueError(
                "ZCode CLI requires OPENAI_BASE_URL and OPENAI_API_KEY from the trial relay"
            )
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        observed = {}
        remote = self.environment_logs_dir.as_posix()
        zcode_home = f"{remote}/zcode-data"
        remote_provider = f"{zcode_home}/provider.json"
        remote_cli_cfg = f"{zcode_home}/.zcode/cli/config.json"
        remote_bootstrap = f"{zcode_home}/prompt.cjs"
        remote_prompt = f"{zcode_home}/prompt.txt"
        try:
            path_result = await self.exec_as_agent(environment, command='printf %s "$PATH"')
            task_path = (path_result.stdout or "").strip()
            if path_result.return_code or not task_path:
                raise RuntimeError("Unable to read task-container PATH")
            install_root, argv, env = launch(
                remote,
                remote_provider,
                remote_bootstrap,
                self.effective_parameters,
                installation=self._installation,
            )
            env["PATH"] = f"{install_root}:{task_path}"
            observed.update({"argv": argv, "env": dict(env)})
            prov_payload = provider_config(
                base_url, token, self.model_name, self.effective_parameters
            )
            await self.exec_as_agent(
                environment,
                command="mkdir -p -m 700 "
                + shlex.quote(zcode_home)
                + " && chmod 700 "
                + shlex.quote(zcode_home)
                + " && mkdir -p "
                + shlex.quote(f"{zcode_home}/.zcode/cli")
                + " "
                + shlex.quote(env["XDG_CONFIG_HOME"])
                + " "
                + shlex.quote(env["XDG_CACHE_HOME"]),
            )
            try:
                await self._stage_run_files(
                    environment,
                    prov_payload,
                    instruction,
                    remote_provider=remote_provider,
                    remote_cli_cfg=remote_cli_cfg,
                    remote_bootstrap=remote_bootstrap,
                    remote_prompt=remote_prompt,
                )
                assignments = " ".join(key + '="$' + key + '"' for key in env)
                script = (
                    "env -i "
                    + assignments
                    + " "
                    + shlex.join(argv)
                    + ' --cwd "$PWD"'
                    + " < "
                    + shlex.quote(remote_prompt)
                    + " > "
                    + shlex.quote(remote + "/zcode-cli.json")
                    + " 2> "
                    + shlex.quote(remote + "/zcode-stderr.txt")
                )
                command = "bash -o pipefail -ec " + shlex.quote(script)
                with environment.scoped_exec_env(env):
                    await self.exec_as_agent(environment, command=command, env=env)
            except NonZeroAgentExitCodeError as err:
                logs = {}
                for name in ("zcode-cli.json", "zcode-stderr.txt"):
                    try:
                        path = self.logs_dir / name
                        await environment.download_file(remote + "/" + name, path)
                        logs[name] = path.read_text(errors="replace")
                    except Exception:
                        self.logger.exception("Unable to retrieve ZCode failure log %s", name)
                        logs[name] = ""
                status = re.match(r"Command failed \(exit (-?\d+)\):", str(err))
                diagnostic = failed_stream_summary(
                    logs["zcode-cli.json"],
                    int(status[1]) if status else "unknown",
                    logs["zcode-stderr.txt"],
                    sensitive_values=(token, instruction),
                )
                raise NonZeroAgentExitCodeError(diagnostic) from err
            finally:
                with suppress(Exception):
                    await self.exec_as_agent(
                        environment,
                        command="rm -f -- "
                        + shlex.quote(remote_provider)
                        + " "
                        + shlex.quote(remote_prompt),
                    )
            await self._collect_outputs(environment, remote, zcode_home)
        finally:
            (self.logs_dir / "phai-zcode.json").write_text(
                json.dumps(
                    {
                        "zcode_version": self._version,
                        "model": resolve_model_id(self.model_name) if self.model_name else None,
                        "model_relay_receipt": "execute.model_relay",
                        "effective_parameters": self.effective_parameters,
                        "observed": observed,
                    },
                    indent=2,
                )
            )

    def populate_context_post_run(self, context):
        path = self.logs_dir / "zcode-cli.json"
        rollout_path = self.logs_dir / "zcode-rollout.jsonl"
        if not path.is_file() and not rollout_path.is_file():
            return
        stdout_text = path.read_text(errors="replace") if path.is_file() else ""
        rollout_text = rollout_path.read_text(errors="replace") if rollout_path.is_file() else ""
        model_id = resolve_model_id(self.model_name) if self.model_name else self.model_name
        trajectory, usage = build_zcode_trajectory(
            stdout_text,
            instruction=self._instruction,
            model_name=model_id,
            version=self._version,
            rollout_text=rollout_text,
        )
        write_atif_trajectory(self.logs_dir / "trajectory.json", trajectory)
        if usage:
            context.n_input_tokens = usage["input_tokens"]
            context.n_output_tokens = usage["output_tokens"]
            context.n_cache_tokens = usage["cached_tokens"]
        context.cost_usd = None
        context.metadata = {
            **(context.metadata or {}),
            "zcode_version": self._version,
            "trajectory_format": trajectory["schema_version"],
        }
