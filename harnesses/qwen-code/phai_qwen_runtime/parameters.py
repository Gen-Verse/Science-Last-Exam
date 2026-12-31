"""Validate Qwen Code parameters against parameters.toml."""

import math
import tomllib
from importlib.resources import files
from pathlib import Path


def parameter_definitions():
    resource = files("phai_qwen_runtime").joinpath("parameters.toml")
    text = (
        resource.read_text()
        if resource.is_file()
        else (Path(__file__).resolve().parent.parent / "parameters.toml").read_text()
    )
    return tomllib.loads(text)["parameters"]


def consume_parameters(kwargs):
    values = {}
    for name, spec in parameter_definitions().items():
        if name in kwargs:
            value = kwargs.pop(name)
        elif "default" in spec:
            value = spec["default"]
        else:
            continue
        if value is None:
            if not spec.get("nullable", False):
                raise ValueError(f"{name} cannot be null")
        elif spec["type"] == "number":
            if (
                not isinstance(value, (int, float))
                or type(value) is bool
                or not math.isfinite(value)
            ):
                raise ValueError(f"{name} must be a finite number")
            if "minimum" in spec and value < spec["minimum"]:
                raise ValueError(f"{name} must be >= {spec['minimum']}")
            if "maximum" in spec and value > spec["maximum"]:
                raise ValueError(f"{name} must be <= {spec['maximum']}")
        else:
            expected = {"integer": int, "string": str, "boolean": bool}[spec["type"]]
            if type(value) is not expected:
                raise ValueError(f"{name} must be {spec['type']}")
            if "enum" in spec and value not in spec["enum"]:
                raise ValueError(f"Unsupported {name}: {value}")
            if "minimum" in spec and value < spec["minimum"]:
                raise ValueError(f"{name} must be >= {spec['minimum']}")
            if "maximum" in spec and value > spec["maximum"]:
                raise ValueError(f"{name} must be <= {spec['maximum']}")
        values[name] = value
    return values
