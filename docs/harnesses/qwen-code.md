# Qwen Code CLI Harness

This package ([`harnesses/qwen-code/`](../../harnesses/qwen-code/)) extends Harbor 0.23.0's `BaseInstalledAgent` to run a pinned, unmodified native Qwen Code CLI (`@qwen-code/qwen-code`) inside Linux x86-64 task containers over OpenAI Chat Completions (`openai-chat`). Pinned versions and locked dependencies are declared in [`phai-harness.toml`](../../harnesses/qwen-code/phai-harness.toml) and [`uv.lock`](../../harnesses/qwen-code/uv.lock).

## Configuration

Point `[harness]` at the bundled package directory and configure an `openai-chat` `[model]` endpoint:

```toml
[harness]
path = "harnesses/qwen-code"

[harness.kwargs]
version = "0.35.1"
reasoning_effort = "xhigh"

[model]
provider = "openai-chat"
base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
name = "qwen4-max"
auth_env = "DASHSCOPE_API_KEY"
```

- `provider = "openai-chat"`: strips any Harbor `openai/` prefix before forwarding to `/chat/completions`, preserving `enable_thinking`, `reasoning_effort`, `max_completion_tokens`, and `max_tokens`.
- Real API keys stay inside the host `ModelRelay`; `~/.qwen/settings.json` inside the container references only `envKey = "OPENAI_API_KEY"`, and the temporary relay token is injected solely via process environment.

## Provisioning and Isolated Execution

- **Offline bundle upload**: The host worker downloads and verifies the pinned Node.js and `@qwen-code/qwen-code` archives, packs them into a self-contained tarball, and uploads it into `/opt/phai-qwen/<version>/` (falling back automatically to `/tmp/phai-qwen/<version>/` on read-only root filesystems). Task containers need neither Node/npm nor outbound internet access.
- **Container memory**: On high-RAM hosts, allocate at least `2048` MiB (`memory_mb = 2048`) to task containers running `qwen-code` on Node.js 24 so V8 heap sizing does not hit cgroup OOM limits.
- **Safe mode**: `safe_mode = true` (default) passes `--safe-mode` to disable hooks, extensions, skills, and MCP servers inside the task container.

## Parameters

Configure options under `[harness.kwargs]` (validated against [`parameters.toml`](../../harnesses/qwen-code/parameters.toml)):

<!-- parameters: qwen-code -->
The table below lists defaults and advisory documentation rather than an allowlist; types, enums, and ranges only emit warnings, and unknown keys pass through to the selected harness or upstream runtime.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `version` | string | `0.35.1` | Pinned native Qwen Code CLI (@qwen-code/qwen-code) version. Options include `0.35.1`, `0.31.1`. |
| `reasoning_effort` | string / unset | `xhigh` | Native Qwen Code thinking effort; none disables thinking, null retains native default. Options include `none`, `low`, `medium`, `high`, `xhigh`, `max`. |
| `context_window` | integer / unset | `1000000` | Context window in tokens passed via generationConfig.contextWindowSize. |
| `max_output_tokens` | integer / unset | `262144` | Per-request output token ceiling (max_tokens and extra_body.max_completion_tokens). |
| `approval_mode` | string | `yolo` | Qwen Code headless tool approval mode. |
| `safe_mode` | boolean | `true` | Run Qwen Code with --safe-mode to disable hooks, extensions, skills, and MCP servers. |
| `temperature` | number / unset | `unset` | Optional sampling temperature; omission retains native default. |
| `top_p` | number / unset | `unset` | Optional nucleus sampling top_p; omission retains native default. |
<!-- /parameters: qwen-code -->

## Logs and Diagnostics

Each published trial directory (`trials/<task>/`) contains `result.json`, `receipt.json`, redacted `trajectory.json` (converted via `phai_eval.sdk.atif` from `qwen-code.jsonl` into ATIF-v1.6), `agent/phai-qwen.json` (CLI version, effective parameters, redacted environment, and `model_relay_receipt`), and redacted `.phai-model-capture.jsonl`.
