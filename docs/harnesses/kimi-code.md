# Kimi Code CLI Harness

This package ([`harnesses/kimi-code/`](../../harnesses/kimi-code/)) extends Harbor 0.23.0's `BaseInstalledAgent` to run a pinned, unmodified native Kimi Code CLI (`@moonshot-ai/kimi-code`) inside Linux x86-64 task containers (pinned versions and locked dependencies are declared in [`phai-harness.toml`](../../harnesses/kimi-code/phai-harness.toml) and [`uv.lock`](../../harnesses/kimi-code/uv.lock)).

## Configuration

Point `[harness]` at the bundled package directory and configure `[model]`:

```toml
[harness]
path = "harnesses/kimi-code"

[harness.kwargs]
version = "2.11.0"
reasoning_effort = "max"

[model]
provider = "anthropic-messages"
base_url = "https://api.moonshot.ai/anthropic"
name = "kimi-k3.2-flash"
auth_env = "KIMI_API_KEY"
```

- `provider = "anthropic-messages"`: set `base_url` to the service root **without** `/v1` (requests go to `<root>/v1/messages`). `ModelRelay` forwards Messages payloads directly, preserving thinking and tool fields.
- `provider = "openai-chat"`: `ModelRelay` translates Anthropic Messages to OpenAI Chat Completions for endpoints that only serve `/chat/completions`.
- Real API keys stay inside the host `ModelRelay`; the task container receives only a temporary trial-scoped `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_BASE_URL`, revoked before verifier execution begins.

## Provisioning and Isolated Execution

- **Offline bundle upload**: The host worker downloads and verifies the pinned Node.js and `@moonshot-ai/kimi-code` archives, packs them into a self-contained world-readable tarball via `phai_eval.sdk.harness_runtime`, and uploads it into `/opt/phai-kimi/<version>/` (falling back automatically to `/tmp/phai-kimi/<version>/` on read-only root filesystems). Task containers require neither Node/npm nor outbound internet access. `context_window` and `max_output_tokens` can also be set under `[model]` via `token-limits`.
- **Native protocol selection (`provider_type`)**: `provider_type = "auto"` selects `kimi` for built-in Kimi model prefixes (`k3*`, `k2*`, `kimi-*`) and `anthropic` (`/v1/messages`) for other models so custom models stay on Anthropic Messages rather than falling back to Chat Completions.

## Parameters

Configure options under `[harness.kwargs]` (validated against [`parameters.toml`](../../harnesses/kimi-code/parameters.toml)):

<!-- parameters: kimi-code -->
The table below lists defaults and advisory documentation rather than an allowlist; types, enums, and ranges only emit warnings, and unknown keys pass through to the selected harness or upstream runtime.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `version` | string | `2.11.0` | Pinned native Kimi Code CLI version. Options include `2.11.0`. |
| `reasoning_effort` | string / unset | `max` | Native Kimi Code thinking effort. Options include `low`, `medium`, `high`, `xhigh`, `max`. |
| `context_window` | integer / unset | `1048576` | Context window in tokens passed via KIMI_MODEL_MAX_CONTEXT_SIZE. |
| `max_output_tokens` | integer / unset | `unset` | Explicit per-request output ceiling; omission retains the native CLI default. |
| `provider_type` | string | `auto` | Kimi Code provider type: auto selects kimi for built-in Kimi models and anthropic for other models. |
| `temperature` | number / unset | `unset` | Optional sampling temperature; omission retains native default. |
| `top_p` | number / unset | `unset` | Optional nucleus sampling top_p; omission retains native default. |
<!-- /parameters: kimi-code -->

## Logs and Diagnostics

Each published trial directory (`trials/<task>/`) contains `result.json`, `receipt.json`, redacted `trajectory.json` (converted via `phai_eval.sdk.atif` from `kimi-code.jsonl` into ATIF-v1.6), `agent/phai-kimi.json` (CLI version, effective parameters, redacted environment, and `model_relay_receipt`), and redacted `.phai-model-capture.jsonl`.
