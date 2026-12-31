"""Harbor adapter: worker-side GUI Claude, separate from Terminal-Bench."""

from functools import partial

from harbor.agents.model_connection import ModelConnectionSpec
from phai_claude_runtime.archive import CLAUDE_VERSION, ensure_claude
from phai_claude_runtime.parameters import consume_parameters, validate_capabilities

from phai_claude_runtime.stream import terminal_result, token_usage

from phai_gui.parameters import Budgets
from phai_relay.shared.harness_version import package_version
from .runner import GuiRunner
from phai_gui.agent import GuiAgent


class ClaudeCodeGuiAgent(GuiAgent):
    MODEL_CONNECTION = ModelConnectionSpec(
        default_provider="anthropic", api_key_envs=("ANTHROPIC_AUTH_TOKEN",)
    )
    cli_name = "claude"
    binary_attribute = "claude_binary"
    require_model_token = True

    def __init__(
        self,
        *args,
        version=CLAUDE_VERSION,
        max_steps=200,
        wall_timeout_sec=3600,
        initialization_timeout_sec=1200,
        gui_timeout_multiplier=1.0,
        gui_history_screenshots=6,
        gui_rate_limit_wait_sec=900,
        upstream_provider="anthropic-messages",
        context_window=500000,
        max_output_tokens=None,
        tool_search=False,
        reasoning_effort=None,
        request_max_retries=0,
        api_timeout_ms=None,
        stream_idle_timeout_ms=None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.cli_version = version
        self.initialize_gui()
        if upstream_provider not in {"anthropic-messages", "openai-chat"}:
            raise ValueError("upstream_provider must be anthropic-messages or openai-chat")
        validate_capabilities(context_window, max_output_tokens, tool_search)
        # Checked against the Claude runtime's own contract, as its launch reads these values.
        consume_parameters(
            {
                "version": version,
                "reasoning_effort": reasoning_effort,
                "api_timeout_ms": api_timeout_ms,
                "stream_idle_timeout_ms": stream_idle_timeout_ms,
            }
        )
        self.context_window = context_window
        self.max_output_tokens = max_output_tokens
        self.tool_search = tool_search
        self.reasoning_effort = reasoning_effort
        self.api_timeout_ms = api_timeout_ms
        self.stream_idle_timeout_ms = stream_idle_timeout_ms
        self.upstream_provider = upstream_provider
        self.budgets = Budgets.resolve(
            max_steps,
            wall_timeout_sec,
            initialization_timeout_sec,
            gui_timeout_multiplier,
            gui_history_screenshots,
            gui_rate_limit_wait_sec,
            request_max_retries=request_max_retries,
        )

    @staticmethod
    def name():
        return "phai-claude-code-gui"

    def version(self):
        return package_version(__file__)

    async def setup(self, environment):
        await self.setup_runtime(partial(ensure_claude, version=self.cli_version))

    def make_runner(self, **kwargs):
        return GuiRunner(
            claude_binary=self.claude_binary,
            model=self.model_name,
            context_window=self.context_window,
            max_output_tokens=self.max_output_tokens,
            tool_search=self.tool_search,
            reasoning_effort=self.reasoning_effort,
            api_timeout_ms=self.api_timeout_ms,
            stream_idle_timeout_ms=self.stream_idle_timeout_ms,
            **kwargs,
        )

    def _record_usage(self, context):
        result = terminal_result((self.logs_dir / "claude.jsonl").read_text(), 0)
        usage = token_usage(result)
        context.n_input_tokens = (context.n_input_tokens or 0) + usage["input_tokens"]
        context.n_cache_tokens = (context.n_cache_tokens or 0) + usage["cached_tokens"]
        context.n_output_tokens = (context.n_output_tokens or 0) + usage["output_tokens"]
