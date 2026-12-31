"""Build isolated ZCode custom-provider config, environment, and argv."""

from phai_zcode_runtime.archive import native_installation

_PROVIDER_ID = "phai-local"
_DISALLOWED_TOOLS = "AskUserQuestion EnterPlanMode ExitPlanMode WebSearch WebFetch"

# ZCode only accepts --prompt; populate process.argv from stdin after exec to avoid
# Linux MAX_ARG_STRLEN limits and keep task instructions out of /proc/<pid>/cmdline.
PROMPT_BOOTSTRAP_JS = "process.argv.push('--prompt',require('fs').readFileSync(0,'utf8'));"


def resolve_model_id(model_name):
    """Strip Harbor's openai/ prefix while keeping arbitrary target model IDs intact."""
    if not model_name:
        raise ValueError("ZCode CLI requires a model_name")
    return model_name.removeprefix("openai/")


def provider_config(base_url, token, model_name, parameters):
    """Build ZCode personal provider.json payload using OpenAI Chat Completions.

    Never injects temperature, top_p, or seed overrides.
    """
    model_id = resolve_model_id(model_name)
    prop = {
        "contextWindow": parameters["context_window"],
        "supportsToolCall": True,
        "supportsJsonSchemaOutput": False,
        "supportsNativeWebSearch": False,
    }
    opts = {
        "reasoningLevel": {
            "values": ["low", "medium", "high", "max"],
            "map": '{"reasoning_effort": reasoningLevel}',
        },
        "maxOutputTokens": {
            "max": parameters["max_output_tokens"],
            "map": '{"max_tokens": maxOutputTokens}',
        },
    }
    rule = {"providerId": _PROVIDER_ID, "modelId": model_id}
    selection_options = {}
    if parameters.get("reasoning_effort") is not None:
        selection_options["reasoningLevel"] = parameters["reasoning_effort"]
    cfg = {
        "providerConfigRules": {
            "providerRules": [
                {
                    "providerId": _PROVIDER_ID,
                    "providerName": "PHAI",
                    "config": {
                        "group": "standard-personal",
                        "access": {"type": "api-key", "apiKey": token},
                        "api": {
                            "type": "openai-chat-completions",
                            "baseUrl": base_url.rstrip("/"),
                        },
                        "personalModelIds": [model_id],
                    },
                }
            ]
        },
        "modelConfigRules": {
            "providerModelRules": [
                {
                    **rule,
                    "config": {
                        "enabled": True,
                        "properties": prop,
                        "optionSpecs": opts,
                    },
                }
            ],
            "manualProviderModelRules": [],
        },
        "defaultModelSelection": {**rule, "options": selection_options},
    }
    return {"schemaVersion": 1, "config": cfg}


def cli_config():
    """Disable external plugins, skills, hooks, memory, and MCP in isolated benchmark runs."""
    return {
        "features": dict.fromkeys(["mcp", "subagent", "memory", "skill"], False),
        "memory": {"use": False},
        **{key: {"enabled": False} for key in ("plugins", "skills", "hooks")},
    }


def launch(remote_logs_dir, provider_path, prompt_bootstrap_path, parameters, *, installation=None):
    """Return (install_root, argv, env) for running pinned ZCode in headless --json mode."""
    if installation is None:
        installation = native_installation(parameters["version"])
    root, node_bin, zcode_bin, builtin_path = installation
    argv = [
        node_bin,
        "--require",
        prompt_bootstrap_path,
        zcode_bin,
        "--mode",
        parameters["mode"],
        "--json",
        "--no-color",
        "--disallowed-tools",
        _DISALLOWED_TOOLS,
    ]
    zcode_home = f"{remote_logs_dir}/zcode-data"
    env = {
        "HOME": zcode_home,
        "ZCODE_DATA_BASE_DIR": zcode_home,
        "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE": provider_path,
        "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE": builtin_path,
        "XDG_CONFIG_HOME": f"{zcode_home}/.config",
        "XDG_CACHE_HOME": f"{zcode_home}/.cache",
        "NO_COLOR": "1",
    }
    return root, argv, env
