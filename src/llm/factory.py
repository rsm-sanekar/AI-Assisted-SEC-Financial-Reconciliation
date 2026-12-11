"""Build the configured LLM. Adding a provider means adding one adapter and one line here."""
from __future__ import annotations

from src.config import LLM_BASE_URL, LLM_MODEL, LLM_PROVIDER


def get_llm(provider: str | None = None, model: str | None = None, base_url: str | None = None):
    provider = (provider or LLM_PROVIDER).lower()
    model = model or LLM_MODEL
    if provider == "anthropic":
        from src.llm.providers.anthropic import AnthropicLLM
        return AnthropicLLM(model)
    if provider in ("openai", "openai_compatible"):
        from src.llm.providers.openai_compatible import OpenAICompatibleLLM
        return OpenAICompatibleLLM(model, base_url=base_url or LLM_BASE_URL)
    raise ValueError(f"Unknown LLM_PROVIDER '{provider}'. Use 'anthropic' or 'openai_compatible'.")
