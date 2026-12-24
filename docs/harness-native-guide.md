# Native Harness Guide

[Back to Harbor Task and Agent Guide](harness-guide.md).

Native packages (`kind = "native"`) run scientific benchmarks directly in a Python worker process using `phai_eval.sdk`, without requiring Harbor or Docker unless the package explicitly declares a network-isolated `[evaluation]` container for untrusted candidate code. A complete runnable minimal example is bundled in [`examples/native-smoke/`](../examples/native-smoke/) and [`examples/native-smoke.phai`](../examples/native-smoke.phai).

## 1. Package Declaration (`phai-harness.toml`) and Layout

```text
examples/
  native-smoke.phai
  native-smoke/
    benchmark/
      tasks.json                Task IDs, questions, answer choices, and permutations
    harness/
      phai-harness.toml         Native manifest, required roles, entry command, self_check, and metrics
      parameters.toml           Advisory parameter defaults (samples_per_task, max_tokens)
      run.py                    Worker entry point reading PHAI_NATIVE_SPEC and writing results.json
```

Example `phai-harness.toml` with a locked `uv` runtime:

```toml
schema_version = 1
kind = "native"
version = "mybench-0.1.0"

[runtime]
kind = "uv"
python = "3.12"
lock = "uv.lock"

[roles]
required = ["agent"]

[entry]
command = ["python", "-m", "mybench.run"]

[capabilities]
resume = "per_task"

[self_check]
reference_agent = "reference"
empty_agent = "empty"
scoring_paths = ["src/mybench/grading.py", "pyproject.toml", "uv.lock"]
```

- `phai validate` inspects `phai-harness.toml`, optional `parameters.toml`, and `tasks.json` (`{"schema_version": 1, "tasks": [{"id": "..."}]}`) statically without importing package code or contacting models.
- Packages with their own external dependencies pin `pyproject.toml` + `uv.lock` (`runtime.kind = "uv"`); lightweight packages declaring `runtime = { kind = "worker" }` (such as [`examples/native-smoke/harness`](../examples/native-smoke/harness), which uses `httpx` and `phai_eval.sdk` from the repository environment) run directly in the host worker environment without a separate package lockfile.
- Packages may record resolved options in `results.json` under `effective_parameters` for provenance.

[`examples/native-smoke.phai`](../examples/native-smoke.phai) defaults to a local server at `http://127.0.0.1:8000/v1` (`Qwen/Qwen2.5-7B-Instruct`). Validate and run offline `reference` / `empty` self-checks directly, or override `[model]` with `--set` to test against a remote OpenAI-compatible API:

```bash
uv run phai validate examples/native-smoke.phai
uv run phai self-check examples/native-smoke.phai
OPENAI_API_KEY=... uv run phai run examples/native-smoke.phai \
  --set model.base_url=https://api.openai.com/v1 \
  --set model.name=gpt-4o-mini \
  --output-dir runs/native-smoke
uv run phai results runs/native-smoke
```

## 2. Model Roles, `PHAI_NATIVE_SPEC`, and `phai_eval.sdk`

`phai` passes the run specification via the JSON file at `PHAI_NATIVE_SPEC`, containing `input_dir` (the benchmark directory path; packages should treat it as read-only), writable `output_dir`, `selected_ids`, `kwargs`, `concurrency`, and per-role `models` connections (`base_url`, `name`, and a role-scoped temporary `api_key` pointing to the local `ModelRelay`). Never archive `PHAI_NATIVE_SPEC` or bearer tokens into output files, and configure HTTP clients with `trust_env=False`.

`PYTHONPATH` automatically exposes `phai_eval.sdk` (and the 13 `phai_relay.*` compatibility shims for existing packages):

- **Streaming requests and outage holds (`phai_eval.sdk.chat_sse`, `phai_eval.sdk.model_outage`)**: `stream_chat_completion` parses streaming SSE responses and records TTFT/token timing; `OutageHold(spec.get("model_outage_path"))` waits cleanly when an outage state file is active.
- **Bounded progress updates (`phai_eval.sdk.progress.ProgressWriter`)**: Optional helper for larger benchmarks that atomically writes `progress.json` on entry, on exit, and at most once every 10 seconds during execution (minimal packages such as [`examples/native-smoke/harness/run.py`](../examples/native-smoke/harness/run.py) can write `results.json` directly via `atomic_json`).
- **Redacted ATIF trajectories (`phai_eval.sdk.exchanges.ExchangeRecorder`, `phai_eval.sdk.exchange_transport.RecordingTransport`)**: Records model calls (delta-encoded across multi-turn histories via `phai_eval.sdk.wire_codec`) for the evaluated `agent` role only. After the worker exits, `phai` scrubs temporary tokens and converts `ExchangeRecorder` logs into ATIF v1.8 trajectories at `trajectories/<task>/sample-<n>.json` (packages that emit trajectory files directly, such as `examples/native-smoke`, may also write ATIF v1.6 JSON; setting `[execution] capture = "off"` skips trajectory conversion).

