"""Build isolated Qwen Code settings.json, environment, and argv."""

from phai_qwen_runtime.archive import native_installation


def resolve_model_name(model_name):
    """Strip Harbor's LiteLLM openai/ prefix so Qwen Code sends the bare model ID."""
    bare = (model_name or "").removeprefix("openai/").strip()
    if not bare:
        raise ValueError("Qwen Code requires a model_name")
    return bare


def settings_payload(base_url, model_name, parameters):
    """Build ~/.qwen/settings.json referencing OPENAI_API_KEY via envKey (no secret on disk)."""
    bare = resolve_model_name(model_name)
    generation = {}
    if parameters.get("context_window") is not None:
        generation["contextWindowSize"] = parameters["context_window"]

    extra_body = {}
    effort = parameters.get("reasoning_effort")
    if effort == "none":
        extra_body["enable_thinking"] = False
    elif effort is not None:
        extra_body["enable_thinking"] = True
        extra_body["reasoning_effort"] = effort
    if parameters.get("max_output_tokens") is not None:
        extra_body["max_completion_tokens"] = parameters["max_output_tokens"]
    if extra_body:
        generation["extra_body"] = extra_body

    sampling = {}
    if parameters.get("max_output_tokens") is not None:
        sampling["max_tokens"] = parameters["max_output_tokens"]
    if parameters.get("temperature") is not None:
        sampling["temperature"] = parameters["temperature"]
    if parameters.get("top_p") is not None:
        sampling["top_p"] = parameters["top_p"]
    if sampling:
        generation["samplingParams"] = sampling

    provider_entry = {
        "id": bare,
        "envKey": "OPENAI_API_KEY",
        "baseUrl": base_url.rstrip("/"),
    }
    if generation:
        provider_entry["generationConfig"] = generation

    return {
        "security": {"auth": {"selectedType": "openai"}},
        "model": {"name": bare},
        "modelProviders": {"openai": [provider_entry]},
        "telemetry": {"enabled": False},
    }


def launch(
    token,
    base_url,
    model_name,
    remote_logs_dir,
    parameters,
    *,
    node_bin=None,
    entry=None,
):
    """Return (argv, env) for running pinned Qwen Code in headless stream-json mode."""
    if node_bin is None or entry is None:
        _, default_node, default_entry = native_installation(parameters["version"])
        node_bin = node_bin or default_node
        entry = entry or default_entry
    bare = resolve_model_name(model_name)
    argv = [node_bin, entry]
    if parameters.get("safe_mode", True):
        argv.append("--safe-mode")
    argv.extend(
        [
            "--approval-mode",
            parameters["approval_mode"],
            "--output-format",
            "stream-json",
            "--model",
            bare,
        ]
    )
    env = {
        "HOME": f"{remote_logs_dir}/home",
        "XDG_CONFIG_HOME": f"{remote_logs_dir}/home/.config",
        "XDG_CACHE_HOME": f"{remote_logs_dir}/home/.cache",
        "OPENAI_API_KEY": token,
        "OPENAI_BASE_URL": base_url.rstrip("/"),
        "QWEN_CODE_SUPPRESS_YOLO_WARNING": "1",
        "NO_COLOR": "1",
    }
    return argv, env
