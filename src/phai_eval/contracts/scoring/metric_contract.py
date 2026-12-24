"""Version-one declarative metric semantics and display-independent identity."""

import hashlib
import json
import math
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from phai_eval.contracts.base.strict import Strict
from phai_eval.sdk.constants import EXECUTION_OUTCOMES

Key = Annotated[str, Field(strict=True, min_length=1)]
PositiveInt = Annotated[int, Field(strict=True, gt=0)]


class GraderError(Strict):
    """Exact verifier key/value pair identifying a failed grader."""

    key: str = Field(min_length=1)
    value: str | int | float | bool

    @field_validator("value")
    @classmethod
    def finite(cls, value):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("grader_error value must be finite")
        return value


class Comparison(Strict):
    metric: Key
    op: Literal["==", ">=", ">", "<=", "<"]
    threshold: float = Field(strict=True, allow_inf_nan=False)


class Conjunction(Strict):
    all_of: list[Comparison] = Field(min_length=1)


class FixedSampling(Strict):
    fixed: PositiveInt


class BoundSampling(Strict):
    source: Literal["harness.kwargs", "benchmark.overrides", "execution"]
    key: Key


class TaskMean(Strict):
    name: Key
    display_name: Key | None = None
    kind: Literal["task_mean"]
    value: Literal["score", "success"]


class GroupMean(Strict):
    name: Key
    display_name: Key | None = None
    kind: Literal["group_mean"]
    value: Literal["score", "success"]
    group_by: Key


class PooledRatio(Strict):
    name: Key
    display_name: Key | None = None
    kind: Literal["pooled_ratio"]
    numerator: Key
    denominator: Key
    denominator_task_field: Key | None = None

    @model_validator(mode="after")
    def distinct_keys(self):
        if self.numerator == self.denominator:
            raise ValueError("pooled numerator and denominator must differ")
        return self


class MetricScope(Strict):
    subset: Key | None = None
    primary: Key
    score_type: Literal["binary", "continuous"]
    denominator: Literal["scored_only", "all_tasks"]
    zero_on: list[Key] = Field(default_factory=list)
    report: list[Key] | None = None
    success: Comparison | Conjunction | None = None
    headline: list[Annotated[TaskMean | PooledRatio | GroupMean, Field(discriminator="kind")]] = (
        Field(min_length=1)
    )

    @model_validator(mode="after")
    def consistent(self):
        if len(set(self.zero_on)) != len(self.zero_on) or set(self.zero_on) - EXECUTION_OUTCOMES:
            raise ValueError("zero_on requires unique normalized terminal outcomes")
        if self.report is None:
            self.report = [self.primary]
        if self.primary not in self.report or len(set(self.report)) != len(self.report):
            raise ValueError("report must include primary and contain unique keys")
        if self.success is None and self.score_type == "binary":
            self.success = Comparison(metric=self.primary, op="==", threshold=1.0)
        if (
            any(getattr(head, "value", None) == "success" for head in self.headline)
            and self.success is None
        ):
            raise ValueError("success headline requires a success rule")
        names = [head.name for head in self.headline]
        if len(set(names)) != len(names):
            raise ValueError("headline names must be unique within scope")
        for head in self.headline:
            if (
                head.kind == "pooled_ratio"
                and self.denominator == "all_tasks"
                and head.denominator_task_field is None
            ):
                raise ValueError("all_tasks pooled ratio requires denominator_task_field")
        return self


class MetricContract(Strict):
    schema_version: Literal[1]
    sampling: FixedSampling | BoundSampling
    ks: list[PositiveInt] = Field(default_factory=lambda: [1])
    scopes: list[MetricScope] = Field(min_length=1)
    grader_error: GraderError | None = None

    @field_validator("schema_version", mode="before")
    @classmethod
    def strict_version(cls, value):
        if type(value) is not int:
            raise ValueError("schema_version must be integer 1")
        return value

    @model_validator(mode="after")
    def unique_scopes(self):
        subsets = [scope.subset for scope in self.scopes]
        if len(set(subsets)) != len(subsets):
            raise ValueError("duplicate metric scope")
        if not self.ks or self.ks != sorted(set(self.ks)):
            raise ValueError("ks must be positive, unique and ascending")
        return self


def validate_contract(value):
    return MetricContract.model_validate(value).model_dump(exclude_none=True)


def metric_hash(value):
    declaration = validate_contract(value)
    for scope in declaration["scopes"]:
        for head in scope["headline"]:
            head.pop("display_name", None)
    payload = {"contract": declaration, "sample_schema": 2, "context_schema": 1}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def is_v1(value):
    return isinstance(value, dict) and value.get("schema_version") == 1


def captured_contract(effective):
    entry = (effective or {}).get("resolved", {}).get("metrics", {}).get("contract")
    if entry is None:
        return None
    value = validate_contract(entry["value"])
    if entry.get("hash") != metric_hash(value):
        raise ValueError("captured metric hash differs from contract")
    return value


def metric_scope(contract, subset):
    scopes = {scope.get("subset"): scope for scope in contract["scopes"]}
    return scopes.get(subset) or scopes.get(None)
