"""Chat tables. Portable: SQLite (tests) and Postgres (prod).

`person_id` columns are plain UUIDs (no FK to people), like the audit log: chat history and usage
must survive offboarding, and the owner check is done in the service.

Per-session `seq` numbers for messages and events are allocated from counters on the session row,
which is row-locked (SELECT ... FOR UPDATE) while a counter is incremented.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from src.common.time import utcnow
from src.db.base import Base, TimestampMixin, UUIDPkMixin
from src.db.types import JSONType

SESSION_STATUSES = ("active", "archived")
MESSAGE_ROLES = ("user", "assistant", "tool", "event")
TURN_STATUSES = (
    "queued", "running", "awaiting_input", "done", "max_steps", "refused", "cancelled", "failed",
)
ACTIVE_TURN_STATUSES = ("queued", "running")  # "a turn in progress"
OPEN_TURN_STATUSES = ("queued", "running", "awaiting_input")  # shown as Session.active_turn
FINAL_TURN_STATUSES = ("done", "max_steps", "refused", "cancelled", "failed")
DEFAULT_TITLE = "New chat"


class ChatSession(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "chat_sessions"
    __table_args__ = (
        CheckConstraint(f"status IN {SESSION_STATUSES}", name="status"),
        Index("ix_chat_sessions_person_list", "person_id", "status", "activity_at"),
    )

    person_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    title: Mapped[str] = mapped_column(String(120), default=DEFAULT_TITLE)
    # True once the title was given by the caller (create/PATCH) or set from the first message.
    title_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    provider: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(128))
    tool_names: Mapped[list[str]] = mapped_column(JSONType, default=list)
    status: Mapped[str] = mapped_column(String(16), default="active")
    turn_count: Mapped[int] = mapped_column(Integer, default=0)
    last_message_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Sort key for the session list: last_message_at, or created_at before the first message.
    activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Last allocated seq numbers (see module docstring).
    message_seq: Mapped[int] = mapped_column(Integer, default=0)
    event_seq: Mapped[int] = mapped_column(Integer, default=0)


class ChatTurn(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "chat_turns"
    __table_args__ = (
        CheckConstraint(f"status IN {TURN_STATUSES}", name="status"),
        Index("ix_chat_turns_session_status", "session_id", "status"),
        Index("ix_chat_turns_person_created", "person_id", "created_at"),
        Index("ix_chat_turns_status", "status"),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("chat_sessions.id", ondelete="CASCADE")
    )
    person_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(16), default="queued")
    trigger_message_seq: Mapped[int] = mapped_column(Integer)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ChatMessage(UUIDPkMixin, Base):
    __tablename__ = "chat_messages"
    __table_args__ = (
        UniqueConstraint("session_id", "seq", name="uq_chat_messages_session_seq"),
        CheckConstraint(f"role IN {MESSAGE_ROLES}", name="role"),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("chat_sessions.id", ondelete="CASCADE")
    )
    seq: Mapped[int] = mapped_column(Integer)
    turn_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("chat_turns.id", ondelete="SET NULL"), nullable=True
    )
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    # Raw provider content (incl. thinking) for exact replay. NEVER returned by the API.
    provider_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChatEvent(UUIDPkMixin, Base):
    __tablename__ = "chat_events"
    __table_args__ = (UniqueConstraint("session_id", "seq", name="uq_chat_events_session_seq"),)

    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("chat_sessions.id", ondelete="CASCADE")
    )
    seq: Mapped[int] = mapped_column(Integer)
    turn_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    type: Mapped[str] = mapped_column(String(32))
    data: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LlmUsage(UUIDPkMixin, Base):
    __tablename__ = "llm_usage"
    __table_args__ = (Index("ix_llm_usage_person_created", "person_id", "created_at"),)

    person_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    session_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    turn_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    provider: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(128))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
