"""Define and validate the .phai configuration schema."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError, field_validator, model_serializer, model_validator

from phai_eval.contracts.base.benchmark_types import MATH_MIGRATION_ERROR as MATH_MIGRATION_ERROR
from phai_eval.contracts.base.benchmark_types import benchmark_type, reject_removed_kind
from phai_eval.contracts.base.strict import Strict
from phai_eval.contracts.config.notify import Notify
from phai_eval.contracts.config.run_modes import is_build_only, is_rollout
from phai_eval.contracts.images.image_lock import validate_lock
from phai_eval.contracts.images.image_requirements import validate as validate_requirements
from phai_eval.contracts.models.model_capabilities import (
    capabilities_resolved,
    resolve_codex_protocol,
    runtime_family,
)
from phai_eval.contracts.models.model_configs import Model, deferred_extra_body_check, models_from
from phai_eval.contracts.models.model_protocols import get_agent_protocol
from phai_eval.contracts.packages.evaluation_parameters import (
    harness_package,
    resolve_harness_parameters,
)
from phai_eval.contracts.packages.harness_manifest import (
    HarnessModel,
    HarnessSelfCheck,
    ReasoningEvidence,
    harness_model_binding,
)
from phai_eval.contracts.packages.native_configs import (
    Capabilities,
    Entry,
    Evaluation,
    Replay,
    Roles,
    Upstream,
)
from phai_eval.contracts.scoring.benchmark_metrics import BenchmarkMetrics
from phai_eval.contracts.scoring.headline import validate_headline
from phai_eval.contracts.scoring.metric_contract import MetricContract
from phai_eval.sdk.constants import (
    DEFAULT_CPU_CORES,
    DEFAULT_MEMORY_MB,
    HARBOR_VERSION,
    PARALLEL_BUILDS,
)


class Identity(Strict):
    """Submitting org and member; both are safe path slugs."""

    org: str
    member: str

    @field_validator("org", "member")
    @classmethod
    def slug(cls, value):
        """Org/member are path components: letters, digits, `_.-`, no dot names."""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", value) or value in {
            ".",
            "..",
        }:
            raise ValueError("identity must be a safe slug")
        return value


class Experiment(Strict):
    """Free-form project/name labels for a Run."""

    project: str = "default"
    name: str = "evaluation"


class Input(Strict):
    """An input given by exactly one of local path, release address or digest."""

    path: str | None = None
    address: str | None = None
    digest: str | None = None

    @model_validator(mode="after")
    def source(self):
        """At most one source; addresses must be phai://; digests are SHA-256 hex."""
        if sum(v is not None for v in (self.path, self.address, self.digest)) > 1:
            raise ValueError("path, address and digest are mutually exclusive")
        if self.address and not self.address.startswith("phai://"):
            raise ValueError(
                "only known phai:// release addresses are supported; "
                "download public sources locally first"
            )
        if self.digest and not re.fullmatch("[0-9a-f]{64}", self.digest):
            raise ValueError("invalid content digest")
        return self


class Benchmark(Input):
    """Benchmark input plus optional task selection and manifest."""

    tasks: list[str] = Field(default_factory=list)
    manifest: str | None = None
    roles: Roles | None = None
    metrics: MetricContract | BenchmarkMetrics | None = None
    overrides: dict[str, Any] = Field(default_factory=dict)

    @field_validator("metrics", mode="before")
    @classmethod
    def metric_version(cls, value):
        if isinstance(value, dict):
            model = MetricContract if "schema_version" in value else BenchmarkMetrics
            return model.model_validate(value)
        return value

    @model_serializer(mode="wrap")
    def public(self, handler):
        value = handler(self)
        if self.metrics is None:
            value.pop("metrics", None)
        if self.roles is None:
            value.pop("roles", None)
        if not self.overrides:
            value.pop("overrides", None)
        return value


class Runtime(Strict):
    """Python environment a Harness runs in (platform worker or uv lock)."""

    kind: Literal["worker", "uv"] = "worker"
    python: str | None = None
    lock: str | None = None

    @field_validator("lock")
    @classmethod
    def relative_lock(cls, value):
        """The uv lock path must stay inside the Harness package."""
        if value and (Path(value).is_absolute() or ".." in Path(value).parts):
            raise ValueError("runtime lock must stay inside the harness input")
        return value


