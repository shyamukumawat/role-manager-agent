"""IAM snapshot: a rebuildable cache of each account's IAM state.

All rows of an account are replaced atomically by each successful snapshot. Other modules
should reference snapshot data by ARN, never by these row ids.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base, TimestampMixin, UUIDPkMixin
from src.db.types import JSONType

RUN_STATUSES = ("running", "success", "failed")
RUN_TRIGGERS = ("schedule", "manual", "post_change")
PRINCIPAL_TYPES = ("user", "role", "group")
POLICY_TYPES = ("aws_managed", "customer_managed", "inline")
TRUSTED_TYPES = ("principal", "account", "service", "federated", "wildcard")

def _account_fk() -> ForeignKey:
    return ForeignKey("accounts.id", ondelete="CASCADE")


def _principal_fk() -> ForeignKey:
    return ForeignKey("iam_principals.id", ondelete="CASCADE")


class SnapshotRun(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "snapshot_runs"
    __table_args__ = (
        CheckConstraint(f"status IN {RUN_STATUSES}", name="status"),
        CheckConstraint(f"trigger_type IN {RUN_TRIGGERS}", name="trigger_type"),
    )

    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, _account_fk(), index=True)
    trigger_type: Mapped[str] = mapped_column(String(16), default="schedule")
    status: Mapped[str] = mapped_column(String(16), default="running")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stats: Mapped[dict] = mapped_column(JSONType, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class IamPrincipal(UUIDPkMixin, Base):
    __tablename__ = "iam_principals"
    __table_args__ = (
        UniqueConstraint("account_id", "arn", name="uq_iam_principals_account_arn"),
        CheckConstraint(f"principal_type IN {PRINCIPAL_TYPES}", name="principal_type"),
        Index("ix_iam_principals_arn", "arn"),
    )

    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, _account_fk(), index=True)
    snapshot_run_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("snapshot_runs.id"))
    principal_type: Mapped[str] = mapped_column(String(8))
    arn: Mapped[str] = mapped_column(String(2048))
    unique_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    name: Mapped[str] = mapped_column(String(128))
    path: Mapped[str] = mapped_column(String(512), default="/")
    tags: Mapped[dict] = mapped_column(JSONType, default=dict)
    permission_boundary_arn: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    trust_policy: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    is_service_linked: Mapped[bool] = mapped_column(Boolean, default=False)
    aws_created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class IamPolicy(UUIDPkMixin, Base):
    """Managed (AWS or customer) or inline policy. AWS-managed ones are stored per account,
    without a document (their content is public and identical everywhere)."""

    __tablename__ = "iam_policies"
    __table_args__ = (CheckConstraint(f"policy_type IN {POLICY_TYPES}", name="policy_type"),)

    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, _account_fk(), index=True)
    snapshot_run_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("snapshot_runs.id"))
    arn: Mapped[str | None] = mapped_column(String(2048), nullable=True)  # null for inline
    name: Mapped[str] = mapped_column(String(128))
    policy_type: Mapped[str] = mapped_column(String(16))
    owner_principal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, _principal_fk(), nullable=True
    )
    default_version_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    document: Mapped[dict | None] = mapped_column(JSONType, nullable=True)


class IamAttachment(Base):
    """Managed policy attached to a user, group or role."""

    __tablename__ = "iam_attachments"

    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, _principal_fk(), primary_key=True)
    policy_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("iam_policies.id", ondelete="CASCADE"), primary_key=True
    )


class IamGroupMember(Base):
    __tablename__ = "iam_group_members"

    group_principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, _principal_fk(), primary_key=True)
    member_principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, _principal_fk(), primary_key=True)


class IamTrust(UUIDPkMixin, Base):
    """Who can assume a role (parsed from its trust policy)."""

    __tablename__ = "iam_trusts"
    __table_args__ = (CheckConstraint(f"trusted_type IN {TRUSTED_TYPES}", name="trusted_type"),)

    role_principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, _principal_fk(), index=True)
    trusted_type: Mapped[str] = mapped_column(String(16))
    trusted_value: Mapped[str] = mapped_column(String(2048))
    # Set when the trusted principal is a known (snapshotted) principal; not a FK on purpose,
    # since the other account's snapshot is replaced independently.
    resolved_principal_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    conditions: Mapped[dict] = mapped_column(JSONType, default=dict)


class IamAccessKey(UUIDPkMixin, Base):
    """Access key METADATA only. A secret is never stored."""

    __tablename__ = "iam_access_keys"

    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, _account_fk(), index=True)
    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, _principal_fk(), index=True)
    access_key_id: Mapped[str] = mapped_column(String(128), index=True)
    status: Mapped[str] = mapped_column(String(16))
    aws_created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_service: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_used_region: Mapped[str | None] = mapped_column(String(32), nullable=True)
