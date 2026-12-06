"""LLM providers. A session is locked to one provider/model (see interface.TurnContext)."""

from src.agent.llm.base import (
    AssistantTurn,
    LLMProvider,
    Notice,
    ProviderError,
    ToolSpec,
)
from src.config import get_settings

PROVIDERS = ("anthropic", "fake")


def get_provider(name: str, model: str) -> LLMProvider:
    if name == "anthropic":
        from src.agent.llm.anthropic import AnthropicProvider

        return AnthropicProvider(model)
    if name == "fake":
        from src.agent.llm.fake import FakeProvider

        return FakeProvider(model)
    raise ProviderError(f"Unknown LLM provider '{name}'.", code="llm_unavailable")


def llm_configured() -> bool:
    """True when the configured provider can be used: always for `fake`, and for `anthropic`
    when an API key is set (the key itself is never returned or logged)."""
    s = get_settings()
    if s.llm_provider == "fake":
        return True
    if s.llm_provider == "anthropic":
        return bool(s.anthropic_api_key)
    return False


__all__ = [
    "AssistantTurn",
    "LLMProvider",
    "Notice",
    "PROVIDERS",
    "ProviderError",
    "ToolSpec",
    "get_provider",
    "llm_configured",
]
