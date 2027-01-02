# Harbor Task and Agent Guide

This guide describes how Harbor task directories and custom Harbor agents integrate with the local `phai` evaluation engine (`harbor==0.23.0`). Runnable minimal references live in [`examples/harbor-smoke/`](../examples/harbor-smoke/) and [`examples/harbor-smoke.phai`](../examples/harbor-smoke.phai); Native `phai_eval.sdk` packages are covered in the [Native Harness Guide](harness-native-guide.md).

## 1. Self-Contained Harbor Task Directories

Each Harbor task lives in its own directory with no symlinks or parent-directory escapes:

```text
linear-fit-calibration/
  task.toml              Harbor task configuration: timeouts, container resources, and verifier mode
  instruction.md         Model-visible task specification
  environment/
    Dockerfile           Solver container build recipe and task-visible inputs
  solution/
    solve.sh             Optional reference solution for zero-model self-check
  tests/
    Dockerfile           Optional separate verifier image recipe (recommended when references are withheld)
    test.sh              Verifier entry point writing /logs/verifier/reward.txt or reward.json
  phai.toml              Optional read-only data mounts
```

| File or directory | Purpose |
|---|---|
| `task.toml`, `instruction.md` | Required. `phai` discovers tasks by `task.toml`; Harbor parses budgets, container limits, and verifier mode from it. |
| `environment/` | `Dockerfile` (or `docker-compose.yaml`) and model-visible input files. |
| `tests/` | Verifier entry point and grading assets. When `task.toml` sets `[verifier] environment_mode = "separate"` or `[verifier.environment]`, `tests/` builds and runs as a separate verifier container. |
| `solution/` | Optional reference script executed by `phai self-check --mode reference`. |
| `data/`, `phai.toml` | Optional read-only `input` mounts into the container. |

### Shared vs. Separate Verifier Isolation

Harbor selects verifier mode from `task.toml` (`tests/Dockerfile` alone does **not** switch a task out of `shared` mode):

- **Separate verifier container (used by all 107 SLE capability tasks)**: Explicitly declare `environment_mode = "separate"` under `[verifier]` or define `[verifier.environment]` in `task.toml` (using `tests/Dockerfile` as the verifier image build context), and transfer solver outputs either through Harbor's `/logs/artifacts` convention or by declaring `artifacts = [{ source = "/submission", destination = "submission" }]` in `task.toml`. Withheld references and grading helpers in `tests/` never enter the solver container, and `phai` revokes the `agent` `ModelRelay` token before launching the verifier.
- **Shared container (lightweight single-Dockerfile tasks such as [`examples/harbor-smoke`](../examples/harbor-smoke))**: When `task.toml` omits `environment_mode = "separate"` and `[verifier.environment]`, Harbor runs `tests/test.sh` inside the task container after the agent finishes (even if a `tests/Dockerfile` file exists). `phai` still revokes the `agent` token before grading, but full filesystem isolation of withheld references requires explicit separate verifier configuration in `task.toml`.

Minimal `task.toml` (uncomment `environment_mode = "separate"` — or add `[verifier.environment]` — together with `tests/Dockerfile` and `artifacts` mappings when isolating withheld reference data):

```toml
version = "1.0"

[metadata]
domain = "physics"

[agent]
timeout_sec = 1800

[verifier]
timeout_sec = 300
# environment_mode = "separate"

[environment]
build_timeout_sec = 600
cpus = 2
memory_mb = 4096
storage_mb = 4096
```

### Multi-Task Benchmarks and `phai-benchmark.toml`

