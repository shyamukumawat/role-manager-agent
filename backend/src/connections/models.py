import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.db.base import Base, TimestampMixin, UUIDPkMixin

CONNECTION_TYPES = ("aws_org", "aws_account")
AUTH_METHODS = ("access_key", "assume_role", "default_chain")
CONNECTION_STATUSES = ("pending", "active", "error", "disabled")


class Connection(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "connections"
    __table_args__ = (
        CheckConstraint(f"type IN {CONNECTION_TYPES}", name="type"),
        CheckConstraint(f"auth_method IN {AUTH_METHODS}", name="auth_method"),
        CheckConstraint(f"status IN {CONNECTION_STATUSES}", name="status"),
    )

    provider: Mapped[str] = mapped_column(String(16), default="aws")
    name: Mapped[str] = mapped_column(String(63), unique=True)
    type: Mapped[str] = mapped_column(String(16))
    auth_method: Mapped[str] = mapped_column(String(16), default="access_key")
    management_account_id: Mapped[str] = mapped_column(String(12))
    read_role_name: Mapped[str] = mapped_column(String(64), default="RoleManagerRead")
    write_role_name: Mapped[str] = mapped_column(String(64), default="RoleManagerWrite")
    region: Mapped[str] = mapped_column(String(32), default="us-east-1")
    status: Mapped[str] = mapped_column(String(16), default="pending")
    last_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Not a FK: people is owned by another module and history must survive person changes.
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)

    secret: Mapped["ConnectionSecret | None"] = relationship(
        back_populates="connection", uselist=False, cascade="all, delete-orphan"
    )


class ConnectionSecret(TimestampMixin, Base):
    """Envelope-encrypted credentials. Kept in a separate table so the secret is never loaded
    by accident with the connection, and the table can get stricter DB grants."""

    __tablename__ = "connection_secrets"

    connection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("connections.id", ondelete="CASCADE"), primary_key=True
    )
    access_key_id: Mapped[str] = mapped_column(String(128))
    key_hint: Mapped[str] = mapped_column(String(16))
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    nonce: Mapped[bytes] = mapped_column(LargeBinary(12))
    wrapped_data_key: Mapped[bytes] = mapped_column(LargeBinary)
    wrapped_key_nonce: Mapped[bytes] = mapped_column(LargeBinary(12))
    master_key_version: Mapped[int] = mapped_column(Integer, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    connection: Mapped[Connection] = relationship(back_populates="secret")
