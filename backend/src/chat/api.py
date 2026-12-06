"""Chat endpoints (/chat/*) and LLM usage (/usage). See docs/api/phase2.md."""

import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Literal

import anyio
from fastapi import APIRouter, Depends, Header, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from src.auth.deps import CurrentUser, require
from src.chat import runner, service
from src.chat.schemas import (
    CancelAccepted,
    MessageAccepted,
    MessageList,
    MessagePost,
    SessionCreate,
    SessionList,
    SessionOut,
    SessionPatch,
    UsageOut,
)
from src.common import capabilities as caps
from src.db.session import get_db, get_sessionmaker

chat = APIRouter(prefix="/chat", tags=["chat"])
usage = APIRouter(prefix="/usage", tags=["usage"])

POLL_SECONDS = 0.25
PING_SECONDS = 15.0


def on_startup() -> None:
    try:
        runner.recover_interrupted_turns()
    except Exception:  # noqa: BLE001 - e.g. tables not migrated yet; never block startup
        runner.log.exception("chat: crash recovery failed")
    runner.start()


def on_shutdown() -> None:
    runner.stop()


# --- sessions --------------------------------------------------------------------------------

@chat.post("/sessions", response_model=SessionOut, status_code=status.HTTP_201_CREATED)
def create_session(
    body: SessionCreate | None = None,
    user: CurrentUser = Depends(require(caps.CHAT_USE)),
    db: Session = Depends(get_db),
) -> SessionOut:
    return service.create_session(db, user, body or SessionCreate())


@chat.get("/sessions", response_model=SessionList)
def list_sessions(
    status: Literal["active", "archived"] = "active",
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = None,
    user: CurrentUser = Depends(require(caps.CHAT_USE)),
    db: Session = Depends(get_db),
) -> SessionList:
    items, next_cursor = service.list_sessions(db, user, status=status, limit=limit,
                                               cursor=cursor)
    return SessionList(items=items, next_cursor=next_cursor)


@chat.get("/sessions/{session_id}", response_model=SessionOut)
def get_session(
    session_id: uuid.UUID,
    user: CurrentUser = Depends(require(caps.CHAT_USE)),
    db: Session = Depends(get_db),
) -> SessionOut:
    return service.get_session(db, user, session_id)


@chat.patch("/sessions/{session_id}", response_model=SessionOut)
def patch_session(
    session_id: uuid.UUID,
    body: SessionPatch,
    user: CurrentUser = Depends(require(caps.CHAT_USE)),
    db: Session = Depends(get_db),
) -> SessionOut:
    return service.patch_session(db, user, session_id, body)


# --- messages --------------------------------------------------------------------------------

@chat.get("/sessions/{session_id}/messages", response_model=MessageList)
def list_messages(
    session_id: uuid.UUID,
    after_seq: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    user: CurrentUser = Depends(require(caps.CHAT_USE)),
    db: Session = Depends(get_db),
) -> MessageList:
    items, next_after = service.list_messages(db, user, session_id, after_seq=after_seq,
                                              limit=limit)
    return MessageList(items=items, next_after_seq=next_after)


@chat.post("/sessions/{session_id}/messages", response_model=MessageAccepted,
           status_code=status.HTTP_202_ACCEPTED)
def post_message(
    session_id: uuid.UUID,
    body: MessagePost,
    user: CurrentUser = Depends(require(caps.CHAT_USE)),
    db: Session = Depends(get_db),
) -> MessageAccepted:
    turn_id, seq = service.post_message(db, user, session_id, body)
    return MessageAccepted(turn_id=turn_id, message_seq=seq)


@chat.post("/sessions/{session_id}/cancel", response_model=CancelAccepted,
           status_code=status.HTTP_202_ACCEPTED)
def cancel(
    session_id: uuid.UUID,
    user: CurrentUser = Depends(require(caps.CHAT_USE)),
    db: Session = Depends(get_db),
) -> CancelAccepted:
    return CancelAccepted(turn_id=service.cancel_turn(db, user, session_id))


# --- event stream (SSE) ----------------------------------------------------------------------

def _poll(session_id: uuid.UUID, after_seq: int) -> tuple[list[tuple[int, str, dict]], bool]:
    """One poll in a fresh DB session. Returns plain tuples (no ORM objects leave the session)."""
    db = get_sessionmaker()()
    try:
        events, active = service.poll_events(db, session_id, after_seq)
        return [(e.seq, e.type, dict(e.data or {})) for e in events], active
    finally:
        db.close()


def _format(seq: int, type: str, data: dict) -> str:
    return f"id: {seq}\nevent: {type}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


async def _stream(session_id: uuid.UUID, after_seq: int) -> AsyncIterator[str]:
    """Send every event after `after_seq`; close once caught up and no turn is queued/running."""
    last_sent = time.monotonic()
    while True:
        events, active = await anyio.to_thread.run_sync(_poll, session_id, after_seq)
        for seq, type, data in events:
            after_seq = seq
            last_sent = time.monotonic()
            yield _format(seq, type, data)
        if not events and not active:
            return
        if events:
            continue  # there may be more; poll again at once
        if time.monotonic() - last_sent >= PING_SECONDS:
            last_sent = time.monotonic()
            yield ": ping\n\n"
        await anyio.sleep(POLL_SECONDS)


@chat.get("/sessions/{session_id}/events")
def events(
    session_id: uuid.UUID,
    after_seq: int = Query(0, ge=0),
    last_event_id: str | None = Header(default=None),
    user: CurrentUser = Depends(require(caps.CHAT_USE)),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    service.get_owned_session(db, user, session_id)
    db.close()  # don't hold a DB connection for the life of the stream
    if last_event_id is not None and last_event_id.strip().isdigit():
        after_seq = int(last_event_id.strip())  # Last-Event-ID takes precedence
    return StreamingResponse(
        _stream(session_id, after_seq),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- usage -----------------------------------------------------------------------------------

@usage.get("", response_model=UsageOut)
def get_usage(
    days: int = Query(7, ge=1, le=90),
    person_id: uuid.UUID | None = None,
    user: CurrentUser = Depends(require(caps.CHAT_USE)),
    db: Session = Depends(get_db),
) -> UsageOut:
    return service.get_usage(db, user, days=days, person_id=person_id)


# Auto-mounted by src/main.py under /api/v1 (the registry looks for `router`).
router = APIRouter()
router.include_router(chat)
router.include_router(usage)
