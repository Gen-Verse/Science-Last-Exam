# ZCode CLI Harness

This package ([`harnesses/zcode-cli/`](../../harnesses/zcode-cli/)) extends Harbor 0.23.0's `BaseInstalledAgent` to run a pinned, unmodified native ZCode CLI (`zcode.cjs`) inside Linux x86-64 task containers over OpenAI Chat Completions (`openai-chat`). Pinned versions and locked dependencies are declared in [`phai-harness.toml`](../../harnesses/zcode-cli/phai-harness.toml) and [`uv.lock`](../../harnesses/zcode-cli/uv.lock).

## Configuration

Point `[harness]` at the bundled package directory and configure an `openai-chat` `[model]` endpoint:

```toml
[harness]
path = "harnesses/zcode-cli"

[harness.kwargs]
version = "0.18.4"
reasoning_effort = "max"

[model]
provider = "openai-chat"
base_url = "https://api.z.ai/api/paas/v4"
name = "glm-5.4"
auth_env = "ZAI_API_KEY"
```

- `provider = "openai-chat"`: writes an isolated `provider.json` using `openai-chat-completions` that maps `reasoning_effort` and `max_output_tokens` directly to `reasoning_effort` and `max_tokens` without implicit `temperature` or `seed` overrides.
- Real API keys stay inside the host `ModelRelay`; the temporary `provider.json` is deleted immediately after agent completion.

## Provisioning and Isolated Execution

- **Slim offline bundle upload**: The host worker verifies the pinned Node.js archive and streams only `zcode.cjs` and `zcode-builtin.json` (verifying individual SHA-256 digests without unpacking desktop GUI assets) so the unpacked runtime fits comfortably inside 512 MiB `/tmp` `tmpfs` mounts, uploading into `/opt/phai-zcode/<version>/` (falling back automatically to `/tmp/phai-zcode/<version>/` on read-only root filesystems). Task containers need neither Node/npm nor outbound internet access.

## Parameters

Configure options under `[harness.kwargs]` (validated against [`parameters.toml`](../../harnesses/zcode-cli/parameters.toml)):

<!-- parameters: zcode-cli -->
The table below lists defaults and advisory documentation rather than an allowlist; types, enums, and ranges only emit warnings, and unknown keys pass through to the selected harness or upstream runtime.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `version` | string | `0.18.4` | Pinned native ZCode CLI version (bundled in ZCode Desktop 4.2.1). Options include `0.18.4`. |
| `reasoning_effort` | string / unset | `max` | Native ZCode reasoningLevel mapped to reasoning_effort. Options include `low`, `medium`, `high`, `max`. |
| `context_window` | integer | `1048576` | Model context window in tokens written to the ZCode provider config. |
| `max_output_tokens` | integer | `128000` | Per-request max output tokens mapped to max_tokens in ZCode. |
| `mode` | string | `yolo` | ZCode CLI execution permission mode inside the isolated container. |
<!-- /parameters: zcode-cli -->

## Logs and Diagnostics

Each published trial directory (`trials/<task>/`) contains `result.json`, `receipt.json`, redacted `trajectory.json` (converted via `phai_eval.sdk.atif` from `zcode-cli.json` and rollout logs into ATIF-v1.6), `agent/phai-zcode.json` (CLI version, effective parameters, redacted environment, and `model_relay_receipt`), and redacted `.phai-model-capture.jsonl`.
