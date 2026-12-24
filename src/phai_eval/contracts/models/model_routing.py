"""Identify model endpoint environment aliases without importing a runtime."""

ENDPOINT_SUFFIXES = ("_BASE_URL", "_API_BASE", "_ENDPOINT", "_API_URL")


def routing_env_key(name):
    """All OpenAI/Anthropic bindings and provider endpoint aliases are platform-owned."""
    upper = name.upper()
    if upper == "HF_ENDPOINT":
        return False  # Dependency endpoint policy remains authored, unlike model routes.
    return upper.startswith(("OPENAI_", "ANTHROPIC_")) or upper.endswith(ENDPOINT_SUFFIXES)


def model_url_key(name):
    """Endpoint bindings use the relay URL; credential fields use platform secrets."""
    upper = name.upper()
    return upper.endswith(ENDPOINT_SUFFIXES) or upper in {"API_BASE", "BASE_URL", "RELAY_URL"}
