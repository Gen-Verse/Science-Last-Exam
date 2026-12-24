# Claude Code GUI Harness

This package ([`harnesses/claude-code-gui/`](../../harnesses/claude-code-gui/)) runs a pinned native Claude Code CLI on the host worker to operate a remote Linux desktop exclusively through restricted GUI MCP tools and submit via `finish` (versions and locked dependencies are declared in [`phai-harness.toml`](../../harnesses/claude-code-gui/phai-harness.toml) and [`pyproject.toml`](../../harnesses/claude-code-gui/pyproject.toml)). It is separate from the container-shell [Claude Code CLI Harness](claude-code.md) and shares the vendored `phai-gui-common` runtime ([`harnesses/claude-code-gui/vendor/`](../../harnesses/claude-code-gui/vendor/)) — MCP server lifecycle, step/time budgets, `/submission/receipt.json` separate-verifier handoff, and `empty` self-check — with [Codex GUI Harness](codex-gui.md).

## Execution and Model Relay Hooks

- **Restricted GUI tool surface**: All built-in Claude Code shell and file tools are disabled (`--tools ''`); only the active episode's `gui_*` MCP tools and `finish` are exposed (`--strict-mcp-config --permission-mode dontAsk`). Controller URLs and bearer tokens are passed only to the trusted MCP child process, never to the Claude CLI environment.
- **Protocols and relay hooks**: Model routing follows `[model].provider` (`anthropic-messages` native forwarding by default, or `openai-chat` via pinned LiteLLM translation; see [Claude Code CLI Harness](claude-code.md)). The package's relay hook ([`relay_hooks.py`](../../harnesses/claude-code-gui/src/phai_claude_gui/relay_hooks.py)) enforces episode tool allowlists, trims forwarded screenshot history to the most recent `gui_history_screenshots` images while maintaining cache breakpoints, and rejects forbidden content blocks or leaked controller secrets (HTTP 403). Local `ModelRelay` executes a single upstream POST per request (`gui_rate_limit_wait_sec` in `parameters.toml` is an advisory declaration rather than a local retry loop).

## Configuration

Supply `SCIENTIFIC_SOFTWARE_OPERATION_CONTROLLER_URL` (or `SCIENTIFIC_GUI_CONTROLLER_URL`) and `SCIENTIFIC_SOFTWARE_OPERATION_CONTROLLER_TOKEN` (or `SCIENTIFIC_GUI_CONTROLLER_TOKEN`) in the shell or `--env-file` (never inside `.phai`; `phai` automatically bridges both spellings into the GUI runtime):

```toml
[harness]
path = "harnesses/claude-code-gui"

[harness.kwargs]
version = "2.1.353"
max_steps = 200
wall_timeout_sec = 3600
gui_timeout_multiplier = 1.5

[harness.harbor.trial]
timeout_multiplier = 1.5

[model]
provider = "anthropic-messages"
base_url = "https://api.anthropic.com"
name = "claude-sonnet-4-6"
auth_env = "ANTHROPIC_API_KEY"
```

GUI budget scaling matches [Codex GUI Configuration and Budgets](codex-gui.md#configuration-and-budgets). `context_window` (default `500000`) and `max_output_tokens` fall back to `[model]` fields; `request_max_retries` defaults to `0` unless explicitly configured.

<!-- parameters: claude-code-gui -->
The table below lists defaults and advisory documentation rather than an allowlist; types, enums, and ranges only emit warnings, and unknown keys pass through to the selected harness or upstream runtime.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `version` | string | `2.1.308` | Pinned native Claude Code version. Options include `2.1.308`, `2.1.327`, `2.1.353`. |
| `max_steps` | integer | `200` | GUI tool call budget including observe and finish; not scaled. |
| `wall_timeout_sec` | number | `3600` | Base solve wall budget; multiplied once by gui_timeout_multiplier. No upper bound: the Harbor agent timeout must cover initialization + resolved wall + finish. |
| `initialization_timeout_sec` | number | `1200` | Base controller initialization wait; multiplied once by gui_timeout_multiplier. |
| `gui_timeout_multiplier` | number | `1.0` | Package-owned multiplier for GUI wall/initialization and Claude startup/tool budgets, independent of Harbor trial multiplier. |
| `gui_history_screenshots` | integer | `6` | Keep up to the most recent N screenshots in forwarded history; automatic compaction resets history. |
| `gui_rate_limit_wait_sec` | number | `900` | Per-request relay 429 wait budget; scaled once by gui_timeout_multiplier. Zero disables waiting. |
| `context_window` | integer | `500000` | Claude automatic compaction window; known model catalog context limits still apply. |
| `request_max_retries` | integer | `0` | Claude model request retries; zero disables retries. |
| `max_output_tokens` | integer / unset | `unset` | Native Claude output token limit. |
| `tool_search` | boolean | `false` | Enable native Claude tool discovery. |
| `reasoning_effort` | string / unset | `unset` | Native Claude effort override. Options include `low`, `medium`, `high`, `xhigh`, `max`. |
| `api_timeout_ms` | integer / unset | `unset` | Optional API_TIMEOUT_MS request deadline in ms. The harness disables the runtime's socket idle timer so this configured deadline is in force. Unset uses native defaults unless the other timeout sets a request deadline; not scaled by gui_timeout_multiplier. |
| `stream_idle_timeout_ms` | integer / unset | `unset` | Optional CLAUDE_STREAM_IDLE_TIMEOUT_MS between-event limit; minimum 300000 ms. Also sets the request deadline when api_timeout_ms is unset. The harness disables the runtime's socket idle timer so the configured request deadline is in force. Unset uses native defaults unless the other timeout sets a request deadline; not scaled by gui_timeout_multiplier. |
<!-- /parameters: claude-code-gui -->

## Outputs and Verification Handoff

During execution, the trial's staged `agent/` directory records `result.json`, `claude.jsonl`, `claude.stderr`, `claude-launch.json` (redacted), `mcp.stderr`, and `artifacts/` (MCP session, controller receipt, and screen recording); after completion and staging cleanup, the published trial directory (`trials/<task>/`) retains Harbor's `result.json` (carrying `agent_result.metadata` and episode diagnostics), `receipt.json` (top-level `model_relay` counters), optional `trajectory.json`, and redacted `.phai-model-capture.jsonl`.

- **Separate-verifier receipt publication**: On `"finished"` or controller-confirmed `"timeout"` episodes, the harness uploads the validated controller receipt to `/submission/receipt.json` inside the trial workspace before the separate Harbor verifier runs. Failed episodes raise an execution error without uploading a receipt.
- **Budget exhaustion vs. errors**: Reaching `wall_timeout` or `max_steps` with a confirmed controller timeout records `execution_status: "timeout"` and preserves the verifier reward (`0` under SLE aggregation) without automatic retry. Exiting without `finish`, leaking controller credentials, or encountering upstream/controller faults fails the trial (`controller_failure` is classified as `environment_failure`).
- **Empty self-check**: `phai_claude_gui.empty:EmptyGuiAgent` ([`empty.py`](../../harnesses/claude-code-gui/src/phai_claude_gui/empty.py)) opens a desktop session and immediately invokes `finish` without calling a model.
