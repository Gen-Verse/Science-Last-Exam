"""Build isolated DSH headless provider patch, environment, and argv."""

from phai_dsh_runtime.archive import native_installation

_PROVIDER_ID = "phai-local"
_API_KEY_ENV = "DSH_RELAY_KEY"
_REASONING_EFFORTS = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "max",
}


def resolve_model_id(model_name):
    """Strip Harbor's openai/ prefix while keeping arbitrary target model IDs intact."""
    if not model_name:
        raise ValueError("DSH CLI requires a model_name")
    return model_name.removeprefix("openai/")


def policy_config(base_url, model_name, parameters):
    """Build the Cordis --patch payload pointing DSH at the trial ModelRelay.

    Never writes the relay API key to disk: DSH reads it from ``DSH_RELAY_KEY``.
    Never injects temperature, top_p, or seed overrides.
    """
    model_id = resolve_model_id(model_name)
    model_entry = {
        "id": model_id,
        "contextWindow": parameters["context_window"],
        "maxTokens": parameters["max_output_tokens"],
        "reasoningEfforts": dict(_REASONING_EFFORTS),
    }
    provider = {
        "provider": _PROVIDER_ID,
        "displayName": "PHAI",
        "apiKeyEnv": _API_KEY_ENV,
        "api": "openai-completions",
        "baseURL": base_url.rstrip("/"),
        "compat": {"thinkingFormat": "deepseek"},
        "models": [model_entry],
    }
    default_model = {
        "provider": _PROVIDER_ID,
        "model": model_id,
    }
    effort = parameters.get("reasoning_effort")
    if effort is not None:
        default_model["reasoningEffort"] = effort

    return [
        {"id": "session-title-llm", "disabled": True},
        {"id": "tool-web", "disabled": True},
        {"id": "agent-default-model", "config": default_model},
        {
            "insert": [
                {
                    "id": "llm-pi-ai-phai",
                    "name": "@deepseek-ai/dsh-llm-pi-ai/provider",
                    "config": provider,
                }
            ]
        },
    ]


def launch(token, remote_logs_dir, policy_path, parameters, *, installation=None):
    """Return (argv, env) for running pinned DSH in headless --json mode."""
    if installation is None:
        installation = native_installation(parameters["version"])
    root, node_bin, dsh_bin = installation
    argv = [
        node_bin,
        dsh_bin,
        "--profile",
        "headless",
        "--patch",
        policy_path,
        "--json",
        "--permission-mode",
        parameters["permission_mode"],
        "--approval-policy",
        "never",
        "-",
    ]
    env = {
        "HOME": f"{remote_logs_dir}/home",
        "DSH_HOME": f"{remote_logs_dir}/dsh-home",
        "XDG_CONFIG_HOME": f"{remote_logs_dir}/home/.config",
        "XDG_CACHE_HOME": f"{remote_logs_dir}/home/.cache",
        _API_KEY_ENV: token,
        # Keep native addons inside the verified bundle on noexec temp mounts.
        "NARB_DISABLE_NATIVE_CACHE": "1",
        "NO_COLOR": "1",
    }
    return root, argv, env
