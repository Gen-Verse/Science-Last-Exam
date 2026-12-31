"""Validate the shared upstream transport selection."""

import json
import subprocess
import tempfile
from copy import deepcopy

from phai_codex_runtime.host_env import host_bootstrap_env


def bundled_model_catalog(
    binary, *, direct_tools, subagents, model_slug=None, model_context_window=None
):
    with tempfile.TemporaryDirectory() as home:
        result = subprocess.run(
            [str(binary), "debug", "models", "--bundled"],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
            env={**host_bootstrap_env(), "HOME": home, "CODEX_HOME": home},
        )
    catalog = json.loads(result.stdout)
    for model in catalog["models"]:
        if type(model_context_window) is int and model_slug and model.get("slug") == model_slug:
            maximum = model.get("max_context_window") or 0
            percent = model.get("effective_context_window_percent", 100)
            if model_context_window > min(maximum, maximum * percent // 100):
                model["max_context_window"] = max(maximum, model_context_window)
                model["effective_context_window_percent"] = 100
        # A model's v2 selection otherwise enables spawn_agent even with multi_agent off.
        if not subagents:
            model["multi_agent_version"] = None
        if direct_tools:
            model.update(
                tool_mode="direct",
                use_responses_lite=False,
                supports_search_tool=False,
                apply_patch_tool_type=None,
            )
    return catalog


def context_config(config):
    """The two context controls supported by the pinned Codex config schema."""
    if config is None:
        return {}
    if not isinstance(config, dict):
        raise ValueError("config must be a table")
    for key, value in config.items():
        if key not in {"model_context_window", "model_auto_compact_token_limit"}:
            raise ValueError(f"unsupported Codex GUI config key: {key}")
        if type(value) is not int or value <= 0:
            raise ValueError(f"{key} must be a positive integer")
    return deepcopy(config)


def validate_upstream_api(upstream_api, supports_system_message=True):
    if upstream_api not in ("chat", "responses"):
        raise ValueError("upstream_api must be chat or responses")
    if type(supports_system_message) is not bool:
        raise ValueError("supports_system_message must be a boolean")
    if upstream_api == "responses" and supports_system_message is False:
        raise ValueError("supports_system_message=false requires upstream_api=chat")
