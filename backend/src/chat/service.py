"""Chat business logic: sessions, messages, turns, events, budget and usage.

The agent is reached only through `src.agent` (see src/agent/interface.py). Its functions are
looked up at call time (`agent.run_turn`, ...) so tests can monkeypatch them.

Locking: any transaction that allocates a seq number or changes a turn's status locks the session
row FIRST (`lock_session`), so all writers of one session are serialized in the same order.
"""

import base64
import binascii
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

import src.agent as agent
from src.agent.interface import StoredMessage, TurnContext
from src.audit.service import record
from src.auth.deps import CurrentUser
from src.chat import runner
from src.chat.models import (
    ACTIVE_TURN_STATUSES,
    DEFAULT_TITLE,
    OPEN_TURN_STATUSES,
    ChatEvent,
    ChatMessage,
    ChatSession,
    ChatTurn,
    LlmUsage,
)
from src.chat.schemas import (
    ActiveTurn,
    MessageOut,
    MessagePost,
    SessionCreate,
    SessionOut,
    SessionPatch,
    UsageBudget,
    UsageDay,
    UsageOut,
)
from src.common import capabilities as caps
from src.common.errors import (
    BadRequest,
    Conflict,
    Forbidden,
    NotFound,
    RateLimited,
    ServiceUnavailable,
)
from src.common.ids import uuid7
from src.common.time import as_utc, utcnow
from src.config import get_settings

TITLE_FROM_MESSAGE_CHARS = 60
RATE_LIMIT_TURNS = 10  # per person
RATE_LIMIT_WINDOW = timedelta(minutes=1)


# --- helpers ---------------------------------------------------------------------------------

