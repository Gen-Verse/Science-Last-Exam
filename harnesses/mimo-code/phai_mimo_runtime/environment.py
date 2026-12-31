"""Build isolated MiMo Code custom-provider config, environment, and argv."""

from phai_mimo_runtime.archive import native_installation


def resolve_model_name(model_name):
    """Strip Harbor's LiteLLM openai/ prefix so MiMo Code sends the bare model ID."""
    bare = (model_name or "").removeprefix("openai/").strip()
    if not bare:
        raise ValueError("MiMo Code requires a model_name")
    return bare


def provider_config(base_url, model_name, parameters):
    """Build mimocode.json referencing OPENAI_API_KEY via {env:...} (no secret on disk)."""
    bare = resolve_model_name(model_name)
    model_entry = {
        "name": bare,
        "reasoning": True,
        "tool_call": True,
        "limit": {
            "context": parameters["context_window"],
            "output": parameters["max_output_tokens"],
        },
    }
    effort = parameters.get("reasoning_effort")
    if effort is not None:
        model_entry["options"] = {"reasoningEffort": effort}
        model_entry["variants"] = {effort: {"reasoningEffort": effort}}
    return {
        "share": "disabled",
        "autoupdate": False,
        "model": f"phai/{bare}",
        "provider": {
            "phai": {
                "name": "PHAI model relay",
                "npm": "@ai-sdk/openai-compatible",
                "options": {
                    "baseURL": base_url.rstrip("/"),
                    "apiKey": "{env:OPENAI_API_KEY}",
                },
                "models": {bare: model_entry},
            }
        },
    }


def launch(token, model_name, remote_logs_dir, parameters, *, executable=None):
    """Return (argv, env) for running pinned MiMo Code in non-interactive JSON mode."""
    if executable is None:
        _, executable, _ = native_installation(parameters["version"])
    bare = resolve_model_name(model_name)
    argv = [
        executable,
        "run",
        "--title",
        "phai-trial",
        "--model",
        f"phai/{bare}",
        "--format",
        "json",
        "--dangerously-skip-permissions",
    ]
    if parameters.get("reasoning_effort") is not None:
        argv.extend(["--variant", parameters["reasoning_effort"]])
    if parameters.get("thinking", True):
        argv.append("--thinking")
    env = {
        "HOME": f"{remote_logs_dir}/home",
        "XDG_CONFIG_HOME": f"{remote_logs_dir}/home/.config",
        "XDG_CACHE_HOME": f"{remote_logs_dir}/home/.cache",
        "XDG_DATA_HOME": f"{remote_logs_dir}/home/.local/share",
        "XDG_STATE_HOME": f"{remote_logs_dir}/home/.local/state",
        "MIMOCODE_HOME": f"{remote_logs_dir}/mimo-home",
        "MIMOCODE_CONFIG": f"{remote_logs_dir}/mimo-home/mimocode.json",
        "MIMOCODE_PURE": "true",
        "MIMOCODE_DISABLE_SHARE": "true",
        "MIMOCODE_ENABLE_ANALYSIS": "false",
        "MIMOCODE_MIMO_ONLY": "false",
        "MIMOCODE_DISABLE_CLAUDE_CODE_MCP": "true",
        "OPENAI_API_KEY": token,
        "NO_COLOR": "1",
    }
    return argv, env
