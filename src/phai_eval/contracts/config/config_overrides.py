"""Local dotted-path overrides, parsed before defaults or schema validation."""

import copy
import json
import sys

from phai_eval.contracts.config.config_redaction import sanitize_request
from phai_eval.contracts.config.credentials import Credentials
from phai_eval.contracts.models.model_capabilities import capabilities_resolved, capability_warnings
from phai_eval.contracts.packages.evaluation_parameters import (
    harness_package,
    model_limits_required,
    parameter_warnings,
)


def apply_sets(config, assignments=()):
    """Apply repeatable --set values without mutating the loaded document."""
    result = copy.deepcopy(config)
    for assignment in assignments or ():
        path, separator, raw = assignment.partition("=")
        parts = path.split(".")
        if not separator or any(not part for part in parts):
            raise ValueError("--set requires a nonempty dotted.path=value")
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            value = raw
        target = result
        for part in parts[:-1]:
            target = target.setdefault(part, {})
            if not isinstance(target, dict):
                raise ValueError(f"--set {path}: parent is not a table")
        target[parts[-1]] = value
    return result


def emit_parameter_warnings(config):
    """Print each advisory once per CLI validation/submission step."""
    harness = config.get("harness", {})
    captured = (config.get("metadata") or {}).get("effective_config") or {}
    warnings = dict.fromkeys(
        [
            *captured.get("warnings", []),
            *capability_warnings(config),
            *(
                parameter_warnings(
                    harness,
                    package=harness_package(harness),
                    require_model_limits=model_limits_required(config),
                )
                if capabilities_resolved(config)
                else []
            ),
        ]
    )
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return list(warnings)


def sanitize_config(config, *, credentials=None):
    """Keep ignored platform secret requests as keys without retaining their values."""
    if credentials is None:
        credentials = Credentials()  # Control-side callers only read the shell.
    return sanitize_request(config, secrets=credentials.for_config(config))
