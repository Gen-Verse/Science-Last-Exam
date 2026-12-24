# Claude Code CLI Harness

This package ([`harnesses/claude-code/`](../../harnesses/claude-code/)) extends Harbor 0.23.0's `ClaudeCode` agent to run an exact, unmodified native Claude Code CLI binary inside Linux x86-64 task containers (pinned versions and locked dependencies are declared in [`phai-harness.toml`](../../harnesses/claude-code/phai-harness.toml) and [`uv.lock`](../../harnesses/claude-code/uv.lock)). For desktop GUI tasks, use [Claude Code GUI Harness](claude-code-gui.md).

## Configuration

Point `[harness]` at the bundled package directory and configure `[model]`:

```toml
[harness]
path = "harnesses/claude-code"

[harness.kwargs]
version = "2.1.308"

[model]
provider = "anthropic-messages"
base_url = "https://api.anthropic.com"
name = "claude-sonnet-4-6"
auth_env = "ANTHROPIC_API_KEY"
```

Model routing follows `[model].provider` (default `anthropic-messages`):

| `provider` | `base_url` format | `ModelRelay` behavior |
|---|---|---|
| `anthropic-messages` | Service root without `/v1` (requests go to `<root>/v1/messages`) | Reconstructs protocol authentication headers (`x-api-key`, `anthropic-version`) and forwards the Messages payload directly in a single POST, preserving thinking blocks, tools, and image content. |
| `openai-chat` | API prefix (typically ending in `/v1`) | Translates Anthropic Messages to OpenAI Chat Completions via the package's pinned LiteLLM environment for endpoints that do not serve Messages: maps `thinking` to `chat_template_kwargs.enable_thinking` and `output_config.effort` to `reasoning_effort`, records `thinking.budget_tokens` in `translation_dropped`, and rejects unrecognized extension fields with HTTP 400. |

Real API keys stay inside the host `ModelRelay`; the task container receives only a temporary trial-scoped `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_BASE_URL` pointing to the local relay, and the token is revoked before verifier execution begins.

## Provisioning and Isolated Execution

- **Host-verified binary upload**: The host worker detects the task container's C library (`glibc` or `musl`), downloads the pinned native archive, verifies its hardcoded SHA-512 digest ([`archive.py`](../../harnesses/claude-code/phai_claude_runtime/archive.py)), caches it on the host, and uploads the extracted binary to `/opt/phai-claude/` inside the container. Task containers need neither Node/npm nor outbound internet access. Unlisted `version` values fail closed before setup.
- **Isolated tool surface**: `HOME` and `CLAUDE_CONFIG_DIR` point to a trial-private directory. Enabled tools are `Bash`, `Read`, `Edit`, `Write`, `Grep`, `Glob`, and `TodoWrite`, plus `Agent` when `subagents = true` (subagents inherit the target model). Web search/fetch, plugins, skills, auto-updates, and telemetry are disabled; `ENABLE_TOOL_SEARCH` defaults to off and can be enabled via `tool_search = true` or `[model] tool_search = true`. All built-in Claude model aliases are bound to `[model].name`.
- **Completion criteria**: A trial succeeds only when the CLI exits `0`, emits a final `result` event with `is_error = false`, and reports `terminal_reason = "completed"`. See [`claude_code_agent.py`](../../harnesses/claude-code/claude_code_agent.py) and [`phai_claude_runtime/`](../../harnesses/claude-code/phai_claude_runtime/).

## Parameters

Configure options under `[harness.kwargs]` (validated against [`parameters.toml`](../../harnesses/claude-code/parameters.toml)):

- `context_window` (default `500000`, falling back to `[model] context_window`) configures the automatic compaction window without exceeding recognized catalog hard limits; `max_output_tokens` falls back to `[model] max_output_tokens`.
- `max_thinking_tokens` sets `MAX_THINKING_TOKENS` (models with adaptive thinking may ignore fixed budgets); `--effort` is omitted unless `reasoning_effort` is explicitly set.
- `api_timeout_ms` and `stream_idle_timeout_ms` control per-request and inter-event deadlines (disabling the runtime socket idle timer when either is set). Total per-task wall time remains governed by `[harness.harbor.agent] override_timeout_sec`.

<!-- parameters: claude-code -->
The table below lists defaults and advisory documentation rather than an allowlist; types, enums, and ranges only emit warnings, and unknown keys pass through to the selected harness or upstream runtime.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `version` | string | `2.1.308` | Pinned native Claude Code version. Options include `2.1.308`, `2.1.327`, `2.1.353`. |
| `subagents` | boolean | `false` | Allow the CLI to spawn subagents. |
| `max_turns` | integer / unset | `unset` | Optional maximum Claude turns; native default when omitted. |
| `max_output_tokens` | integer / unset | `unset` | Explicit native output token limit; omission preserves Claude default. |
| `tool_search` | boolean | `false` | Enable native Claude tool discovery. |
| `max_thinking_tokens` | integer / unset | `unset` | MAX_THINKING_TOKENS override; adaptive thinking may ignore this budget. |
| `reasoning_effort` | string / unset | `unset` | Native Claude effort override. Options include `low`, `medium`, `high`, `xhigh`, `max`. |
| `context_window` | integer | `500000` | Context and auto compaction window in tokens; recognized models retain their catalog hard limit. |
| `max_retries` | integer | `10` | Bounded native request retries, excluding the first attempt. |
| `permission_mode` | string | `bypassPermissions` | Claude native permissions in the isolated task container. |
| `api_timeout_ms` | integer / unset | `unset` | Optional API_TIMEOUT_MS request deadline in ms. The harness disables the runtime's socket idle timer so this configured deadline is in force. |
| `stream_idle_timeout_ms` | integer / unset | `unset` | Optional CLAUDE_STREAM_IDLE_TIMEOUT_MS between-event limit; minimum 300000 ms. Also sets the request deadline when api_timeout_ms is unset. The harness disables the runtime's socket idle timer so the configured request deadline is in force. |
<!-- /parameters: claude-code -->

## Logs and Diagnostics

Each published trial directory (`trials/<task>/`) contains `result.json`, `receipt.json` (recording top-level `model_relay` request, translation, and failure counters), redacted `trajectory.json` (converted by Harbor from Claude's `stream-json` session files prior to temporary staging cleanup), and redacted `.phai-model-capture.jsonl`.
