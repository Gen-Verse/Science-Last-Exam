# Codex GUI Harness

This package ([`harnesses/codex-gui/`](../../harnesses/codex-gui/)) runs a pinned native Codex CLI on the host worker to operate a remote Linux desktop exclusively through restricted GUI MCP tools and submit via `finish` (versions and locked dependencies are declared in [`phai-harness.toml`](../../harnesses/codex-gui/phai-harness.toml) and [`pyproject.toml`](../../harnesses/codex-gui/pyproject.toml)). It is separate from the container-shell [Codex CLI Harness](codex-cli.md) and shares the vendored `phai-gui-common` runtime ([`harnesses/codex-gui/vendor/`](../../harnesses/codex-gui/vendor/)) with [Claude Code GUI Harness](claude-code-gui.md).

## Execution and Upstream Protocols

- **Restricted GUI tool surface**: Codex launches in a `read-only` sandbox with shell execution, built-in image viewing, tool search, and code-mode disabled, connecting through a local socket shim to the trusted ScienceBench GUI MCP child process. Controller credentials are visible only to the MCP subprocess.
- **Upstream protocols and relay hooks**: `upstream_api` defaults to `"responses"` (native forwarding) and supports `"chat"` (pinned LiteLLM translation for Chat Completions endpoints; see [Codex CLI Upstream Protocol](codex-cli.md#upstream-protocol-upstream_api)). The package's relay hook ([`relay_hooks.py`](../../harnesses/codex-gui/src/phai_codex_gui/relay_hooks.py)) enforces the episode GUI tool allowlist across both protocols, trims forwarded screenshot history to the most recent `gui_history_screenshots` images, and rejects forbidden output items (`local_shell_call`, `custom_tool_call`, `web_search_call`) or leaked controller credentials (HTTP 403). Local `ModelRelay` sends a single upstream POST per request (`gui_rate_limit_wait_sec` in `parameters.toml` is an advisory declaration rather than a local retry loop).
- **Isolated locked runtimes**: Both the Codex/relay wrapper and the vendored GUI MCP server execute in their own frozen `uv` environments ([`harnesses/codex-gui/vendor/`](../../harnesses/codex-gui/vendor/) and [`src/phai_codex_gui/`](../../harnesses/codex-gui/src/phai_codex_gui/)).

## Configuration and Budgets

Supply `SCIENTIFIC_SOFTWARE_OPERATION_CONTROLLER_URL` (or `SCIENTIFIC_GUI_CONTROLLER_URL`) and `SCIENTIFIC_SOFTWARE_OPERATION_CONTROLLER_TOKEN` (or `SCIENTIFIC_GUI_CONTROLLER_TOKEN`, at least 24 characters) in the shell or `--env-file` (never inside `.phai`), and ensure each task directory contains `environment/task.json`:

```toml
[harness]
path = "harnesses/codex-gui"

[harness.kwargs]
version = "0.179.0"
max_steps = 200
wall_timeout_sec = 3600
initialization_timeout_sec = 1200
gui_timeout_multiplier = 1.5
gui_history_screenshots = 6
gui_rate_limit_wait_sec = 900
reasoning_effort = "medium"

[harness.harbor.trial]
timeout_multiplier = 1.5
```

Configure options under `[harness.kwargs]` (validated against [`parameters.toml`](../../harnesses/codex-gui/parameters.toml) and [`parameters.py`](../../harnesses/codex-gui/src/phai_codex_gui/parameters.py)):

<!-- parameters: codex-gui -->
The table below lists defaults and advisory documentation rather than an allowlist; types, enums, and ranges only emit warnings, and unknown keys pass through to the selected harness or upstream runtime.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `version` | string | `0.161.0` | Pinned Codex CLI version. Options include `0.161.0`, `0.173.0`, `0.179.0`. |
| `upstream_api` | string | `responses` | Model endpoint protocol: chat uses LiteLLM Chat Completions translation; responses forwards native Responses requests. |
| `supports_system_message` | boolean | `true` | Must stay true: GUI screenshots cannot use text-only translation; false is rejected. |
| `max_steps` | integer | `200` | GUI tool call budget including observe and finish; not scaled. |
| `wall_timeout_sec` | number | `3600` | Base solve wall budget; multiplied once by gui_timeout_multiplier. No upper bound: the Harbor agent timeout must cover initialization + resolved wall + finish. |
| `initialization_timeout_sec` | number | `1200` | Base controller initialization wait; multiplied once by gui_timeout_multiplier. |
| `gui_timeout_multiplier` | number | `1.0` | Package-owned multiplier for GUI wall/initialization and Codex startup/tool budgets, independent of Harbor trial multiplier. |
| `gui_history_screenshots` | integer | `6` | Keep only the most recent N screenshots in model history; preserve other parts and call ids. |
| `gui_rate_limit_wait_sec` | number | `900` | Per-request relay 429 wait budget; scaled once by gui_timeout_multiplier. Zero disables waiting. |
| `reasoning_effort` | string / unset | `unset` | Codex model reasoning effort; unset preserves the model default. Use medium for GPT GUI runs. Options include `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`. |
| `config` | object / unset | `unset` | Codex model_context_window and model_auto_compact_token_limit overrides (positive integers). |
| `request_max_retries` | integer | `0` | Optional Codex CLI retries; relay owns 429 waiting. |
| `stream_max_retries` | integer | `0` | Optional Codex CLI retries; relay owns 429 waiting. |
<!-- /parameters: codex-gui -->

## Outputs and Empty Self-Check

During execution, the staged `agent/` directory records `result.json`, `budgets.json`, `model_relay_session` counters, and `artifacts/` (MCP session, controller receipt, and screen recording); after completion and staging cleanup, the published trial directory (`trials/<task>/`) retains Harbor's `result.json` (with `agent_result.metadata` and episode budgets), `receipt.json` (top-level `model_relay` counters), optional `trajectory.json`, and redacted `.phai-model-capture.jsonl`.

- **Separate-verifier receipt and terminal classification**: Validated controller receipts for `"finished"` and controller-confirmed `"timeout"` episodes are published to `/submission/receipt.json` before the separate verifier runs, whereas failed episodes never upload a receipt. Budget exhaustion (`wall_timeout` or `max_steps`) confirmed by the controller records `execution_status: "timeout"` (`0` under SLE aggregation). Controller or screenshot faults record `agent_result.metadata.controller_failure` and classify as `environment_failure`; policy rejections (`model_tool_rejected`), leaked secrets (`controller_secret_rejected`), missing `finish`, or upstream errors fail the trial.
- **Empty self-check**: `phai_codex_gui.empty:EmptyGuiAgent` ([`empty.py`](../../harnesses/codex-gui/src/phai_codex_gui/empty.py)) opens a controller session and immediately calls `finish` to grade the untouched initial desktop without starting Codex or calling a model.
