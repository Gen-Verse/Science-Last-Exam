"""Harbor adapter: worker-side GUI Codex, separate from Terminal-Bench."""

import json

from functools import partial

from harbor.agents.model_connection import ModelConnectionSpec
from phai_codex_runtime import CODEX_VERSION, archive_spec, ensure_codex

from phai_codex_runtime.parameters import context_config, validate_upstream_api

from phai_gui.parameters import Budgets
from .parameters import validate_reasoning_effort
from phai_relay.shared.harness_version import package_version
from .runner import GuiRunner
from phai_gui.agent import GuiAgent


class CodexGuiAgent(GuiAgent):
    MODEL_CONNECTION = ModelConnectionSpec(default_provider="openai")
    cli_name = "codex"
    binary_attribute = "codex_binary"
    require_model_token = False

    def __init__(
        self,
        *args,
        version=CODEX_VERSION,
        max_steps=200,
        wall_timeout_sec=3600,
        initialization_timeout_sec=1200,
        gui_timeout_multiplier=1.0,
        gui_history_screenshots=6,
        gui_rate_limit_wait_sec=900,
        request_max_retries=0,
        stream_max_retries=0,
        reasoning_effort=None,
        upstream_api="responses",
        supports_system_message=True,
        config=None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        archive_spec(version)
        self.cli_version = version
        self.initialize_gui()
        validate_reasoning_effort(reasoning_effort)
        validate_upstream_api(upstream_api, supports_system_message)
        self.upstream_api = upstream_api
        self.supports_system_message = supports_system_message
        self.reasoning_effort = reasoning_effort
        self.config = context_config(config)
        self.budgets = Budgets.resolve(
            max_steps,
            wall_timeout_sec,
            initialization_timeout_sec,
            gui_timeout_multiplier,
            gui_history_screenshots,
            gui_rate_limit_wait_sec,
            request_max_retries,
            stream_max_retries,
        )

    @staticmethod
    def name():
        return "phai-codex-gui"

    def version(self):
        return package_version(__file__)

    async def setup(self, environment):
        await self.setup_runtime(partial(ensure_codex, version=self.cli_version))

    def make_runner(self, **kwargs):
        return GuiRunner(
            codex_binary=self.codex_binary,
            model=self.model_name.removeprefix("openai/"),
            reasoning_effort=self.reasoning_effort,
            config=self.config,
            **kwargs,
        )

    def _record_usage(self, context):
        for line in (self.logs_dir / "codex.jsonl").read_text().splitlines():
            event = json.loads(line)
            if event.get("type") == "turn.completed":
                usage = event.get("usage", {})
                context.n_input_tokens = (context.n_input_tokens or 0) + usage.get(
                    "input_tokens", 0
                )
                context.n_cache_tokens = (context.n_cache_tokens or 0) + usage.get(
                    "cached_input_tokens", 0
                )
                context.n_output_tokens = (context.n_output_tokens or 0) + usage.get(
                    "output_tokens", 0
                )
