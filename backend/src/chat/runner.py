"""Background turn runner.

Threads: the API process owns a ThreadPoolExecutor (`settings.chat_turn_workers`), started by
`start()` (called from api.on_startup). `submit(turn_id, user)` hands a committed `queued` turn to
it; `run_turn_job` executes it in a worker thread:

    queued -> running (+ turn_started event)
    load the history -> agent.run_turn(ctx, history, io) -> final status + usage
    (+ turn_finished event, in the SAME transaction as the final status) -> audit on failure

Every DB access uses its own short `session_scope()`; nothing holds a session across the LLM call.
Any exception ends the turn as failed/internal_error: a turn never stays `running`.

Tests run turns inline with `monkeypatch.setattr(runner, "submit", runner.run_turn_job)`.
"""

import logging
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sqlalchemy import func, select

import src.agent as agent
from src.agent.interface import (
    EVENT_TEXT_DELTA,
    EVENT_THINKING_DELTA,
    StoredMessage,
    TurnContext,
    TurnResult,
    Usage,
)
from src.audit.service import record
from src.auth.deps import CurrentUser
from src.chat import service as chat_service
from src.chat.models import FINAL_TURN_STATUSES, ChatMessage, ChatTurn, LlmUsage
from src.common.time import utcnow
from src.config import get_settings
from src.db.session import session_scope

log = logging.getLogger(__name__)

FLUSH_INTERVAL = 0.1  # seconds: text/thinking deltas are batched into ~100 ms chunks
_DELTA_TYPES = (EVENT_TEXT_DELTA, EVENT_THINKING_DELTA)
_AGENT_STATUSES = frozenset(FINAL_TURN_STATUSES) | {"awaiting_input"}

_executor: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()


# --- executor --------------------------------------------------------------------------------

def start() -> None:
    global _executor
    with _executor_lock:
        if _executor is None:
            workers = max(1, get_settings().chat_turn_workers)
            _executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="chat-turn")


def stop() -> None:
    global _executor
    with _executor_lock:
        ex, _executor = _executor, None
    if ex is not None:
        ex.shutdown(wait=False, cancel_futures=True)


def submit(turn_id: uuid.UUID, user: CurrentUser) -> None:
    """Run a committed, queued turn in the background. Tests monkeypatch this to run inline."""
    start()
    assert _executor is not None
    _executor.submit(run_turn_job, turn_id, user)


# --- TurnIO ----------------------------------------------------------------------------------