Group multiple task directories under a shared benchmark root. Place an optional `phai-benchmark.toml` at the benchmark root to declare required model roles (`[roles]`) and custom metric aggregation (`[metrics]`; see [Declarative Metric Contracts](harness-native-guide.md#4-declarative-metric-contracts-metrics-v1)), as in [`tasks/scientific-computing/phai-benchmark.toml`](../tasks/scientific-computing/phai-benchmark.toml), [`tasks/protocol-planning/phai-benchmark.toml`](../tasks/protocol-planning/phai-benchmark.toml), [`tasks/scientific-software-operation/phai-benchmark.toml`](../tasks/scientific-software-operation/phai-benchmark.toml), and [`tasks/experiment-observation/phai-benchmark.toml`](../tasks/experiment-observation/phai-benchmark.toml).

When a `Dockerfile` declares `ARG PHAI_MIRROR_*` build arguments, the local Docker builder automatically supplies the 21 official upstream registry defaults (`pypi.org`, `registry.npmjs.org`, `deb.debian.org`, `conda-forge`, etc.), with matching host environment variables taking precedence if set.

### Read-Only Input Mounts (`phai.toml`) and Verifier Outputs

Local execution supports read-only `input` mounts from a task's `data/` directory via `phai.toml`:

```toml
[[mounts]]
kind = "input"
source = "data/table.csv"
target = "/work/input/table.csv"
```

- `source` resolves inside the task directory and is mounted read-only at absolute container path `target` (which must not overlap `/logs`, `/tests`, `/verifier`, or system directories).
- Verifiers write scalar rewards to `/logs/verifier/reward.txt` or structured metric dictionaries (such as `reward`, `reward_repair`, `equivalence_pass`, `grader_error`) to `/logs/verifier/reward.json`.

### Model-Graded Verifiers (`judge` Role)

Benchmarks whose verifier calls an LLM judge declare both roles in `phai-benchmark.toml`:

```toml
[roles]
required = ["agent", "judge"]
```

Configure `[models.agent]` and `[models.judge]` (`openai-chat`) in `.phai`. Before the verifier runs, `phai` revokes the `agent` token and injects `PHAI_JUDGE_BASE_URL`, `PHAI_JUDGE_API_KEY` (a judge-scoped temporary relay token), and `PHAI_JUDGE_MODEL` for verification only. Judge failures classify as `grader_error` rather than `0` scores, and judge token usage is tallied separately under `tokens.judge`.

## 2. Switching Harbor Agents

See [Harness Support and Package Inventory](harnesses/README.md) for the full list of bundled packages. `[harness]` supports three forms:

| Mode | `.phai` syntax | Execution model |
|---|---|---|
| Built-in `terminus-2` | Omit `agent` or set `agent = "terminus-2"` | Host worker drives the solver container over `tmux`. |
| Built-in `mini` | `agent = "mini"` (parameters under `[harness.kwargs]`) | Runs pinned `mini-swe-agent` (`2.4.6`) against the per-trial `ModelRelay`. |
| Packaged `BaseAgent` | `path = "harnesses/claude-code"` (directory with `phai-harness.toml`) | Runs inside the package's cached `uv.lock` environment on the host and interacts with the container or GUI controller. |

All model traffic flows through the per-trial `ModelRelay`, which merges `[model] extra_body`, translates protocols when configured, captures redacted model exchanges, and isolates real API keys from containers. When a task's `main` container uses `network_mode: none` or exclusively `internal: true` Compose networks (including via `service:<sibling>`), local execution automatically binds `ModelRelay` to a host-private Unix-domain socket (`src/phai_eval/runners/uds_relay.py`, `src/phai_eval/runners/compose_network.py`) mounted read-only into `main` behind an in-container loopback bridge so zero TCP routes are opened.

### Custom Harbor Agent Packages

A custom Harbor agent package declares its entry point, locked `uv.lock` (`harbor==0.23.0`), and optional `[model]` protocol capabilities in `phai-harness.toml` (manifest and `parameters.toml` validations are cached by file signature in `src/phai_eval/contracts/base/file_signature.py` across concurrent runs):

```toml
schema_version = 1
agent = "my_agent:MyAgent"

[runtime]
kind = "uv"
lock = "uv.lock"

[model]
agent_protocol = "openai-responses"
capabilities = "codex"
protocols = ["openai-chat", "openai-responses"]
connection = "openai"
```

When a Harbor package declares `model.agent_protocol` and integer `context_window` / `max_output_tokens` entries in `parameters.toml` without an explicit `model.capabilities`, `phai_eval` automatically assigns the `token-limits` capability so `[model]` token limits propagate without warnings. Packages that stage pinned binaries or offline tarballs into containers can reuse `phai_eval.sdk.harness_runtime` (shared across all nine bundled CLI harnesses) for locked host caching, world-readable archive permissions, automatic `/tmp` fallback on read-only root filesystems, and version-verified installation.

Implement Harbor's `BaseAgent`, read `base_url` and `api_key` from `self.model_connection`, and set `trust_env=False` on HTTP clients so host proxy variables do not divert local relay requests.

## 3. Pre-Release Task Checklist and Self-Check

Run `phai self-check <file.phai>` before evaluating models on a new or modified task:

1. **Self-contained definition**: `instruction.md` states every checked output path, field, unit, and tolerance without external placeholders.
2. **Aligned budgets**: `cpus`, `memory_mb`, `[agent] timeout_sec`, `[verifier] timeout_sec`, and `build_timeout_sec` in `task.toml` cover the workload requested in `instruction.md` (GPU tasks with `gpus > 0` are checked against the host NVIDIA container runtime during preflight).
3. **Reference isolation**: Withheld grading scripts, reference answers, and floor measurements live under `tests/` and run in a separate verifier container enabled via `[verifier] environment_mode = "separate"` or `[verifier.environment]` in `task.toml`.
4. **Zero-agent boundary verification**: `phai self-check` verifies that `reference` (`oracle`) passes the benchmark's `success` predicate (or achieves primary score `1.0` when no `success` predicate is declared) and `empty` (`nop`) fails/scores `0.0`. Tasks without a `solution/` directory declare `no_reference` or run `--mode empty`; benchmarks declaring a `judge` role still require `[models.judge]` credentials during `self-check` so the verifier's judge can score the reference and empty submissions.
