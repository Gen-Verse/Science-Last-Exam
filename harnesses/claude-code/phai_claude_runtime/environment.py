"""Pinned CLI invocation, independent of worker login state."""

import json

from phai_claude_runtime.archive import CLAUDE_VERSION, native_installation

MODEL_ALIASES = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)


def launch(token, base_url, model, logs, parameters, *, coding_tools=True, executable=None):
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": logs + "/home",
        "CLAUDE_CONFIG_DIR": logs + "/sessions",
        "ANTHROPIC_AUTH_TOKEN": token,
        "ANTHROPIC_BASE_URL": base_url,
        "IS_SANDBOX": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "ENABLE_TOOL_SEARCH": str(parameters.get("tool_search", False)).lower(),
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_MAX_RETRIES": str(parameters.get("max_retries", 10)),
    }
    window = str(parameters.get("context_window", 500000))
    env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = window
    env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = window
    env.update(dict.fromkeys(MODEL_ALIASES, model))
    for parameter, variable in (
        ("max_output_tokens", "CLAUDE_CODE_MAX_OUTPUT_TOKENS"),
        ("max_thinking_tokens", "MAX_THINKING_TOKENS"),
        ("api_timeout_ms", "API_TIMEOUT_MS"),
        ("stream_idle_timeout_ms", "CLAUDE_STREAM_IDLE_TIMEOUT_MS"),
    ):
        if parameters.get(parameter) is not None:
            env[variable] = str(parameters[parameter])
    if "API_TIMEOUT_MS" in env or "CLAUDE_STREAM_IDLE_TIMEOUT_MS" in env:
        if "API_TIMEOUT_MS" not in env:
            env["API_TIMEOUT_MS"] = env["CLAUDE_STREAM_IDLE_TIMEOUT_MS"]
        # Bun's socket idle timer otherwise silently caps the configured deadline.
        env["API_FORCE_IDLE_TIMEOUT"] = "false"
    argv = [
        executable or native_installation(parameters.get("version", CLAUDE_VERSION))[1],
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--setting-sources",
        "",
        "--disable-slash-commands",
        "--permission-mode",
        parameters.get("permission_mode", "bypassPermissions"),
    ]
    if coding_tools:
        # --bare restricts this CLI to Bash/Edit/Read, even with --tools.
        # Safe mode skips customizations without shrinking the file/search set.
        tools = "Bash,Read,Edit,Write,Grep,Glob,TodoWrite"
        env["CLAUDE_CODE_ENABLE_TASKS"] = "false"
        if parameters.get("subagents", False):
            tools += ",Agent"
        else:
            env["CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS"] = "1"
            env["CLAUDE_CODE_DISABLE_EXPLORE_PLAN_AGENTS"] = "1"
        argv += [
            "--safe-mode",
            "--tools",
            tools,
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
        ]
        argv += [
            "--settings",
            json.dumps(
                {
                    "disableAllHooks": True,
                    "autoMemoryEnabled": False,
                    "enabledPlugins": {
                        "cc-plugin-agents-md@builtin": False,
                        "cc-plugin-plugin-authoring@builtin": False,
                    },
                }
            ),
        ]
    else:
        # GUI supplies its own MCP-only tool list and isolated settings.
        argv.append("--bare")
    if parameters.get("max_turns") is not None:
        argv += ["--max-turns", str(parameters["max_turns"])]
    if parameters.get("reasoning_effort") is not None:
        argv += ["--effort", parameters["reasoning_effort"]]
    return argv, env
