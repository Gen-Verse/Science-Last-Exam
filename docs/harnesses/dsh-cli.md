# DeepSeek Harness (DSH) CLI Harness

This package ([`harnesses/dsh-cli/`](../../harnesses/dsh-cli/)) extends Harbor 0.23.0's `BaseInstalledAgent` to run a pinned, unmodified native DeepSeek Harness CLI (`@deepseek-ai/dsh`) inside Linux x86-64 task containers over OpenAI Chat Completions (`openai-chat`). Pinned versions and locked dependencies are declared in [`phai-harness.toml`](../../harnesses/dsh-cli/phai-harness.toml) and [`uv.lock`](../../harnesses/dsh-cli/uv.lock).

## Configuration

Point `[harness]` at the bundled package directory and configure an `openai-chat` `[model]` endpoint:

```toml
[harness]
path = "harnesses/dsh-cli"

[harness.kwargs]
version = "0.3.0-rc.5"
reasoning_effort = "max"

[model]
provider = "openai-chat"
base_url = "https://api.deepseek.com/v1"
name = "deepseek-v4-1-flash-261214"
auth_env = "DEEPSEEK_API_KEY"
```

- `provider = "openai-chat"`: injects an `openai-completions` provider via Cordis `--patch`, forwarding `reasoning_effort`, `thinking`, and `max_completion_tokens` without implicit `temperature` or `seed` overrides.
- Real API keys stay inside the host `ModelRelay`; the task container receives only a temporary trial-scoped `DSH_RELAY_KEY` in process environment (never persisted to disk).

## Provisioning and Isolated Execution

- **Slim offline bundle upload**: The host worker downloads and verifies the pinned Node.js and `@deepseek-ai/dsh` archives, strips unused GUI/media assets so the unpacked runtime fits comfortably inside 512 MiB `/tmp` `tmpfs` mounts, and uploads the bundle into `/opt/phai-dsh/<version>/` (falling back automatically to `/tmp/phai-dsh/<version>/` on read-only root filesystems). Task containers need neither Node/npm nor outbound internet access.

## Parameters

Configure options under `[harness.kwargs]` (validated against [`parameters.toml`](../../harnesses/dsh-cli/parameters.toml)):

<!-- parameters: dsh-cli -->
The table below lists defaults and advisory documentation rather than an allowlist; types, enums, and ranges only emit warnings, and unknown keys pass through to the selected harness or upstream runtime.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `version` | string | `0.3.0-rc.5` | Pinned native DeepSeek Harness (@deepseek-ai/dsh) CLI version. Options include `0.3.0-rc.5`. |
| `reasoning_effort` | string / unset | `max` | Native DSH reasoning effort written to agent-default-model config. Options include `low`, `medium`, `high`, `max`. |
| `context_window` | integer | `1048576` | Model context window in tokens written to the DSH provider config. |
| `max_output_tokens` | integer | `393216` | Per-request max output tokens written to the DSH provider config. |
| `permission_mode` | string | `danger-full-access` | DSH headless permission mode inside the isolated container. |
<!-- /parameters: dsh-cli -->

## Logs and Diagnostics

Each published trial directory (`trials/<task>/`) contains `result.json`, `receipt.json`, redacted `trajectory.json` (converted via `phai_eval.sdk.atif` from `dsh-cli.jsonl` into ATIF-v1.6), `agent/phai-dsh.json` (CLI version, effective parameters, redacted environment, and `model_relay_receipt`), and redacted `.phai-model-capture.jsonl`.
