from pydantic import BaseModel, ConfigDict


class Strict(BaseModel):
    """Base model rejecting unknown fields."""

    model_config = ConfigDict(extra="forbid")
