"""Validate Kimi Code parameters against parameters.toml."""

import tomllib
from importlib.resources import files
from pathlib import Path


def parameter_definitions():
    resource = files("phai_kimi_runtime").joinpath("parameters.toml")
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
        else:
            kind = spec["type"]
            if kind == "number":
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"{name} must be number")
            else:
                expected = {"integer": int, "string": str, "boolean": bool}[kind]
                if type(value) is not expected:
                    raise ValueError(f"{name} must be {kind}")
            if "enum" in spec and value not in spec["enum"]:
                raise ValueError(f"Unsupported {name}: {value}")
            if "minimum" in spec and value < spec["minimum"]:
                raise ValueError(f"{name} must be >= {spec['minimum']}")
            if "maximum" in spec and value > spec["maximum"]:
                raise ValueError(f"{name} must be <= {spec['maximum']}")
        values[name] = value
    return values
