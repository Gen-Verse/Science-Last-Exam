"""Package-owned headline declarations, evidence validation and effective capture."""

from copy import deepcopy
from math import isfinite
from typing import Literal

from pydantic import ConfigDict, Field

from phai_eval.contracts.base.strict import Strict


class LegacyHeadlineRatio(Strict):
    model_config = ConfigDict(extra="forbid", title="PooledRatio")

    kind: Literal["pooled_ratio"]
    name: str = Field(strict=True, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    numerator: str = Field(strict=True, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    denominator: str = Field(strict=True, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    subset: str = Field(default=None, strict=True, min_length=1)


def validate_headline(value):
    """Validate the entire declaration, including mutually exclusive scopes."""
    if not isinstance(value, list) or not value:
        raise ValueError("headline must be a nonempty array")
    entries = [
        LegacyHeadlineRatio.model_validate(entry).model_dump(exclude_none=True) for entry in value
    ]
    subsets = [entry.get("subset") for entry in entries]
    if len(set(subsets)) != len(subsets) or (None in subsets and len(entries) != 1):
        raise ValueError("headline requires one global entry or unique subset scopes")
    if any(entry["numerator"] == entry["denominator"] for entry in entries):
        raise ValueError("headline numerator and denominator must differ")
    return entries


def finite_number(value):
    try:
        return isinstance(value, int | float) and not isinstance(value, bool) and isfinite(value)
    except OverflowError:
        return False


def validate_headline_evidence(metrics, headline, subset=None):
    """Return only the declared pair; callers determine scored eligibility."""
    definition = next(
        (entry for entry in headline if "subset" not in entry or entry["subset"] == subset), None
    )
    if definition is None:
        raise ValueError("headline scored row has no matching declared subset")
    metrics = metrics if isinstance(metrics, dict) else {}
    numerator = metrics.get(definition["numerator"])
    denominator = metrics.get(definition["denominator"])
    if not (finite_number(numerator) and finite_number(denominator)) or not (
        0 <= numerator <= denominator and denominator > 0
    ):
        raise ValueError(
            "headline requires finite numeric counts: 0 <= numerator <= denominator > 0"
        )
    return {definition["numerator"]: numerator, definition["denominator"]: denominator}


def captured_headline(effective):
    """Read only the frozen effective contract, especially for retry lineage."""
    resolved = effective.get("resolved") if isinstance(effective, dict) else None
    metrics = resolved.get("metrics") if isinstance(resolved, dict) else None
    if not isinstance(metrics, dict) or "headline" not in metrics:
        return None
    entry = metrics["headline"]
    if not isinstance(entry, dict) or entry.get("value") is None:
        raise ValueError("invalid captured headline contract")
    return entry["value"]


def check_headline(harness, declaration):
    """Reject explicit changes or removal without modifying either input."""
    value = declaration.get("headline")
    if "headline" in harness and harness["headline"] != value:
        raise ValueError("headline differs from immutable package declaration")


def bind_headline(harness, declaration):
    """Fill immutable metadata while rejecting explicit changes or removal."""
    check_headline(harness, declaration)
    value = declaration.get("headline")
    if value is not None:
        harness["headline"] = deepcopy(value)


def record_headline(record, headline):
    if headline is not None:
        record["resolved"].setdefault("metrics", {})["headline"] = {
            "value": deepcopy(validate_headline(headline)),
            "source": "package",
        }
