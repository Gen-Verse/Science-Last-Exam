"""Dependency-light native package declarations shared by config and inspection."""

from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Literal

from pydantic import Field, field_validator, model_serializer, model_validator

from phai_eval.contracts.base.layout import MODEL_ROLE
from phai_eval.contracts.base.strict import Strict


class Upstream(Strict):
    repo: str
    revision: str


class Replay(Strict):
    """A fresh Harbor agent receives the platform-frozen artifact directory."""

    agent: str = Field(min_length=1)
    artifact: str
    kwargs: dict[str, Any] = Field(default_factory=dict)

    @field_validator("artifact")
    @classmethod
    def relative_artifact(cls, value):
        if (
            "\\" in value
            or "\x00" in value
            or PurePosixPath(value).is_absolute()
            or PureWindowsPath(value).drive
            or any(part in {"", ".", ".."} for part in value.split("/"))
        ):
            raise ValueError("replay artifact must be a safe relative file path")
        return value

    @field_validator("kwargs")
    @classmethod
    def reserved_source(cls, value):
        if "source_artifact" in value:
            raise ValueError("replay kwargs.source_artifact is reserved for the platform")
        return value


class Roles(Strict):
    required: list[str] = Field(default_factory=lambda: ["agent"])
    tool_calling: list[str] = Field(default_factory=list)

    @field_validator("required")
    @classmethod
    def names(cls, values):
        if not values or len(values) != len(set(values)) or "agent" not in values:
            raise ValueError("required roles must be unique and include agent")
        if any(not MODEL_ROLE.fullmatch(value) for value in values):
            raise ValueError("required model role must be a safe name")
        return values

    @model_validator(mode="after")
    def tool_roles(self):
        if len(self.tool_calling) != len(set(self.tool_calling)) or not set(
            self.tool_calling
        ) <= set(self.required):
            raise ValueError("tool_calling roles must be a unique subset of required")
        return self

    @model_serializer(mode="wrap")
    def public(self, handler):
        """Keep historical declarations/source identities unchanged when tools are unset."""
        value = handler(self)
        if not self.tool_calling and "tool_calling" not in self.model_fields_set:
            value.pop("tool_calling", None)
        return value


class Entry(Strict):
    command: list[str] = Field(min_length=1)

    @field_validator("command")
    @classmethod
    def arguments(cls, values):
        if any(not value or "\x00" in value for value in values):
            raise ValueError("entry command arguments must be nonempty without NUL")
        return values


class Capabilities(Strict):
    resume: Literal["none", "per_task"] = "none"


class Evaluation(Strict):
    container: str
