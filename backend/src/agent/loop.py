"""The agent loop: one turn = LLM <-> tools until the model ends its turn (or a limit hits).

History is append-only. Every assistant message is stored with the provider's raw content
(`provider_payload`) and replayed unchanged; tool results are stored as role "tool" messages as
soon as they exist. The system prompt and tool list never change within a session; per-turn
context travels in a hidden text block of the user message (build_user_message).
"""

from __future__ import annotations

import logging
import re
import uuid
from collections import Counter
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select

from src.agent.interface import (
    EVENT_NOTICE,
    EVENT_TOOL_FINISHED,
    EVENT_TOOL_STARTED,
    StoredMessage,
    TurnContext,
    TurnIO,
    TurnResult,
    Usage,
)
from src.agent.llm import get_provider
from src.agent.llm.base import (
    STOP_MAX_TOKENS,
    STOP_PAUSE_TURN,
    STOP_REFUSAL,
    AssistantTurn,
    LLMProvider,
    ProviderError,
)
from src.agent.prompts import SYSTEM_PROMPT
from src.agent.tools import REGISTRY, tool_specs, tools_for
from src.agent.tools.base import ToolOutput, error, iso
from src.common.errors import ValidationFailed
from src.common.time import utcnow
from src.config import get_settings
from src.db.session import session_scope

log = logging.getLogger(__name__)

__all__ = ["build_user_message", "run_turn", "tools_for"]

# --- user / event messages ---------------------------------------------------------------

EVENT_KINDS = {"connection_result"}
CONNECTION_RESULT_KEYS = {"kind", "request_id", "connection_name", "ok", "connection_id",
                          "error_code"}
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")


def _invalid(message: str) -> ValidationFailed:
    return ValidationFailed(message, code="invalid_event")


