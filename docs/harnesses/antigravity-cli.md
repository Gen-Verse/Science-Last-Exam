# Antigravity CLI Harness

This package ([`harnesses/antigravity-cli/`](../../harnesses/antigravity-cli/)) extends Harbor 0.23.0's `BaseInstalledAgent` to run a pinned, unmodified native Antigravity CLI (`agy`) binary inside Linux x86-64 task containers (pinned versions and locked dependencies are declared in [`phai-harness.toml`](../../harnesses/antigravity-cli/phai-harness.toml) and [`uv.lock`](../../harnesses/antigravity-cli/uv.lock)).

## Configuration

Point `[harness]` at the bundled package directory and configure a `google-gemini` `[model]` endpoint:

```toml
[harness]
path = "harnesses/antigravity-cli"

[harness.kwargs]
version = "1.6.4"
reasoning_effort = "xhigh"

[model]
provider = "google-gemini"
base_url = "https://generativelanguage.googleapis.com"
name = "gemini-4-neon"
auth_env = "GEMINI_API_KEY"
```

- `provider = "google-gemini"`: set `base_url` to the service root **without** `/v1beta` (requests are sent to `<root>/v1beta/models/<model>:streamGenerateContent?alt=sse`). `ModelRelay` authenticates upstream calls with `x-goog-api-key`, accepts slash-separated model IDs (such as gateway `vendor/model` aliases while rejecting path traversal segments), and forwards native `thinkingConfig` and tool payloads.
- All model names (unless already prefixed with `gemini-api://`) are routed uniformly via `--model gemini-api://models/<name>` without tying execution to a hardcoded built-in model list. `context_window` and `max_output_tokens` can also be configured under `[model]` via the unified `token-limits` capability (explicit `[harness.kwargs]` overrides take precedence).
- Real API keys stay inside the host `ModelRelay`; the task container receives only a temporary trial-scoped `GEMINI_API_KEY` and `GOOGLE_GEMINI_BASE_URL`, revoked before verifier execution begins.

## Provisioning and Isolated Execution

- **Host-verified binary upload**: The host worker downloads and verifies the pinned SHA-256 `agy` binary and uploads it into `/opt/phai-antigravity/<version>/agy` (falling back automatically to `/tmp/phai-antigravity/<version>/agy` when the container uses a read-only root filesystem). Task containers need no outbound internet access or interactive login.
- **Per-hop output ceiling**: Native `agy` Gemini API requests send up to `65536` tokens per hop; `long_decode` remains `unsupported` unless explicitly verified.

## Parameters

Configure options under `[harness.kwargs]` (validated against [`parameters.toml`](../../harnesses/antigravity-cli/parameters.toml)):

<!-- parameters: antigravity-cli -->
The table below lists defaults and advisory documentation rather than an allowlist; types, enums, and ranges only emit warnings, and unknown keys pass through to the selected harness or upstream runtime.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `version` | string | `1.6.4` | Pinned native Antigravity CLI (agy) version. Options include `1.6.4`, `1.6.7`. |
| `reasoning_effort` | string / unset | `xhigh` | Native Antigravity CLI thinking level (--effort). Options include `low`, `medium`, `high`, `xhigh`, `max`. |
| `context_window` | integer / unset | `1048576` | Expected model context window in tokens (recorded in receipt metadata). |
| `max_output_tokens` | integer / unset | `65536` | Per-hop max output tokens (agy Gemini API sends 65536 per hop). |
| `long_decode` | string | `unsupported` | Long-decode continuation status recorded per SLE evaluation protocol. |
<!-- /parameters: antigravity-cli -->

## Logs and Diagnostics

Each published trial directory (`trials/<task>/`) contains `result.json`, `receipt.json`, redacted `trajectory.json` (converted via `phai_eval.sdk.atif` from `antigravity-cli.jsonl` into ATIF-v1.6), `agent/phai-antigravity.json` (CLI version, effective parameters, redacted environment, and `model_relay_receipt`), and redacted `.phai-model-capture.jsonl`.
