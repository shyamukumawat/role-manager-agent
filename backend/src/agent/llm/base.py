"""Provider-neutral LLM layer.

A provider turns (system prompt, stored history, tool specs) into ONE assistant message, streaming
`thinking_delta` / `text_delta` events through `on_event` while it runs.

Preserved thinking: `AssistantTurn.payload` holds the provider's raw content blocks exactly as
returned. It is stored as the assistant message's `provider_payload` and replayed unchanged on
every later request of the session (append-only history).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from src.agent.interface import StoredMessage, Usage

OnEvent = Callable[[str, dict[str, Any]], None]

# Neutral stop reasons the loop understands.
STOP_END_TURN = "end_turn"
STOP_TOOL_USE = "tool_use"
STOP_MAX_TOKENS = "max_tokens"
STOP_REFUSAL = "refusal"
STOP_PAUSE_TURN = "pause_turn"


@dataclass(frozen=True)
class ToolSpec:
    """A tool definition as the provider sees it. Built deterministically from the registry."""

    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class Notice:
    level: str  # "info" | "warning"
    message: str


@dataclass
class AssistantTurn:
    content: list[dict[str, Any]]  # neutral blocks: text / tool_use
    payload: dict[str, Any] | None  # provider raw content (stored as provider_payload)
    stop_reason: str
    model: str  # the model that actually produced this message (may be a fallback model)
    usage: Usage = field(default_factory=Usage)
    notices: list[Notice] = field(default_factory=list)
    refusal_category: str | None = None

    @property
    def tool_uses(self) -> list[dict[str, Any]]:
        return [b for b in self.content if b.get("type") == "tool_use"]


class ProviderError(Exception):
    """The provider failed after its own retries. `message` must never contain a secret."""

    def __init__(self, message: str, code: str = "llm_unavailable") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


def event_text(block: dict[str, Any]) -> str:
    """How an `event` block (role "event") is shown to the model. Deterministic: the same stored
    block always renders to the same text, so replays keep the prefix byte-identical."""
    import json

    data = {k: v for k, v in block.items() if k != "type"}
    body = json.dumps(data, sort_keys=True, separators=(",", ":"))
    hint = ""
    if block.get("kind") == "connection_result":
        hint = (
            "\nThe operator finished (or aborted) the secure credentials prompt in their own "
            "terminal. No secret was shared with you. If ok is true, continue the setup guide "
            "(for example check get_setup_status, then refresh_account). If ok is false, explain "
            "the error_code and how to fix it."
        )
    return f"<system_event>{body}</system_event>{hint}"


class LLMProvider(Protocol):
    name: str
    model: str

    def stream_turn(
        self,
        system: str,
        history: list[StoredMessage],
        tools: list[ToolSpec],
        on_event: OnEvent,
    ) -> AssistantTurn: ...
