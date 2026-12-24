from math import isfinite


def verifier_rewards(receipt):
    """Read the original Harbor verifier dictionary without modifying evidence."""
    return ((receipt.get("result") or {}).get("verifier_result") or {}).get("rewards") or {}


def scalar(value):
    if not isinstance(value, int | float):
        raise ValueError("metric requires a finite numeric scalar")
    try:
        if not isfinite(value):
            raise ValueError("metric requires a finite numeric scalar")
    except OverflowError as error:
        raise ValueError("metric scalar overflow") from error
    return int(value) if isinstance(value, bool) else value