class Harness(Input):
    """Harbor agent or native package selection and parameters."""

    kind: Literal["harbor", "native"] = "harbor"
    version: str = "1"
    harbor_version: Literal[HARBOR_VERSION] = HARBOR_VERSION
    agent: str = "terminus-2"
    kwargs: dict[str, Any] = Field(default_factory=dict)
    harbor: dict[Literal["agent", "verifier", "trial", "environment"], dict[str, Any]] = Field(
        default_factory=dict
    )
    runtime: Runtime = Field(default_factory=Runtime)
    model: HarnessModel | None = None
    self_check: HarnessSelfCheck | None = None
    reasoning_evidence: ReasoningEvidence | None = None
    headline: list[dict[str, Any]] | None = None

    upstream: Upstream | None = None
    roles: Roles | None = None
    entry: Entry | None = None
    capabilities: Capabilities | None = None
    evaluation: Evaluation | None = None
    replay: Replay | None = None

    @model_serializer(mode="wrap")
    def public(self, handler):
        value = handler(self)
        if self.headline is None:
            value.pop("headline", None)
        if self.reasoning_evidence is None:
            value.pop("reasoning_evidence", None)
        if self.model is None:
            value.pop("model", None)
        if self.self_check is None:
            value.pop("self_check", None)
        if self.replay is None:
            value.pop("replay", None)
        if not self.harbor:
            value.pop("harbor", None)
        return value

    @field_validator("kind", mode="before")
    @classmethod
    def supported_kind(cls, value):
        reject_removed_kind(value)
        return value

    @field_validator("headline", mode="before")
    @classmethod
    def headline_contract(cls, value):
        return validate_headline(value)

    @model_validator(mode="after")
    def kind_contract(self):
        """Reject fields the selected execution contract cannot honor."""
        operation = benchmark_type(self.kind)
        if self.headline is not None and not operation.package:
            raise ValueError("harness.headline requires native kind")
        if self.replay is not None and operation.package:
            raise ValueError("artifact replay is unsupported by this Harness type")
        if operation.package:
            if self.model is not None and self.model.agent_protocol is not None:
                raise ValueError("model.agent_protocol requires Harbor kind")
            if self.harbor:
                raise ValueError("harness.harbor component tables require Harbor kind")
            if not any((self.path, self.digest, self.address)):
                raise ValueError("native Harness requires an input package")
        else:
            extensions = (self.roles, self.entry, self.capabilities, self.evaluation)
            if any(value is not None for value in extensions):
                raise ValueError("roles/entry/capabilities/evaluation require native kind")
            return self
        if self.runtime.kind == "worker" and (self.runtime.python or self.runtime.lock):
            raise ValueError("worker runtime uses platform dependencies; python/lock require uv")
        return self


class Resources(Strict):
    cpu_cores: int = Field(default=DEFAULT_CPU_CORES, gt=0)
    memory_mb: int = Field(default=DEFAULT_MEMORY_MB, gt=0)

    @model_validator(mode="before")
    @classmethod
    def memory_units(cls, values):
        values = dict(values)
        if "memory" in values:
            if "memory_mb" in values:
                raise ValueError("use memory or memory_mb, not both")
            raw = values.pop("memory")
            match = re.fullmatch(r"([1-9][0-9]*)(MiB|GiB)", str(raw))
            if not match:
                raise ValueError("memory must be a positive integer MiB or GiB")
            values["memory_mb"] = int(match[1]) * (1024 if match[2] == "GiB" else 1)
        return values


class BuildOverride(Strict):
    """Per-task build resource override."""

    task: str
    cpu_cores: int | None = Field(default=None, gt=0)
    memory_mb: int | None = Field(default=None, gt=0)
    _units = model_validator(mode="before")(classmethod(Resources.memory_units.__func__))


class Build(Resources):
    max_attempts: int | None = Field(default=None, gt=0, strict=True)
    rebuild: bool = False
    pin_base_images: bool = Field(default=True, strict=True)
    parallel_builds: int = Field(default=PARALLEL_BUILDS, gt=0)
    overrides: list[BuildOverride] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def public(self, handler, info):
        """Keep recipe bytes stable and preserve explicit values for recipe overlays."""
        value = handler(self)
        if self.pin_base_images and not info.exclude_unset:
            value.pop("pin_base_images", None)
        return value


