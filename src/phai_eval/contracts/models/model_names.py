"""Model names for agents connecting through the platform relay."""


def openai_litellm_model_name(name: str) -> str:
    """Select LiteLLM's OpenAI provider while preserving slashes in model names."""
    return name if name.startswith("openai/") else "openai/" + name
