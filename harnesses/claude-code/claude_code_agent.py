"""Harbor ClaudeCode adapter with an isolated pinned native CLI."""

import asyncio
import json
import os
import re
import shlex
from pathlib import Path, PurePosixPath

import phai_claude_runtime
from harbor.agents.installed.base import NonZeroAgentExitCodeError
from harbor.agents.installed.claude_code import ClaudeCode
from phai_claude_runtime.archive import (
    LIBC_COMMAND,
    ensure_claude,
    native_installation,
)
from phai_claude_runtime.environment import launch
from phai_claude_runtime.parameters import consume_parameters
from phai_claude_runtime.stream import failed_stream_summary, terminal_result, token_usage

from phai_eval.sdk.harness_runtime import install_runtime
from phai_relay.shared.harness_version import package_version


class PlatformClaudeCode(ClaudeCode):
    def __init__(self, *args, **kwargs):
        self.effective_parameters = consume_parameters(kwargs)
        kwargs["version"] = self.effective_parameters["version"]
        super().__init__(*args, **kwargs)
        self.setup_download_env = None
        self._executable = None

    def version(self):
        return package_version(phai_claude_runtime.__file__)

    def configure_setup_downloads(self, download_env, route_lock):
        self.setup_download_env = dict(download_env)

    async def install(self, environment):
        detected = await environment.exec(
            command="sh -ec " + shlex.quote(LIBC_COMMAND), user="root"
        )
        libc = (detected.stdout or "").strip()
        if detected.return_code or libc not in {"glibc", "musl"}:
            raise RuntimeError("Cannot identify task libc: expected an x86_64 musl or glibc loader")
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phai/claude"
        binary = await asyncio.to_thread(
            ensure_claude,
            cache,
            version=self._version,
            libc=libc,
            download_env=self.setup_download_env,
        )
        root, executable, expected = native_installation(self._version)
        anchor, _, *relative_root = PurePosixPath(root).parts
        binary_name = PurePosixPath(executable).name
        stage = await install_runtime(
            binary,
            scratch_dir=cache,
            primary_root=root,
            fallback_root=str(PurePosixPath(anchor, "tmp", *relative_root)),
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
        base_url = self._extra_env.get("ANTHROPIC_BASE_URL")
        token = self._extra_env.get("ANTHROPIC_AUTH_TOKEN")
        if not base_url or not token:
            raise ValueError("Claude requires the platform trial relay BASE_URL and AUTH_TOKEN")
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
                        key: ("[REDACTED]" if key == "ANTHROPIC_AUTH_TOKEN" else value)
                        for key, value in env.items()
                    },
                }
            )
            assignments = " ".join(key + '="$' + key + '"' for key in env)
            # env -i exposes only explicit trial values; bash pipefail preserves failures
            # in both the prompt writer and Claude. Credentials and prompt stay out of argv.
            script = (
                'mkdir -p "$HOME" "$CLAUDE_CONFIG_DIR"; '
                'printf %s "$PHAI_CLAUDE_INSTRUCTION" | env -i '
                + assignments
                + " "
                + shlex.join(argv)
                + " > "
                + shlex.quote(remote + "/claude-code.txt")
                + " 2> "
                + shlex.quote(remote + "/claude-stderr.txt")
            )
            command = "bash -o pipefail -ec " + shlex.quote(script)
            try:
                with environment.scoped_exec_env(env):
                    result = await self.exec_as_agent(
                        environment,
                        command=command,
                        env={**env, "PHAI_CLAUDE_INSTRUCTION": instruction},
                    )
            except NonZeroAgentExitCodeError as err:
                logs = {}
                for name in ("claude-code.txt", "claude-stderr.txt"):
                    try:
                        path = self.logs_dir / name
                        await environment.download_file(remote + "/" + name, path)
                        logs[name] = path.read_text(errors="replace")
                    except Exception:
                        # A killed process may not have created either log. Keep
                        # the original exit failure even if retrieval also fails.
                        self.logger.exception("Unable to retrieve Claude failure log %s", name)
                        logs[name] = ""
                # Harbor 0.23.0 carries the status only in its exception message.
                status = re.match(r"Command failed \(exit (-?\d+)\):", str(err))
                diagnostic = failed_stream_summary(
                    logs["claude-code.txt"],
                    int(status[1]) if status else "unknown",
                    logs["claude-stderr.txt"],
                    sensitive_values=(token, instruction),
                )
                raise NonZeroAgentExitCodeError(diagnostic) from err
            await environment.download_file(
                remote + "/claude-code.txt", self.logs_dir / "claude-code.txt"
            )
            final = terminal_result(
                (self.logs_dir / "claude-code.txt").read_text(), result.return_code
            )
            counters = token_usage(final)
            # Harbor populates context after downloading native sessions. Keeping it
            # empty here allows Trial to invoke populate_context_post_run and emit ATIF.
            observed["usage"] = counters
            observed["cli_cost_usd_diagnostic"] = final.get("total_cost_usd")
        finally:
            (self.logs_dir / "phai-claude.json").write_text(
                json.dumps(
                    {
                        "claude_version": self._version,
                        "model": self.model_name,
                        "model_relay_receipt": "execute.model_relay",
                        "effective_parameters": self.effective_parameters,
                        "observed": observed,
                    },
                    indent=2,
                )
            )

    def _estimate_step_costs(self, steps):
        # PHAI prices usage with its trusted catalog; CLI/LiteLLM prices are diagnostic.
        for step in steps:
            if step.metrics:
                step.metrics.cost_usd = None
        return None

    def _convert_events_to_trajectory(self, session_dir):
        trajectory = super()._convert_events_to_trajectory(session_dir)
        if trajectory and trajectory.final_metrics:
            trajectory.final_metrics.total_cost_usd = None
        return trajectory

    def populate_context_post_run(self, context):
        # Harbor owns native session->ATIF parsing. Its cost estimate is not billing.
        super().populate_context_post_run(context)
        path = self.logs_dir / "claude-code.txt"
        if path.exists():
            try:
                counters = token_usage(terminal_result(path.read_text(), 0))
                context.n_input_tokens = counters["input_tokens"]
                context.n_output_tokens = counters["output_tokens"]
                context.n_cache_tokens = counters["cached_tokens"]
            except RuntimeError:
                # Failed native output must not hide the original run failure.
                return
            finally:
                context.cost_usd = None
