# MiniMax Code CLI Harness

This package ([`harnesses/minimax-code/`](../../harnesses/minimax-code/)) extends Harbor 0.23.0's `BaseInstalledAgent` to run a pinned, unmodified native MiniMax Code CLI (`@minimax-ai/code` / `mcode`) inside Linux x86-64 task containers (pinned versions and locked dependencies are declared in [`phai-harness.toml`](../../harnesses/minimax-code/phai-harness.toml) and [`uv.lock`](../../harnesses/minimax-code/uv.lock)).

## Configuration

Point `[harness]` at the bundled package directory and configure `[model]`:

```toml
[harness]
path = "harnesses/minimax-code"

[harness.kwargs]
version = "0.9.2"
reasoning_effort = "max"

[model]
provider = "anthropic-messages"
base_url = "https://api.minimax.io/anthropic"
name = "minimax-m4"
auth_env = "MINIMAX_API_KEY"
```

- `provider = "anthropic-messages"`: set `base_url` to the service root **without** `/v1` (requests go to `<root>/v1/messages`). The harness configures `custom_provider:phai/<model>` with `api: "anthropic-messages"` to send native `thinking`, `output_config.effort`, and `max_tokens`.
- `provider = "openai-chat"`: `ModelRelay` translates Anthropic Messages to OpenAI Chat Completions for Chat-only endpoints.
- Real API keys stay inside the host `ModelRelay`; the temporary `config.yaml` written for the trial is deleted immediately after agent completion.

## Provisioning and Isolated Execution

- **Slim offline bundle upload**: The host worker downloads and verifies the pinned Node.js and `@minimax-ai/code` archives, verifies native `better-sqlite3` bindings, prunes non-Linux platform binaries so the unpacked runtime fits comfortably inside 512 MiB `/tmp` `tmpfs` mounts, and uploads a self-contained world-readable bundle via `phai_eval.sdk.harness_runtime` into `/opt/phai-minimax/<version>/` (falling back automatically to `/tmp/phai-minimax/<version>/` on read-only root filesystems). Task containers require neither Node/npm nor outbound internet access. `context_window` and `max_output_tokens` can also be set under `[model]` via `token-limits`.

## Parameters

Configure options under `[harness.kwargs]` (validated against [`parameters.toml`](../../harnesses/minimax-code/parameters.toml)):

<!-- parameters: minimax-code -->
The table below lists defaults and advisory documentation rather than an allowlist; types, enums, and ranges only emit warnings, and unknown keys pass through to the selected harness or upstream runtime.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `version` | string | `0.9.2` | Pinned native MiniMax Code (mcode) CLI version. Options include `0.9.2`. |
| `reasoning_effort` | string / unset | `max` | Native MiniMax Code thinking effort. Options include `low`, `medium`, `high`, `xhigh`, `max`. |
| `context_window` | integer | `1000000` | Context window in tokens written to the custom provider model limit. |
| `max_output_tokens` | integer | `262144` | Per-request output token ceiling written to the custom provider model limit. |
| `prompt_mode` | string | `coding` | MiniMax Code exec prompt mode. |
| `permission` | string | `full` | MiniMax Code tool permission level in the isolated container. |
| `advisor` | string | `off` | MiniMax Code advisor mode. |
<!-- /parameters: minimax-code -->

## Logs and Diagnostics

Each published trial directory (`trials/<task>/`) contains `result.json`, `receipt.json`, redacted `trajectory.json` (converted via `phai_eval.sdk.atif` from `minimax-code.jsonl` into ATIF-v1.6), `agent/phai-minimax.json` (CLI version, effective parameters, redacted environment, and `model_relay_receipt`), and redacted `.phai-model-capture.jsonl`.
