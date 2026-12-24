"""Recursive configuration merge shared by client and execution."""

import copy


def merge(base, override):
    """Deep-merge `override` onto a copy of `base`."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        result[key] = (
            merge(result[key], value)
            if isinstance(value, dict) and isinstance(result.get(key), dict)
            else copy.deepcopy(value)
        )
    return result
