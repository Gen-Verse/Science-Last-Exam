# Codex CLI Harness

This package ([`harnesses/codex-cli/`](../../harnesses/codex-cli/)) extends Harbor 0.23.0's `Codex` agent to run an exact, unmodified native Codex CLI binary inside Linux x86-64 task containers against your configured `[model]` endpoint (pinned versions and locked dependencies are declared in [`phai-harness.toml`](../../harnesses/codex-cli/phai-harness.toml) and [`uv.lock`](../../harnesses/codex-cli/uv.lock)). Interactive ChatGPT account login is never used. For desktop GUI tasks, use [Codex GUI Harness](codex-gui.md).

## Configuration

Point `[harness]` at the bundled package directory:

```toml
[harness]
path = "harnesses/codex-cli"

[harness.kwargs]
version = "0.180.0"

[harness.harbor.agent]
override_setup_timeout_sec = 1200
```

## Provisioning and Isolated Execution

- **Host-verified binary upload**: The host worker downloads the native npm tarball for the selected `version`, verifies its hardcoded SHA-512 digest ([`archive.py`](../../harnesses/codex-cli/phai_codex_runtime/archive.py)), caches it locally, and uploads the binary into `/opt/phai-codex/` inside the task container. Containers require only POSIX `sh` — no Node, npm, or outbound internet access. Unlisted `version` values fail before setup.
- **Isolation and logs**: Codex communicates exclusively with the host `ModelRelay` using a trial-scoped bearer token that is revoked before verifier execution. Web search and Responses WebSockets are disabled by default. After Harbor converts the native session into `trajectory.json` and cleans up temporary staging, each published trial directory (`trials/<task>/`) retains `result.json`, `receipt.json` (including top-level `model_relay` counters), `trajectory.json`, and redacted `.phai-model-capture.jsonl`. Implementation lives in [`codex_agent.py`](../../harnesses/codex-cli/codex_agent.py) and [`phai_codex_runtime/`](../../harnesses/codex-cli/phai_codex_runtime/).

## Upstream Protocol: `upstream_api`

Codex emits OpenAI Responses wire requests; `upstream_api` controls how `ModelRelay` forwards them:

| Value | Relay behavior | Target endpoints |
|---|---|---|
| `"responses"` (default) | Reconstructs protocol headers and forwards native requests to `<base_url>/responses` in a single POST, merging `[model] extra_body` while preserving encrypted reasoning items. | Native Responses API endpoints (OpenAI and compatible gateways). |
| `"chat"` | Translates Responses requests and tool calls to `/chat/completions` using the package's pinned LiteLLM environment (`litellm==1.108.12`). | Chat Completions-only servers (local vLLM/SGLang or OpenAI-compatible Chat APIs), or when `supports_system_message = false` is required. |

Protocol resolution order: explicit `upstream_api` (if it conflicts with `[model] provider`, `upstream_api` wins and emits a warning) → `[model] provider` (`openai-responses` or `openai-chat`) → default `"responses"`.

**Reasoning preservation**: Encrypted multi-turn reasoning (`encrypted_content`) is preserved only in `"responses"` mode; keep `"responses"` when evaluating native Responses models. When `"responses"` runs observe reasoning items without any `encrypted_content`, the run emits a diagnostic warning without altering scores.

## Protocol Fidelity and Model Catalog Handling

- **No silent parameter dropping**: `"chat"` mode disables LiteLLM `drop_params`: `reasoning.summary` and `text.verbosity` are explicitly stripped and counted in `translation_dropped`, while any other unsupported Responses field returns HTTP 400 (`translation_failures`).
- **System message merging**: With `supports_system_message = true` (default), leading consecutive plain-text `system` / `developer` messages are merged for single-system chat templates while mid-conversation system messages pass through unchanged.
- **Subagents and model catalog normalization**: Setting `subagents = false` disables multi-agent spawning. In `"chat"` mode, Codex `0.173.0+` automatically normalizes its bundled `model_catalog_json` so Codex emits standard top-level function tool definitions for `ChatBridge` translation instead of Responses-Lite private tool payloads. Explicit `config.model_catalog_json` overrides are preserved as authored.
- **Context window**: Setting `context_window` under `[model]` maps automatically to `config.model_context_window` and a 90% `config.model_auto_compact_token_limit` unless explicitly overridden in `[harness.kwargs.config]`.

### Text-Only Compatibility Mode for Strict Chat Templates

For chat templates that reject mid-turn `system` roles, set `supports_system_message = false` (rewrites plain-text `system` / `developer` turns into `user` text; multimodal histories return HTTP 400, and role rewriting should be noted when reporting results):

```toml
[harness.harbor.agent]
override_setup_timeout_sec = 1200

[harness.kwargs]
version = "0.180.0"
upstream_api = "chat"
supports_system_message = false

[model]
provider = "openai-chat"
base_url = "http://127.0.0.1:8000/v1"
name = "qwen-coder"
auth_env = "OPENAI_API_KEY"

[model.extra_body.chat_template_kwargs]
enable_thinking = false
```

## Parameters

Configure options under `[harness.kwargs]` (validated against [`parameters.toml`](../../harnesses/codex-cli/parameters.toml)):

<!-- parameters: codex-cli -->
The table below lists defaults and advisory documentation rather than an allowlist; types, enums, and ranges only emit warnings, and unknown keys pass through to the selected harness or upstream runtime.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `upstream_api` | string | `responses` | Upstream API: Chat Completions conversion or native Responses. |
| `request_max_retries` | integer | `0` | Codex HTTP request retry limit. |
| `stream_max_retries` | integer | `0` | Codex streaming response retry limit. |
| `supports_system_message` | boolean | `true` | Whether the upstream chat template accepts system messages. |
| `version` | string | `0.161.0` | Pinned Codex CLI version. Options include `0.161.0`, `0.173.0`, `0.179.0`, `0.180.0`. |
| `subagents` | boolean | `true` | Allow the CLI to spawn subagents. |
| `reasoning_effort` | string / unset | `unset` | Codex model reasoning effort. Options include `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`. |
| `reasoning_summary` | string / unset | `unset` | Codex model reasoning summary mode. |
| `web_search` | string / unset | `unset` | Harbor Codex web search option; the platform forces disabled. |
| `prompt_template_path` | string / unset | `unset` | Optional worker-local Jinja2 prompt template path. |
| `config` | object / string / unset | `unset` | Inline native Codex configuration. Context and compaction limits are passed through when authored; otherwise Codex uses its own defaults. |
<!-- /parameters: codex-cli -->
