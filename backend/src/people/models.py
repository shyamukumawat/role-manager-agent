"""People: everyone rolemgr knows about (humans and, later, services)."""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.db.base import Base, TimestampMixin, UUIDPkMixin

if TYPE_CHECKING:
    from src.auth.models import AppLogin

PERSON_KINDS = ("human", "service")
PERSON_STATUSES = ("active", "offboarded")


class Person(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "people"
    __table_args__ = (
        CheckConstraint("kind IN ('human', 'service')", name="kind"),
        CheckConstraint(
            "role IS NULL OR role IN ('viewer', 'admin', 'super_admin')", name="role"
        ),
        CheckConstraint("status IN ('active', 'offboarded')", name="status"),
        CheckConstraint("kind = 'service' OR role IS NOT NULL", name="human_has_role"),
    )

    # Always stored lower-cased (see people.service); unique across all people.
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="human")
    role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    owner_person_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("people.id"), nullable=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("people.id"), nullable=True
    )
    offboarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    login: Mapped["AppLogin | None"] = relationship(
        "AppLogin", uselist=False, lazy="selectin", back_populates="person"
    )


# Make sure the AppLogin mapper is registered whenever Person is used.
import src.auth.models  # noqa: E402, F401
