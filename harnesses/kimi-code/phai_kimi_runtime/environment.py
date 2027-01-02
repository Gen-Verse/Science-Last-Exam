"""Build isolated Kimi Code runtime environment and argv."""

from phai_kimi_runtime.archive import native_installation

_KIMI_NATIVE_PREFIXES = ("k3", "k2", "kimi-")


def resolve_provider_type(model_name, configured):
    if configured != "auto":
        return configured
    bare = (model_name or "").rsplit("/", 1)[-1].lower()
    return "kimi" if bare.startswith(_KIMI_NATIVE_PREFIXES) else "anthropic"


def launch(token, base_url, model_name, remote_logs_dir, parameters, *, installation=None):
    """Return (argv, env) for running pinned Kimi Code in print/stream-json mode."""
    _, node_bin, entry = installation or native_installation(parameters["version"])
    provider_type = resolve_provider_type(model_name, parameters["provider_type"])
    env = {
        "HOME": f"{remote_logs_dir}/home",
        "KIMI_CODE_HOME": f"{remote_logs_dir}/kimi-home",
        "KIMI_MODEL_NAME": model_name,
        "KIMI_MODEL_BASE_URL": base_url.rstrip("/"),
        "KIMI_MODEL_API_KEY": token,
        "KIMI_MODEL_PROVIDER_TYPE": provider_type,
        "KIMI_MODEL_CAPABILITIES": "thinking,always_thinking,tool_use,image_in",
        "KIMI_CODE_WATCH": "0",
        "KIMI_DISABLE_TELEMETRY": "true",
        "KIMI_CODE_NO_AUTO_UPDATE": "true",
        "NO_COLOR": "true",
    }
    if parameters.get("reasoning_effort") is not None:
        env["KIMI_MODEL_THINKING_EFFORT"] = parameters["reasoning_effort"]
    if parameters.get("context_window") is not None:
        env["KIMI_MODEL_MAX_CONTEXT_SIZE"] = str(parameters["context_window"])
    if parameters.get("max_output_tokens") is not None:
        limit = str(parameters["max_output_tokens"])
        env["KIMI_MODEL_MAX_COMPLETION_TOKENS"] = limit
        env["KIMI_MODEL_MAX_OUTPUT_SIZE"] = limit
    if parameters.get("temperature") is not None:
        env["KIMI_MODEL_TEMPERATURE"] = str(parameters["temperature"])
    if parameters.get("top_p") is not None:
        env["KIMI_MODEL_TOP_P"] = str(parameters["top_p"])
    argv = [
        node_bin,
        entry,
        "--prompt",
        "--stdin",
        "--output-format",
        "stream-json",
    ]
    return argv, env
