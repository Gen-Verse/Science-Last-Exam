"""Codex-specific GUI parameter validation."""


def validate_reasoning_effort(value):
    if value is not None and (
        not isinstance(value, str)
        or value not in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
    ):
        raise ValueError(
            "reasoning_effort must be none, minimal, low, medium, high, xhigh, max or ultra"
        )