## 3. Result Classification and Failure Categories

Packages declaring `[metrics]` v1 write `"result_schema_version": 2` in `results.json` (and `progress.json` when used). Samples without a finite score must carry `status = "unscored"` and a valid `failure_category` so infrastructure or API errors are never misreported as `0` model scores:

| Native `status` / `failure_category` | `phai` category |
|---|---|
| `scored` | `scored` |
| `scorer_error`, or `failure_category` in `{"scorer", "judge_failure"}` | `grader_error` |
| `failure_category` in `{"resources", "environment"}` | `environment_failure` |
| `failure_category` in `{"batch_interrupted", "upstream_error"}` | `platform_failure` |
| `failure_category == "not_attempted"` | `unscored` |
| `failure_category` in `{"call_failure", "authentication", "authorization", "rate_limit", "model_or_endpoint", "provider_http", "provider_timeout", "provider_tls", "provider_transport", "provider_response"}` | `call_failure` |

Use `phai_eval.sdk.metric_samples.execution_outcome` and `validate_samples` to derive and validate per-sample `execution_outcome` fields consistently with the evaluation core.

## 4. Declarative Metric Contracts (`[metrics]` v1)

Both Native packages (`phai-harness.toml`) and Harbor benchmarks (`phai-benchmark.toml`) use the same `[metrics]` v1 schema to declare primary scores, diagnostic sub-metrics, multi-sample `pass@k` / `pass^k`, subset breakdowns, and `grader_error` sentinels:

```toml
[metrics]
schema_version = 1
sampling = { source = "execution", key = "samples_per_task" }
ks = [1, 2, 3, 4, 5]
grader_error = { key = "grader_error", value = 1 }

[[metrics.scopes]]
primary = "reward_repair"
score_type = "continuous"
denominator = "all_tasks"
zero_on = []
report = ["reward_repair", "equivalence_pass", "reward"]
success = { metric = "equivalence_pass", op = "==", threshold = 1 }

[[metrics.scopes.headline]]
name = "mean_repair"
kind = "task_mean"
value = "score"

[[metrics.scopes.headline]]
name = "pass_rate"
kind = "task_mean"
value = "success"
```

- `sampling`: Harbor benchmarks bind `{ source = "execution", key = "samples_per_task" }`; Native packages bind `{ fixed = N }`, `{ source = "harness.kwargs", key = "..." }`, or `{ source = "benchmark.overrides", key = "..." }`.
- `scopes`: An entry without `subset` aggregates across the full run; entries with `subset = "<name>"` aggregate over tasks declaring `metric_context.subset` (in `tasks.json` for Native packages, or in the JSON file named by `task_metadata` in `phai-benchmark.toml` for Harbor benchmarks, as in [`tasks/protocol-planning/phai-benchmark.toml`](../tasks/protocol-planning/phai-benchmark.toml)).
- `headline.kind`: Supports `task_mean` (`value = "score"` or `"success"`), `group_mean` (equal-weight mean across `group_by` groups), and `pooled_ratio` (summed `numerator` / `denominator` counts).
- `grader_error` (Harbor only): When the verifier's `reward.json` reports `<key> == <value>`, the trial classifies as `grader_error` and is excluded from scored denominators rather than counted as `0`.

## 5. Isolated Evaluation Containers (`[evaluation]`)

Native benchmarks that execute untrusted model-generated code (such as numerical solvers or simulations) can declare `container = "Dockerfile"` (relative to the package root) or an immutable `container = "<registry>/<repo>@sha256:<64-hex>"` under `[evaluation]` in `phai-harness.toml`. `phai` builds or resolves the image and supplies a network-disabled (`--network none`), read-only-rootfs, resource-capped container launcher in `spec["evaluation"]` with zero model credentials or Docker socket access.