def _is_uuid(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def validate_event(event: Any) -> dict[str, Any]:
    """Allowed kinds and keys only (docs/api/phase2.md). Secrets can never pass through."""
    if not isinstance(event, dict):
        raise _invalid("event must be an object")
    kind = event.get("kind")
    if kind not in EVENT_KINDS:
        raise _invalid(f"Unknown event kind '{kind}'")
    extra = sorted(set(event) - CONNECTION_RESULT_KEYS)
    if extra:
        raise ValidationFailed(f"Keys not allowed in a {kind} event: {', '.join(extra)}",
                               code="invalid_event", details={"keys": extra})
    if not _is_uuid(event.get("request_id")):
        raise _invalid("request_id must be a UUID")
    if not isinstance(event.get("ok"), bool):
        raise _invalid("ok must be true or false")
    name = event.get("connection_name")
    if name is not None and not (isinstance(name, str) and _NAME_RE.match(name)):
        raise _invalid("connection_name is not a valid connection name")
    conn_id = event.get("connection_id")
    if conn_id is not None and not _is_uuid(conn_id):
        raise _invalid("connection_id must be a UUID or null")
    code = event.get("error_code")
    if code is not None and not (isinstance(code, str) and _CODE_RE.match(code)):
        raise _invalid("error_code must be a short snake_case code or null")
    return {"kind": kind, "request_id": event["request_id"], "connection_name": name,
            "ok": event["ok"], "connection_id": conn_id, "error_code": code}


def _context_text(ctx: TurnContext) -> str:
    """Hidden per-turn context. Only server-side facts; no AWS-sourced free text."""
    lines = [
        "<turn_context>",
        f"operator: {ctx.user.display_name} <{ctx.user.email}>, rolemgr role: {ctx.user.role}",
        f"utc_now: {iso(utcnow().replace(microsecond=0))}",
    ]
    try:
        from src.connections.models import Connection
        from src.inventory.models import Account

        with session_scope() as db:
            conns = list(db.execute(select(Connection.name, Connection.type, Connection.status)
                                    .order_by(Connection.name).limit(20)))
            accounts = list(db.scalars(select(Account)))
            envs = Counter((a.environment.name if a.environment else "unclassified")
                           for a in accounts)
            last = db.scalar(select(func.max(Account.last_snapshot_at)))
            oldest = db.scalar(select(func.min(Account.last_snapshot_at)))
        if conns:
            lines.append("connections: " + ", ".join(f"{n} ({t}, {s})" for n, t, s in conns))
        else:
            lines.append("connections: none registered yet")
        lines.append(f"accounts: {len(accounts)}"
                     + (" (" + ", ".join(f"{k}: {v}" for k, v in sorted(envs.items())) + ")"
                        if accounts else ""))
        lines.append(f"iam_snapshot: newest {iso(last) or 'never'}, "
                     f"oldest {iso(oldest) or 'never'}")
    except Exception:  # noqa: BLE001 - context is best effort
        log.exception("could not build the turn context")
    lines.append("</turn_context>")
    return "\n".join(lines)


def build_user_message(ctx: TurnContext, *, text: str | None = None,
                       event: dict[str, Any] | None = None) -> StoredMessage:
    if (text is None) == (event is None):
        raise ValidationFailed("Exactly one of text and event is required",
                               code="validation_error")
    if event is not None:
        clean = validate_event(event)
        return StoredMessage(role="event", content=[
            {"type": "text", "text": _context_text(ctx), "hidden": True},
            {"type": "event", **clean},
        ])
    if not isinstance(text, str) or not text.strip():
        raise ValidationFailed("Message content must not be empty", code="validation_error")
    return StoredMessage(role="user", content=[
        {"type": "text", "text": _context_text(ctx), "hidden": True},
        {"type": "text", "text": text},
    ])


# --- the turn ----------------------------------------------------------------------------

def _add(total: Usage, u: Usage) -> None:
    total.input_tokens += u.input_tokens
    total.output_tokens += u.output_tokens
    total.cache_read_tokens += u.cache_read_tokens
    total.cache_write_tokens += u.cache_write_tokens


def _execute(ctx: TurnContext, block: dict[str, Any]) -> ToolOutput:
    name = block.get("name", "")
    tool = REGISTRY.get(name)
    if tool is None or name not in ctx.tool_names:
        return error("unknown_tool", f"There is no tool named '{name}' in this session.")
    try:
        args = tool.input_model.model_validate(block.get("input") or {})
    except ValidationError as exc:
        problems = [{"field": ".".join(str(p) for p in e["loc"]) or "(input)",
                     "problem": e["msg"]} for e in exc.errors()[:10]]
        return error("invalid_input", f"Invalid input for {name}.", errors=problems)
    try:
        with session_scope() as db:
            return tool.run(ctx, db, args)
    except Exception:  # noqa: BLE001 - e.g. the commit failed
        log.exception("tool %s: database error", name)
        return error("internal_error", f"{name} failed unexpectedly; try again later.")


def _label(block: dict[str, Any]) -> str:
    tool = REGISTRY.get(block.get("name", ""))
    if tool is None:
        return f"Calling {block.get('name', 'a tool')}"
    try:
        return tool.label(tool.input_model.model_validate(block.get("input") or {}))[:120]
    except Exception:  # noqa: BLE001 - invalid input still gets a label
        return f"Calling {tool.name}"


def _run_tools(ctx: TurnContext, io: TurnIO, turn: AssistantTurn, *,
               skip_reason: str | None = None) -> tuple[StoredMessage, list[ToolOutput]]:
    """Run every tool_use of the assistant message (or answer each with an error when
    `skip_reason` is set) and append ONE tool message with all results."""
    results: list[dict[str, Any]] = []
    outputs: list[ToolOutput] = []
    for block in turn.tool_uses:
        if skip_reason is not None:
            out = error("not_run", skip_reason)
        else:
            io.emit(EVENT_TOOL_STARTED, {"turn_id": str(ctx.turn_id), "tool_use_id": block["id"],
                                         "name": block["name"], "label": _label(block)})
            out = _execute(ctx, block)
            io.emit(EVENT_TOOL_FINISHED, {"turn_id": str(ctx.turn_id),
                                          "tool_use_id": block["id"], "name": block["name"],
                                          "ok": out.ok, "summary": out.summary[:200]})
        outputs.append(out)
        results.append({"type": "tool_result", "tool_use_id": block["id"],
                        "content": out.content, "is_error": not out.ok})
    message = StoredMessage(role="tool", content=results)
    io.append_message(message)
    return message, outputs


def _system_prompt() -> str:
    return SYSTEM_PROMPT


def run_turn(ctx: TurnContext, history: list[StoredMessage], io: TurnIO, *,
             provider: LLMProvider | None = None) -> TurnResult:
    """Run one turn. Never raises: every failure becomes a TurnResult."""
    total = Usage()
    try:
        return _run_turn(ctx, list(history), io, provider, total)
    except Exception:  # noqa: BLE001 - the contract: never raise
        log.exception("turn %s failed", ctx.turn_id)
        return TurnResult(status="failed", error_code="internal_error",
                          error_message="The assistant hit an internal error.", usage=total)


def _run_turn(ctx: TurnContext, history: list[StoredMessage], io: TurnIO,
              provider: LLMProvider | None, total: Usage) -> TurnResult:
    settings = get_settings()
    try:
        llm = provider or get_provider(ctx.provider, ctx.model)
    except ProviderError as exc:
        return TurnResult(status="failed", error_code=exc.code, error_message=exc.message,
                          usage=total)
    system = _system_prompt()
    tools = tool_specs(ctx.tool_names)
    tid = str(ctx.turn_id)

    def on_event(kind: str, data: dict[str, Any]) -> None:
        io.emit(kind, {"turn_id": tid, **data})

    for _step in range(max(1, settings.chat_max_steps)):
        if io.cancelled():
            return TurnResult(status="cancelled", usage=total)
        try:
            turn = llm.stream_turn(system, history, tools, on_event)
        except ProviderError as exc:
            return TurnResult(status="failed", error_code=exc.code,
                              error_message=exc.message, usage=total)
        _add(total, turn.usage)
        io.record_usage(llm.name, turn.model or ctx.model, turn.usage)
        for notice in turn.notices:
            io.emit(EVENT_NOTICE, {"turn_id": tid, "level": notice.level,
                                   "message": notice.message})

        if turn.stop_reason == STOP_REFUSAL:
            # Partial output of a declined response is discarded, not stored.
            return TurnResult(status="refused", error_code="llm_refused",
                              error_message="The model declined this request.", usage=total)

        assistant = StoredMessage(role="assistant", content=turn.content,
                                  provider_payload=turn.payload)
        io.append_message(assistant)
        history.append(assistant)

        if turn.stop_reason == STOP_PAUSE_TURN:
            continue

        if not turn.tool_uses:
            if turn.stop_reason == STOP_MAX_TOKENS:
                io.emit(EVENT_NOTICE, {"turn_id": tid, "level": "warning",
                                       "message": "The reply hit the output limit and may be "
                                                  "cut off."})
            return TurnResult(status="done", usage=total)

        if turn.stop_reason == STOP_MAX_TOKENS:
            # A truncated tool input parses as a valid partial object: never run it.
            tool_msg, outputs = _run_tools(ctx, io, turn, skip_reason=(
                "The tool input was cut off by the output limit; the tool was not run. Retry "
                "with a smaller request."))
        elif io.cancelled():
            tool_msg, outputs = _run_tools(ctx, io, turn,
                                           skip_reason="Cancelled by the operator.")
        else:
            tool_msg, outputs = _run_tools(ctx, io, turn)
        history.append(tool_msg)

        if any(o.awaiting_input for o in outputs):
            for out in outputs:
                for kind, data in out.events:
                    io.emit(kind, {"turn_id": tid, **data})
            return TurnResult(status="awaiting_input", usage=total)

    if io.cancelled():
        return TurnResult(status="cancelled", usage=total)
    return TurnResult(status="max_steps", error_code="max_steps",
                      error_message=f"Stopped after {settings.chat_max_steps} steps.",
                      usage=total)

