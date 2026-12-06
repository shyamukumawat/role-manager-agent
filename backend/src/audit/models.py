import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Integer, LargeBinary, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from src.common.time import utcnow
from src.db.base import Base
from src.db.types import JSONType

# SQLite only auto-increments INTEGER PRIMARY KEY, Postgres wants BIGINT.
_BigIntPk = BigInteger().with_variant(Integer(), "sqlite")


class AuditEvent(Base):
    """Append-only, hash-chained log. Never UPDATE or DELETE rows.
    actor_person_id is intentionally NOT a foreign key: history must survive people changes."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(_BigIntPk, primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    actor_type: Mapped[str] = mapped_column(String(16))  # person | system | agent
    actor_person_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    actor_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    action: Mapped[str] = mapped_column(String(64), index=True)
    target_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    details: Mapped[dict] = mapped_column(JSONType, default=dict)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prev_hash: Mapped[bytes | None] = mapped_column(LargeBinary(32), nullable=True)
    hash: Mapped[bytes] = mapped_column(LargeBinary(32))
