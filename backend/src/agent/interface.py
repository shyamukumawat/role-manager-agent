"""INTERFACE between the agent (src/agent, agent-core) and chat (src/chat, chat-api).

Owned by the lead: change it only through a change request. agent-core implements
`llm_configured`, `build_user_message`, `tools_for` and `run_turn`, and re-exports them from
src/agent/__init__.py; chat-api only imports from `src.agent` / `src.agent.interface`.

Flow of one turn:
    POST /chat/sessions/{id}/messages
      chat-api: msg = build_user_message(ctx, text=...)  -> persist (role "user")
      chat-api: starts a background turn -> run_turn(ctx, history, io)
      agent:    io.append_message(...) for every assistant / tool message, as soon as it exists
                io.emit(...) for every streaming event
                io.record_usage(...) after every LLM call
                io.cancelled() checked between steps
      agent:    returns TurnResult(status=...)
History must be replayed EXACTLY as stored (append-only): Claude's thinking blocks are bound to the
conversation prefix, so never edit or reorder stored messages, and never change a session's system
prompt or tool list after it is created.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from src.auth.deps import CurrentUser

MessageRole = Literal["user", "assistant", "tool", "event"]
TurnStatus = Literal["done", "awaiting_input", "max_steps", "refused", "cancelled", "failed"]

# Event types the agent emits (also the SSE event names; see docs/api/phase2.md).
EVENT_THINKING_DELTA = "thinking_delta"  # {"text"}: summarized reasoning, shown dim in the CLI
EVENT_TEXT_DELTA = "text_delta"  # {"text"}
EVENT_TOOL_STARTED = "tool_started"  # {"tool_use_id","name","label"}
EVENT_TOOL_FINISHED = "tool_finished"  # {"tool_use_id","name","ok","summary"}
EVENT_CREDENTIALS_REQUEST = "credentials_request"  # see contract
EVENT_NOTICE = "notice"  # {"level": "info"|"warning", "message"}: e.g. fallback model used


@dataclass(frozen=True)
class StoredMessage:
    """One row of chat_messages.

    content: provider-neutral blocks, used for display and for providers without raw replay:
      {"type":"text","text":...,"hidden":bool?}   hidden=True -> sent to the LLM, not shown to users
      {"type":"tool_use","id","name","input"}
      {"type":"tool_result","tool_use_id","content":str,"is_error":bool}
      {"type":"event","kind":...,...}             role "event" only (e.g. connection_result)
    provider_payload: for role "assistant", the provider's raw content exactly as returned
      ({"provider":"anthropic","model":...,"content":[...raw blocks incl. thinking...]}),
      replayed unchanged on the next request. None for other roles.
    """

    role: MessageRole
    content: list[dict[str, Any]]
    provider_payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class TurnContext:
    user: CurrentUser  # the operator; tools re-check capabilities on every call
    session_id: uuid.UUID
    turn_id: uuid.UUID
    provider: str  # fixed per session
    model: str  # fixed per session
    tool_names: tuple[str, ...]  # fixed per session (from tools_for at session creation)


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


class TurnIO(Protocol):
    """Implemented by chat-api. All methods are thread-safe and commit their own DB work."""

    def emit(self, type: str, data: dict[str, Any]) -> None: ...
    def append_message(self, message: StoredMessage) -> None: ...
    def record_usage(self, provider: str, model: str, usage: Usage) -> None: ...
    def cancelled(self) -> bool: ...


@dataclass
class TurnResult:
    status: TurnStatus
    error_code: str | None = None  # e.g. "llm_unavailable", "llm_refused"; never a secret
    error_message: str | None = None
    usage: Usage = field(default_factory=Usage)  # totals for the turn


# Signatures implemented by agent-core (in src/agent/loop.py etc.):
#
# def llm_configured() -> bool
#     True if the configured provider can run (fake, or anthropic with an API key).
#     chat-api returns 503 llm_not_configured otherwise.
#
# def tools_for(user: CurrentUser) -> tuple[str, ...]
#     Names of the tools this user may use. chat-api stores it on the session at creation.
#
# def build_user_message(ctx: TurnContext, *, text: str | None = None,
#                        event: dict[str, Any] | None = None) -> StoredMessage
#     Exactly one of text/event. Adds a hidden per-turn context block (operator, role, UTC time,
#     connection/account summary) so the system prompt never changes. Validates `event`
#     (allowed kinds/keys only) and raises src.common.errors.ValidationFailed otherwise.
#
# def run_turn(ctx: TurnContext, history: list[StoredMessage], io: TurnIO) -> TurnResult
#     history ends with the user/event message of this turn. Never raises: errors become
#     TurnResult(status="failed", ...). Blocking; chat-api runs it in a worker thread.
