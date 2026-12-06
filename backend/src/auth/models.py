"""Auth tables: app logins (password credentials) and refresh-token sessions."""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.db.base import Base, TimestampMixin, UUIDPkMixin

if TYPE_CHECKING:
    from src.people.models import Person


class AppLogin(TimestampMixin, Base):
    """A person's ability to log in to rolemgr. Absent for people without a login."""

    __tablename__ = "app_logins"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'disabled')", name="status"),
        CheckConstraint("auth_provider IN ('password', 'oidc')", name="auth_provider"),
    )

    person_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("people.id", ondelete="CASCADE"), primary_key=True
    )
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)  # argon2
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    failed_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    password_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    auth_provider: Mapped[str] = mapped_column(String(16), nullable=False, default="password")

    person: Mapped["Person"] = relationship("Person", back_populates="login")


class AuthSession(UUIDPkMixin, TimestampMixin, Base):
    """One row per issued refresh token. Only the sha256 of the token is stored.

    A logical session is a *family* of rows: each refresh creates a new row with the same
    `family_id`, and marks the old one revoked with `replaced_by_id` set. Presenting a row that
    has `replaced_by_id` again means the token leaked (reuse) -> every session is revoked.
    The access token's `sid` claim is the family id.
    """

    __tablename__ = "auth_sessions"
    __table_args__ = (
        CheckConstraint("client IN ('cli', 'web', 'mobile')", name="client"),
    )

    person_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("people.id", ondelete="CASCADE"), nullable=False, index=True
    )
    family_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    client: Mapped[str] = mapped_column(String(16), nullable=False, default="cli")
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # rotated | logout | password_changed | password_reset | disabled | admin | reuse_detected
    revoked_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    replaced_by_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("auth_sessions.id"), nullable=True
    )