class DbTurnIO:
    """chat-api's TurnIO: thread-safe; every call commits its own short transaction."""

    def __init__(
        self,
        session_id: uuid.UUID,
        turn_id: uuid.UUID,
        person_id: uuid.UUID,
        *,
        flush_interval: float = FLUSH_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.session_id = session_id
        self.turn_id = turn_id
        self.person_id = person_id
        self._flush_interval = flush_interval
        self._clock = clock
        self._lock = threading.RLock()
        self._buf_type: str | None = None
        self._buf: list[str] = []
        self._buf_started = 0.0

    # -- events --
    def _write_event(self, type: str, data: dict[str, Any]) -> None:
        with session_scope() as db:
            chat = chat_service.lock_session(db, self.session_id)
            if chat is None:
                return
            chat_service.append_event(db, chat, self.turn_id, type, data)

    def _flush_locked(self) -> None:
        if self._buf_type is None:
            return
        type, text = self._buf_type, "".join(self._buf)
        self._buf_type, self._buf = None, []
        if text:
            self._write_event(type, {"text": text})

    def flush(self) -> None:
        with self._lock:
            self._flush_locked()

    def emit(self, type: str, data: dict[str, Any]) -> None:
        data = {k: v for k, v in (data or {}).items() if k != "turn_id"}
        with self._lock:
            if type in _DELTA_TYPES:
                if self._buf_type is not None and self._buf_type != type:
                    self._flush_locked()
                if self._buf_type is None:
                    self._buf_type = type
                    self._buf_started = self._clock()
                self._buf.append(str(data.get("text", "")))
                if self._clock() - self._buf_started >= self._flush_interval:
                    self._flush_locked()
                return
            self._flush_locked()  # keep order: buffered text goes before any other event
            self._write_event(type, data)

    # -- messages --
    def append_message(self, message: StoredMessage) -> None:
        with self._lock:
            self._flush_locked()
            with session_scope() as db:
                chat = chat_service.lock_session(db, self.session_id)
                if chat is None:
                    return
                now = utcnow()
                seq = chat_service.next_message_seq(chat)
                db.add(ChatMessage(session_id=chat.id, seq=seq, turn_id=self.turn_id,
                                   role=message.role, content=list(message.content),
                                   provider_payload=message.provider_payload, created_at=now))
                chat.last_message_at = now
                chat.activity_at = now

    # -- usage --
    def record_usage(self, provider: str, model: str, usage: Usage) -> None:
        with session_scope() as db:
            db.add(LlmUsage(
                person_id=self.person_id, session_id=self.session_id, turn_id=self.turn_id,
                provider=provider, model=model,
                input_tokens=usage.input_tokens or 0, output_tokens=usage.output_tokens or 0,
                cache_read_tokens=usage.cache_read_tokens or 0,
                cache_write_tokens=usage.cache_write_tokens or 0,
            ))

    # -- cancellation --
    def cancelled(self) -> bool:
        with session_scope() as db:
            return bool(db.scalar(
                select(ChatTurn.cancel_requested).where(ChatTurn.id == self.turn_id)
            ))


# --- the turn job ----------------------------------------------------------------------------

def _load_history(session_id: uuid.UUID) -> list[StoredMessage]:
    with session_scope() as db:
        rows = db.scalars(
            select(ChatMessage).where(ChatMessage.session_id == session_id)
            .order_by(ChatMessage.seq)
        )
        return [StoredMessage(role=m.role, content=list(m.content or []),
                              provider_payload=m.provider_payload) for m in rows]


def _usage_totals(db: Any, turn_id: uuid.UUID, fallback: Usage) -> Usage:
    row = db.execute(
        select(func.count(), func.coalesce(func.sum(LlmUsage.input_tokens), 0),
               func.coalesce(func.sum(LlmUsage.output_tokens), 0),
               func.coalesce(func.sum(LlmUsage.cache_read_tokens), 0),
               func.coalesce(func.sum(LlmUsage.cache_write_tokens), 0))
        .where(LlmUsage.turn_id == turn_id)
    ).one()
    if not row[0]:
        return fallback
    return Usage(input_tokens=int(row[1]), output_tokens=int(row[2]),
                 cache_read_tokens=int(row[3]), cache_write_tokens=int(row[4]))


def finish_turn(
    turn_id: uuid.UUID,
    result: TurnResult,
    *,
    actor: CurrentUser | None = None,
) -> None:
    """Write the final status, usage totals and the turn_finished event in one transaction."""
    with session_scope() as db:
        turn = db.get(ChatTurn, turn_id)
        if turn is None:
            return
        chat = chat_service.lock_session(db, turn.session_id)
        db.refresh(turn)
        if chat is None or turn.status not in ("queued", "running"):
            return  # already final (e.g. crash recovery raced us)
        usage = _usage_totals(db, turn_id, result.usage or Usage())
        turn.status = result.status
        turn.error_code = result.error_code
        turn.error_message = result.error_message
        turn.input_tokens = usage.input_tokens
        turn.output_tokens = usage.output_tokens
        turn.cache_read_tokens = usage.cache_read_tokens
        turn.cache_write_tokens = usage.cache_write_tokens
        turn.finished_at = utcnow()
        data: dict[str, Any] = {"status": result.status}
        if result.error_code:
            data["error_code"] = result.error_code
        if result.error_message:
            data["error_message"] = result.error_message
        data["usage"] = {"input_tokens": usage.input_tokens,
                         "output_tokens": usage.output_tokens}
        chat_service.append_event(db, chat, turn_id, "turn_finished", data)
        if result.status == "failed":
            if actor is not None:
                record(db, actor=actor, action="chat.turn_failed", target_type="chat_turn",
                       target_id=str(turn_id), details={"error_code": result.error_code})
            else:
                record(db, action="chat.turn_failed", actor_type="system",
                       actor_person_id=turn.person_id, target_type="chat_turn",
                       target_id=str(turn_id), details={"error_code": result.error_code})


def _internal_error(message: str) -> TurnResult:
    return TurnResult(status="failed", error_code="internal_error", error_message=message)


def run_turn_job(turn_id: uuid.UUID, user: CurrentUser) -> None:
    """Execute one queued turn. Never raises."""
    io: DbTurnIO | None = None
    try:
        with session_scope() as db:
            turn = db.get(ChatTurn, turn_id)
            if turn is None:
                return
            chat = chat_service.lock_session(db, turn.session_id)
            db.refresh(turn)
            if chat is None or turn.status != "queued":
                return
            turn.status = "running"
            turn.started_at = utcnow()
            chat_service.append_event(db, chat, turn_id, "turn_started", {})
            cancel_first = turn.cancel_requested
            ctx = TurnContext(user=user, session_id=chat.id, turn_id=turn_id,
                              provider=chat.provider, model=chat.model,
                              tool_names=tuple(chat.tool_names or ()))
        if cancel_first:
            finish_turn(turn_id, TurnResult(status="cancelled"), actor=user)
            return

        io = DbTurnIO(ctx.session_id, turn_id, user.id)
        history = _load_history(ctx.session_id)
        try:
            result = agent.run_turn(ctx, history, io)
        except Exception:  # the agent must not raise, but a turn never stays running
            log.exception("chat turn %s: run_turn raised", turn_id)
            result = _internal_error("The agent failed unexpectedly")
        if not isinstance(result, TurnResult) or result.status not in _AGENT_STATUSES:
            log.error("chat turn %s: invalid TurnResult %r", turn_id, result)
            result = _internal_error("The agent returned an invalid result")
        io.flush()
        finish_turn(turn_id, result, actor=user)
    except Exception:
        log.exception("chat turn %s failed", turn_id)
        _force_fail(turn_id, user)


def _force_fail(turn_id: uuid.UUID, user: CurrentUser | None) -> None:
    try:
        finish_turn(turn_id, _internal_error("The turn failed unexpectedly"), actor=user)
    except Exception:
        log.exception("chat turn %s: could not record the failure", turn_id)


# --- crash recovery --------------------------------------------------------------------------

def recover_interrupted_turns() -> int:
    """Startup: turns left queued/running by a previous process can never finish -> failed."""
    with session_scope() as db:
        ids = list(db.scalars(
            select(ChatTurn.id).where(ChatTurn.status.in_(("queued", "running")))
        ))
    for turn_id in ids:
        finish_turn(turn_id, _internal_error("server restarted"))
    if ids:
        log.warning("chat: marked %d interrupted turn(s) as failed", len(ids))
    return len(ids)

