"""Build isolated Antigravity CLI native Gemini runtime environment and argv."""

import json

from phai_antigravity_runtime.archive import native_installation


def resolve_model_arg(model_name):
    """Route all model IDs via gemini-api://models/<id> unless already prefixed."""
    if not model_name:
        raise ValueError("Antigravity CLI requires a model_name")
    if model_name.startswith("gemini-api://"):
        return model_name
    return f"gemini-api://models/{model_name}"


def launch(token, base_url, model_name, remote_logs_dir, parameters, *, executable=None):
    """Return (argv, env) for running pinned agy in non-interactive stream-json mode."""
    if executable is None:
        _, executable, _ = native_installation(parameters["version"])
    model_arg = resolve_model_arg(model_name)
    argv = [
        executable,
        "--no-server",
        "--disable-slash-commands",
        "--dangerously-skip-permissions",
        "--settings",
        json.dumps({"modelProvider": "gemini"}, separators=(",", ":")),
        "--model",
        model_arg,
        "--output-format",
        "stream-json",
    ]
    if parameters.get("reasoning_effort") is not None:
        argv.extend(["--effort", parameters["reasoning_effort"]])
    env = {
        "HOME": f"{remote_logs_dir}/home",
        "XDG_CONFIG_HOME": f"{remote_logs_dir}/home/.config",
        "XDG_CACHE_HOME": f"{remote_logs_dir}/home/.cache",
        "GOOGLE_GEMINI_BASE_URL": base_url.rstrip("/"),
        "GEMINI_API_KEY": token,
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        "NO_COLOR": "1",
    }
    return argv, env