class Execution(Resources):
    cpu_cores: int = Field(default=16, gt=0)
    memory_mb: int = Field(default=40960, gt=0)
    parallel_trials: int = Field(default=1, gt=0)
    samples_per_task: int = Field(default=1, ge=1, le=1024, strict=True)
    # "skip" admits the Run without the text/tool probe, for providers that reject
    # every client except the Harness itself.
    model_readiness: Literal["check", "skip"] = "check"
    # "off" forwards model calls without recording their wire JSON (ADR 0059).
    capture: Literal["on", "off"] = "on"

    @model_serializer(mode="wrap")
    def public(self, handler, info):
        """Keep old release bytes and retain explicit defaults for recipe overlays."""
        value = handler(self)
        if not info.exclude_unset:
            if self.samples_per_task == 1:
                value.pop("samples_per_task", None)
            if self.model_readiness == "check":
                value.pop("model_readiness", None)
            if self.capture == "on":
                value.pop("capture", None)
        return value


class Recipe(Strict):
    """A released recipe this .phai extends."""

    address: str

    @field_validator("address")
    @classmethod
    def known_address(cls, value):
        """Only phai:// release addresses are accepted."""
        if not value.startswith("phai://"):
            raise ValueError("recipe requires a known phai:// release address")
        return value


class SourceAddresses(Strict):
    """Release provenance recorded for each resolved input."""

    recipe: str | None = None
    benchmark: str | None = None
    harness: str | None = None

    @field_validator("recipe", "benchmark", "harness")
    @classmethod
    def known_address(cls, value):
        """Provenance entries must be phai:// release addresses."""
        if value is not None and not value.startswith("phai://"):
            raise ValueError("source address must be a phai:// release address")
        return value


class Placement(Strict):
    """CPU node selection, pool admission priority and the serve job a Run is bound to."""

    node: str | None = None
    priority: Literal["normal", "high"] = "normal"
    cluster_priority: int | None = Field(default=None, ge=1, le=9, strict=True)
    # The one ``serve`` platform job this Run's model must come from
    # (``control/serve_jobs.py``). On a worker pool it pins the Run to that member; on any
    # other target the Run waits for that pod and dials it. Only emptiness is refused
    # here: whether a name belongs to a live serve job that serves a model this Run
    # declares is the controller's answer, not a shape this schema could guess
    # (``control/api/run_routing.serve_job``, ``serve_job_roles``).
    serve_job: str | None = Field(default=None, min_length=1)

    @field_validator("node")
    @classmethod
    def node_name(cls, value):
        """Node names are safe identifiers."""
        if value is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", value):
            raise ValueError("node must be a valid platform node name")
        return value


class ParentRun(Strict):
    """A retry's immediate parent and exact replacement scope."""

    run_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    tasks: list[str] = Field(min_length=1)

    @field_validator("tasks")
    @classmethod
    def unique_tasks(cls, value):
        if any(not task for task in value) or len(value) != len(set(value)):
            raise ValueError("parent_run.tasks must be nonempty unique task IDs")
        return value


