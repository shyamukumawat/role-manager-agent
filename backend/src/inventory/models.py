import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.connections.models import Connection
from src.db.base import Base, TimestampMixin, UUIDPkMixin
from src.db.types import JSONType

RISK_LEVELS = ("low", "medium", "high", "critical")
MATCH_TYPES = ("tag", "ou_path", "name_regex", "account_id")
ENVIRONMENT_SOURCES = ("rule", "manual", "unclassified")
ACCOUNT_STATUSES = ("active", "suspended", "closed", "unreachable")


class Environment(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "environments"
    __table_args__ = (CheckConstraint(f"risk_level IN {RISK_LEVELS}", name="risk_level"),)

    name: Mapped[str] = mapped_column(String(32), unique=True)
    risk_level: Mapped[str] = mapped_column(String(16))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)


class EnvironmentRule(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "environment_rules"
    __table_args__ = (CheckConstraint(f"match_type IN {MATCH_TYPES}", name="match_type"),)

    priority: Mapped[int] = mapped_column(Integer, unique=True)
    match_type: Mapped[str] = mapped_column(String(16))
    match_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    match_value: Mapped[str] = mapped_column(String(512))
    environment_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("environments.id"))

    environment: Mapped[Environment] = relationship(lazy="joined")


class Account(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "accounts"
    __table_args__ = (
        UniqueConstraint("connection_id", "external_id", name="uq_accounts_connection_external"),
        CheckConstraint(f"environment_source IN {ENVIRONMENT_SOURCES}", name="environment_source"),
        CheckConstraint(f"status IN {ACCOUNT_STATUSES}", name="status"),
    )

    connection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("connections.id"), index=True
    )
    external_id: Mapped[str] = mapped_column(String(12))
    name: Mapped[str] = mapped_column(String(128))
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    ou_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    tags: Mapped[dict] = mapped_column(JSONType, default=dict)
    environment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("environments.id"), nullable=True, index=True
    )
    environment_source: Mapped[str] = mapped_column(String(16), default="unclassified")
    is_management: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(16), default="active")
    last_discovered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_snapshot_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    connection: Mapped[Connection] = relationship(lazy="joined")
    environment: Mapped[Environment | None] = relationship(lazy="joined")