def lock_session(db: Session, session_id: uuid.UUID) -> ChatSession | None:
    """Load the session row with a row lock (no-op on SQLite) and fresh values."""
    return db.scalars(
        select(ChatSession)
        .where(ChatSession.id == session_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()


def next_message_seq(chat: ChatSession) -> int:
    """Caller must hold the session lock (lock_session)."""
    chat.message_seq = (chat.message_seq or 0) + 1
    return chat.message_seq


def append_event(
    db: Session, chat: ChatSession, turn_id: uuid.UUID | None, type: str, data: dict[str, Any]
) -> ChatEvent:
    """Store one stream event. Caller must hold the session lock. Does NOT commit."""
    chat.event_seq = (chat.event_seq or 0) + 1
    payload = {"turn_id": str(turn_id) if turn_id else None, **data}
    event = ChatEvent(session_id=chat.id, seq=chat.event_seq, turn_id=turn_id, type=type,
                      data=payload)
    db.add(event)
    db.flush()
    return event


def visible_content(content: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Drop blocks marked hidden (per-turn context the LLM sees but users don't)."""
    return [b for b in (content or []) if isinstance(b, dict) and not b.get("hidden")]


def _require_llm() -> None:
    if not agent.llm_configured():
        raise ServiceUnavailable(
            "The LLM provider is not configured (no API key set)", code="llm_not_configured"
        )


def _not_found() -> NotFound:
    return NotFound("Chat session not found", code="session_not_found")


def get_owned_session(
    db: Session, user: CurrentUser, session_id: uuid.UUID, *, lock: bool = False
) -> ChatSession:
    """Chats are private: someone else's session is indistinguishable from a missing one."""
    chat = lock_session(db, session_id) if lock else db.get(ChatSession, session_id)
    if chat is None or chat.person_id != user.id:
        raise _not_found()
    return chat


def _open_turns(db: Session, session_ids: list[uuid.UUID]) -> dict[uuid.UUID, ChatTurn]:
    if not session_ids:
        return {}
    rows = db.scalars(
        select(ChatTurn)
        .where(ChatTurn.session_id.in_(session_ids), ChatTurn.status.in_(OPEN_TURN_STATUSES))
        .order_by(ChatTurn.id)
    )
    return {t.session_id: t for t in rows}  # newest wins


def session_out(chat: ChatSession, open_turn: ChatTurn | None) -> SessionOut:
    out = SessionOut.model_validate(chat)
    out.last_event_seq = chat.event_seq or 0
    if open_turn is not None:
        out.active_turn = ActiveTurn(id=open_turn.id, status=open_turn.status)
    return out


def _session_out(db: Session, chat: ChatSession) -> SessionOut:
    return session_out(chat, _open_turns(db, [chat.id]).get(chat.id))


# --- sessions --------------------------------------------------------------------------------

def create_session(db: Session, user: CurrentUser, body: SessionCreate) -> SessionOut:
    _require_llm()
    settings = get_settings()
    chat = ChatSession(
        person_id=user.id,
        title=body.title or DEFAULT_TITLE,
        title_locked=body.title is not None,
        provider=settings.llm_provider,
        model=settings.llm_model,
        tool_names=list(agent.tools_for(user)),
        status="active",
        turn_count=0,
        activity_at=utcnow(),
        message_seq=0,
        event_seq=0,
    )
    db.add(chat)
    db.flush()
    record(db, actor=user, action="chat.session_created", target_type="chat_session",
           target_id=str(chat.id), details={"provider": chat.provider, "model": chat.model})
    db.commit()
    return session_out(chat, None)


def _encode_session_cursor(chat: ChatSession) -> str:
    raw = f"{as_utc(chat.activity_at).isoformat()}|{chat.id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_session_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        at, sid = raw.split("|", 1)
        return datetime.fromisoformat(at), uuid.UUID(sid)
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError) as exc:
        raise BadRequest("Invalid cursor", code="invalid_cursor") from exc


def list_sessions(
    db: Session, user: CurrentUser, *, status: str, limit: int, cursor: str | None
) -> tuple[list[SessionOut], str | None]:
    """Newest activity first (last_message_at, or created_at for sessions without messages)."""
    stmt = select(ChatSession).where(ChatSession.person_id == user.id,
                                     ChatSession.status == status)
    if cursor:
        at, sid = _decode_session_cursor(cursor)
        stmt = stmt.where(or_(ChatSession.activity_at < at,
                              and_(ChatSession.activity_at == at, ChatSession.id < sid)))
    rows = list(db.scalars(
        stmt.order_by(ChatSession.activity_at.desc(), ChatSession.id.desc()).limit(limit + 1)
    ))
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = _encode_session_cursor(rows[-1])
    turns = _open_turns(db, [c.id for c in rows])
    return [session_out(c, turns.get(c.id)) for c in rows], next_cursor


def get_session(db: Session, user: CurrentUser, session_id: uuid.UUID) -> SessionOut:
    return _session_out(db, get_owned_session(db, user, session_id))


def patch_session(
    db: Session, user: CurrentUser, session_id: uuid.UUID, body: SessionPatch
) -> SessionOut:
    chat = get_owned_session(db, user, session_id, lock=True)
    if body.title is not None:
        chat.title = body.title
        chat.title_locked = True
    if body.status is not None:
        chat.status = body.status
    db.commit()
    return _session_out(db, chat)


# --- messages --------------------------------------------------------------------------------

def list_messages(
    db: Session, user: CurrentUser, session_id: uuid.UUID, *, after_seq: int, limit: int
) -> tuple[list[MessageOut], int | None]:
    get_owned_session(db, user, session_id)
    rows = list(db.scalars(
        select(ChatMessage)
        .where(ChatMessage.session_id == session_id, ChatMessage.seq > after_seq)
        .order_by(ChatMessage.seq)
        .limit(limit + 1)
    ))
    more = len(rows) > limit
    rows = rows[:limit]
    items = []
    for m in rows:
        content = visible_content(m.content)
        if m.content and not content:
            continue  # nothing a user may see (e.g. only hidden context)
        # provider_payload is deliberately never copied into the response.
        items.append(MessageOut(seq=m.seq, role=m.role, turn_id=m.turn_id,
                                created_at=m.created_at, content=content))
    return items, (rows[-1].seq if more and rows else None)


def _day_start(now: datetime) -> datetime:
    return datetime(now.year, now.month, now.day, tzinfo=UTC)


def tokens_used_today(db: Session, person_id: uuid.UUID, now: datetime | None = None) -> int:
    """Budget arithmetic: uncached input + output since 00:00 UTC (cache reads don't count)."""
    start = _day_start(now or utcnow())
    used = db.scalar(
        select(func.coalesce(func.sum(LlmUsage.input_tokens + LlmUsage.output_tokens), 0))
        .where(LlmUsage.person_id == person_id, LlmUsage.created_at >= start)
    )
    return int(used or 0)


def _iso_z(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_budget(db: Session, user: CurrentUser) -> None:
    limit = get_settings().chat_daily_token_budget
    if limit <= 0:
        return
    now = utcnow()
    used = tokens_used_today(db, user.id, now)
    if used >= limit:
        resets_at = _day_start(now) + timedelta(days=1)
        raise RateLimited(
            "Daily LLM token budget used up",
            code="budget_exceeded",
            details={"limit": limit, "used": used, "resets_at": _iso_z(resets_at)},
        )


def _check_rate(db: Session, user: CurrentUser) -> None:
    since = utcnow() - RATE_LIMIT_WINDOW
    count = db.scalar(
        select(func.count()).select_from(ChatTurn)
        .where(ChatTurn.person_id == user.id, ChatTurn.created_at >= since)
    )
    if (count or 0) >= RATE_LIMIT_TURNS:
        raise RateLimited(
            f"More than {RATE_LIMIT_TURNS} turns per minute; slow down",
            code="rate_limited",
            details={"limit_per_minute": RATE_LIMIT_TURNS},
        )


def post_message(
    db: Session, user: CurrentUser, session_id: uuid.UUID, body: MessagePost
) -> tuple[uuid.UUID, int]:
    """Persist a user/event message, queue its turn and hand it to the runner. -> (turn, seq)"""
    chat = get_owned_session(db, user, session_id, lock=True)
    _require_llm()
    if chat.status == "archived":
        raise Conflict("This chat is archived", code="session_archived")
    active = db.scalars(
        select(ChatTurn)
        .where(ChatTurn.session_id == chat.id, ChatTurn.status.in_(ACTIVE_TURN_STATUSES))
        .limit(1)
    ).first()
    if active is not None:
        raise Conflict("A turn is still in progress", code="turn_in_progress",
                       details={"turn_id": str(active.id)})
    max_turns = get_settings().chat_max_turns_per_session
    if chat.turn_count >= max_turns:
        raise Conflict(f"This chat reached {max_turns} turns; start a new chat",
                       code="session_full", details={"max_turns": max_turns})
    _check_budget(db, user)
    _check_rate(db, user)

    turn_id = uuid7()
    ctx = TurnContext(user=user, session_id=chat.id, turn_id=turn_id, provider=chat.provider,
                      model=chat.model, tool_names=tuple(chat.tool_names or ()))
    # The agent validates events (allowed kinds/keys) and adds the hidden per-turn context.
    # It raises ValidationFailed(code="invalid_event") for a bad event.
    message: StoredMessage = agent.build_user_message(ctx, text=body.content, event=body.event)

    now = utcnow()
    for waiting in db.scalars(
        select(ChatTurn).where(ChatTurn.session_id == chat.id,
                               ChatTurn.status == "awaiting_input")
    ):
        waiting.status = "done"
        waiting.finished_at = waiting.finished_at or now

    seq = next_message_seq(chat)
    db.add(ChatTurn(id=turn_id, session_id=chat.id, person_id=user.id, status="queued",
                    trigger_message_seq=seq, cancel_requested=False))
    db.flush()
    db.add(ChatMessage(session_id=chat.id, seq=seq, turn_id=turn_id, role=message.role,
                       content=list(message.content), provider_payload=message.provider_payload,
                       created_at=now))
    chat.turn_count += 1
    chat.last_message_at = now
    chat.activity_at = now
    if not chat.title_locked and body.content is not None:
        chat.title = body.content.strip()[:TITLE_FROM_MESSAGE_CHARS] or DEFAULT_TITLE
        chat.title_locked = True
    db.commit()

    runner.submit(turn_id, user)
    return turn_id, seq


def cancel_turn(db: Session, user: CurrentUser, session_id: uuid.UUID) -> uuid.UUID:
    chat = get_owned_session(db, user, session_id, lock=True)
    turn = db.scalars(
        select(ChatTurn)
        .where(ChatTurn.session_id == chat.id, ChatTurn.status.in_(OPEN_TURN_STATUSES))
        .order_by(ChatTurn.id.desc())
        .limit(1)
    ).first()
    if turn is None:
        raise Conflict("No active turn to cancel", code="no_active_turn")
    if turn.status == "awaiting_input":
        turn.status = "cancelled"
        turn.finished_at = utcnow()
    else:
        turn.cancel_requested = True  # the runner/agent stops at its next step
    db.commit()
    return turn.id


# --- event stream ----------------------------------------------------------------------------

def poll_events(
    db: Session, session_id: uuid.UUID, after_seq: int, limit: int = 500
) -> tuple[list[ChatEvent], bool]:
    """-> (events after `after_seq`, whether a turn is queued/running).

    The active check runs BEFORE the event read: a turn's final status and its turn_finished
    event are committed together, so "not active and no new events" means the stream is done.
    """
    active = db.scalars(
        select(ChatTurn.id)
        .where(ChatTurn.session_id == session_id, ChatTurn.status.in_(ACTIVE_TURN_STATUSES))
        .limit(1)
    ).first() is not None
    events = list(db.scalars(
        select(ChatEvent)
        .where(ChatEvent.session_id == session_id, ChatEvent.seq > after_seq)
        .order_by(ChatEvent.seq)
        .limit(limit)
    ))
    return events, active


# --- usage -----------------------------------------------------------------------------------

def get_usage(
    db: Session, user: CurrentUser, *, days: int, person_id: uuid.UUID | None
) -> UsageOut:
    target = person_id or user.id
    if target != user.id and not user.can(caps.AUDIT_READ_ALL):
        raise Forbidden(
            "Viewing someone else's usage needs the 'audit.read_all' capability",
            code="insufficient_permissions",
            details={"required": caps.AUDIT_READ_ALL, "role": user.role},
        )
    now = utcnow()
    today = now.date()
    first_day = today - timedelta(days=days - 1)
    start = datetime(first_day.year, first_day.month, first_day.day, tzinfo=UTC)
    rows = db.execute(
        select(LlmUsage.created_at, LlmUsage.input_tokens, LlmUsage.output_tokens,
               LlmUsage.cache_read_tokens)
        .where(LlmUsage.person_id == target, LlmUsage.created_at >= start)
    ).all()
    buckets: dict[date, UsageDay] = {
        first_day + timedelta(days=i): UsageDay(date=first_day + timedelta(days=i))
        for i in range(days)
    }
    for created_at, inp, out, cache_read in rows:
        day = buckets.get(as_utc(created_at).astimezone(UTC).date())
        if day is None:
            continue
        day.input_tokens += inp or 0
        day.output_tokens += out or 0
        day.cache_read_tokens += cache_read or 0
        day.llm_calls += 1
    return UsageOut(
        person_id=target,
        budget=UsageBudget(
            daily_tokens=max(get_settings().chat_daily_token_budget, 0),
            used_today=tokens_used_today(db, target, now),
            resets_at=_day_start(now) + timedelta(days=1),
        ),
        days=[buckets[d] for d in sorted(buckets)],
    )
