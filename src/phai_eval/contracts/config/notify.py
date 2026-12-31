"""Strict notification settings and a single channel-resolution boundary."""

import copy
import re
from typing import Literal

from pydantic import Field, field_validator, model_validator

from phai_eval.contracts.base.strict import Strict

NotifyKind = Literal["start", "progress", "finish", "failure"]
NotifyField = Literal[
    "run_id",
    "state",
    "benchmark",
    "harness",
    "model",
    "elapsed_seconds",
    "progress",
    "reward",
    "metrics",
    "tokens",
    "errors",
    "elapsed",
]


class Lark(Strict):
    """A user-owned app sending as a bot, with a client-local secret reference."""

    app_id: str = Field(min_length=1)
    app_secret_env: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    user_id_type: Literal["open_id", "user_id", "union_id", "email", "chat_id"] = "open_id"
    brand: Literal["feishu", "lark"] = "feishu"

    @field_validator("app_secret_env")
    @classmethod
    def env_name(cls, value):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
            raise ValueError("app_secret_env must be an environment variable name")
        return value


class Notify(Strict):
    """Run-only message cadence and selected snapshot fields."""

    every: str = "30m"
    on: list[NotifyKind] = Field(default_factory=lambda: ["start", "progress", "finish", "failure"])
    fields: list[NotifyField] = Field(
        default_factory=lambda: ["progress", "reward", "metrics", "tokens", "errors", "elapsed"]
    )
    lark: Lark | None = None

    @field_validator("every")
    @classmethod
    def interval(cls, value):
        if not re.fullmatch(r"[1-9][0-9]*[mh]", value):
            raise ValueError("every must be a positive integer followed by m or h")
        if interval_seconds(value) < 300:
            raise ValueError("every must be at least 5m")
        return value

    @field_validator("on", "fields")
    @classmethod
    def unique_selections(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("duplicate selections are not allowed")
        return value

    @model_validator(mode="after")
    def channel(self):
        if self.on and self.lark is None:
            raise ValueError("no notify channel configured")
        return self


def interval_seconds(value: str) -> int:
    """Convert an already validated interval to seconds."""
    return int(value[:-1]) * (60 if value[-1] == "m" else 3600)


def resolve_lark(config: dict) -> dict | None:
    """Resolve the validated user app, or None when notifications are disabled."""
    raw = config.get("notify")
    if raw is None:
        return None
    notify = Notify.model_validate(raw)
    return notify.lark.model_dump() if notify.on else None


def apply_notify_default(config: dict, default: dict | None) -> dict:
    """Fill an absent Run notification block without merging channel fields."""
    result = copy.deepcopy(config)
    if result.get("notify") is None and default is not None:
        result["notify"] = copy.deepcopy(default)
    return result
