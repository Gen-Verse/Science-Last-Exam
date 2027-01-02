"""Build isolated MiniMax Code custom-provider config, environment, and argv."""

from phai_minimax_runtime.archive import native_installation


def provider_config(base_url, token, model_name, parameters):
    """Build config.yaml payload using native Anthropic Messages protocol."""
    effort = parameters.get("reasoning_effort") or "max"
    selected = f"custom_provider:phai/{model_name}"
    return {
        "defaultModel": selected,
        "dataContribution": False,
        "custom_provider": {
            "phai": {
                "name": "phai",
                "kind": "custom",
                "enabled": True,
                "api": "anthropic-messages",
                "options": {
                    "baseURL": base_url.rstrip("/"),
                    "authMode": "api-key",
                    "apiKey": token,
                },
                "models": {
                    model_name: {
                        "limit": {
                            "context": parameters["context_window"],
                            "output": parameters["max_output_tokens"],
                        },
                        "reasoning": True,
                        "thinking_config": {"mode": "switchable", "default_value": "true"},
                        "thinking": {
                            "effortOptions": ["low", "medium", "high", "xhigh", "max"],
                            "defaultEffort": effort,
                        },
                    }
                },
            }
        },
    }


def launch(model_name, remote_logs_dir, parameters, *, installation=None):
    """Return (argv, env) for running pinned MiniMax Code in exec/stream-json mode."""
    _, node_bin, mcode_bin = installation or native_installation(parameters["version"])
    selected = f"custom_provider:phai/{model_name}"
    argv = [
        node_bin,
        mcode_bin,
        "exec",
        "--model",
        selected,
        "--prompt-mode",
        parameters["prompt_mode"],
        "--permission",
        parameters["permission"],
        "--advisor",
        parameters["advisor"],
        "--output-format",
        "stream-json",
    ]
    if parameters.get("reasoning_effort") is not None:
        argv.extend(["--effort", parameters["reasoning_effort"]])
    env = {
        "HOME": f"{remote_logs_dir}/home",
        "MINIMAX_DATA_DIR": f"{remote_logs_dir}/minimax-data",
        "XDG_CONFIG_HOME": f"{remote_logs_dir}/home/.config",
        "NO_COLOR": "1",
    }
    return argv, env