class Config(Strict):
    """The complete .phai schema."""

    schema_version: Literal[1] = 1
    mode: Literal["build_only", "rollout"] | None = None
    identity: Identity
    experiment: Experiment = Field(default_factory=Experiment)
    benchmark: Benchmark = Field(default_factory=Benchmark)
    harness: Harness = Field(default_factory=Harness)
    build: Build = Field(default_factory=Build)
    execution: Execution = Field(default_factory=Execution)
    model: Model | None = None
    models: dict[str, Model] | None = None
    image_lock: dict[str, Any] | None = None
    image_requirements: dict[str, Any] | None = None
    release_address: str | None = None
    recipe: Recipe | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    source_addresses: SourceAddresses = Field(default_factory=SourceAddresses)
    placement: Placement | None = None
    notify: Notify | None = None
    parent_run: ParentRun | None = None

    @model_validator(mode="wrap")
    @classmethod
    def effective_protocol_models(cls, data, handler):
        """Build Models without the declared-provider extra_body check.

        model_protocols checks it once, against the protocol the Harness resolves.
        """
        with deferred_extra_body_check():
            return handler(data)

    @model_validator(mode="after")
    def model_protocols(self):
        models = self.models if self.models is not None else {"agent": self.model}
        self._resolve_model_providers(models)
        for model in models.values():
            if model is not None:
                model.protocol_fields()
                model.check_extra_body()
        return self

    def _resolve_model_providers(self, models):
        harness = self.harness.model_dump(exclude_unset=True, exclude_none=True)
        if not capabilities_resolved({"harness": harness, "recipe": self.recipe}):
            return
        binding = harness_model_binding(harness)
        if binding.agent_protocol is not None and benchmark_type(harness).package:
            raise ValueError("model.agent_protocol requires Harbor kind")
        family = runtime_family(harness)
        if family != "codex" and binding.agent_protocol is None:
            return
        model = models.get("agent")
        if model is None:
            return
        provider = model.provider if "provider" in model.model_fields_set else None
        if family == "codex":
            model.provider, _ = resolve_codex_protocol(
                provider, self.harness.kwargs.get("upstream_api")
            )
        elif binding.capabilities == "claude" and provider is None:
            model.provider = "anthropic-messages"
        get_agent_protocol(model.provider, binding.agent_protocol)

    @field_validator("image_requirements")
    @classmethod
    def recorded_images(cls, value):
        return validate_requirements(value) if value is not None else None

    @field_validator("image_lock")
    @classmethod
    def locked_images(cls, value):
        if value is None:
            return value
        try:
            return validate_lock(value)
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise ValueError("invalid image lock: " + str(exc)) from exc

    @model_validator(mode="after")
    def model_roles(self):
        """Named roles and the old singular model are mutually exclusive."""
        models_from(self.model_dump(include={"model", "models", "harness"}, exclude_none=True))
        harness = self.harness
        if self.parent_run is not None:
            if self.benchmark.tasks != self.parent_run.tasks:
                raise ValueError("parent_run.tasks must equal benchmark.tasks")
            if is_build_only({"mode": self.mode}):
                raise ValueError("build_only cannot retry evaluation tasks")
        if is_build_only({"mode": self.mode}):
            if benchmark_type(harness.kind).package:
                raise ValueError("build_only requires a Harbor benchmark")
            if self.model is not None or self.models is not None:
                raise ValueError("build_only does not accept models")
            if self.execution.samples_per_task != 1:
                raise ValueError("build_only does not run samples")
            if self.placement is not None and self.placement.priority != "normal":
                raise ValueError("build_only requires normal admission priority")
        if is_rollout({"mode": self.mode}) and benchmark_type(harness.kind).package:
            # Only Harbor's trial config carries the declarative verifier switch;
            # a native package would keep scoring and contradict the declaration.
            raise ValueError("rollout requires a Harbor benchmark")
        if (
            benchmark_type(harness.kind).package
            and "samples_per_task" in self.execution.model_fields_set
        ):
            raise ValueError(
                "execution.samples_per_task requires Harbor; native packages own sampling: "
                "tau2 uses benchmark.overrides.num_trials, LiveCodeBench uses "
                "harness.kwargs.n_samples; other packages use their declared parameters"
            )
        if (
            self.benchmark.metrics is not None
            and not isinstance(self.benchmark.metrics, MetricContract)
            and benchmark_type(harness.kind).package
            and (
                self.benchmark.metrics.primary != "reward"
                or self.benchmark.metrics.report != ["reward"]
                or self.benchmark.metrics.grader_error is not None
            )
        ):
            raise ValueError("benchmark.metrics requires Harbor verifier rewards")
        selected = any((harness.path, harness.address, harness.digest))
        if self.recipe is None or selected or "agent" in harness.model_fields_set:
            resolve_harness_parameters(
                harness.model_dump(exclude_none=True),
                package=harness_package(harness.model_dump(exclude_none=True)),
            )
        return self


def notify_test_config(config: dict, *, identity=None) -> dict:
    """Validate only the notification dry-run input, independently of Run inputs.

    Callers may supply their declared member; API and standalone clients default
    to default/default. These labels provide abuse protection, not authentication.
    """
    if not isinstance(config, dict):
        raise ValueError("notify-test config must be an object")
    if config.get("notify") is None:
        raise ValueError("no notify channel configured")
    declared = config.get("identity", identity or {"org": "default", "member": "default"})
    return {
        "identity": Identity.model_validate(declared).model_dump(),
        "notify": Notify.model_validate(config["notify"]).model_dump(exclude_none=True),
    }


def summarize_validation_error(error: ValidationError) -> str:
    """One `field: message` line per pydantic error, without documentation URLs."""
    lines = []
    for item in error.errors(include_url=False):
        field = ".".join(str(part) for part in item["loc"]) or "<root>"
        lines.append(f"{field}: {item['msg'].removeprefix('Value error, ')}")
    return "; ".join(lines)


class LocalConfig(Config):
    identity: Identity | None = None
