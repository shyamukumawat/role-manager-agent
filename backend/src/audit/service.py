"""Audit log with a hash chain.

Every event stores sha256(prev_hash || canonical_json(event)). Editing or deleting an old row
breaks the chain, which `verify_chain` detects.

Usage from any service (same transaction as the change it records):

    from src.audit.service import record
    record(db, actor=user, action="person.created", target_type="person",
           target_id=str(person.id), details={"role": "admin"})
    db.commit()
"""

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from src.audit.models import AuditEvent
from src.auth.deps import CurrentUser
from src.common.time import as_utc, utcnow

_SENSITIVE_KEYS = {"password", "secret", "secret_access_key", "token", "refresh_token",
                   "access_token", "temporary_password", "new_password", "current_password"}


def _scrub(details: dict[str, Any]) -> dict[str, Any]:
    """Defense in depth: never let secrets into the audit log."""
    clean: dict[str, Any] = {}
    for key, value in details.items():
        if key.lower() in _SENSITIVE_KEYS:
            clean[key] = "[REDACTED]"
        elif isinstance(value, dict):
            clean[key] = _scrub(value)
        else:
            clean[key] = value
    return clean


def _canonical(event: AuditEvent) -> bytes:
    occurred = as_utc(event.occurred_at)
    payload = {
        "occurred_at": occurred.isoformat() if isinstance(occurred, datetime) else None,
        "actor_type": event.actor_type,
        "actor_person_id": str(event.actor_person_id) if event.actor_person_id else None,
        "actor_email": event.actor_email,
        "action": event.action,
        "target_type": event.target_type,
        "target_id": event.target_id,
        "details": event.details,
        "ip": event.ip,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()


def _compute_hash(prev_hash: bytes | None, event: AuditEvent) -> bytes:
    return hashlib.sha256((prev_hash or b"") + _canonical(event)).digest()


def record(
    db: Session,
    *,
    action: str,
    actor: CurrentUser | None = None,
    actor_type: str | None = None,
    actor_person_id: uuid.UUID | None = None,
    actor_email: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    details: dict[str, Any] | None = None,
    ip: str | None = None,
) -> AuditEvent:
    """Append an audit event. Does NOT commit: it rides on the caller's transaction."""
    if db.get_bind().dialect.name == "postgresql":
        # Serialize chain writers so two transactions never share the same prev_hash.
        db.execute(text("SELECT pg_advisory_xact_lock(7262001)"))
    last = db.scalars(select(AuditEvent).order_by(AuditEvent.id.desc()).limit(1)).first()
    event = AuditEvent(
        occurred_at=utcnow().replace(microsecond=0),
        actor_type=actor_type or ("person" if (actor or actor_person_id) else "system"),
        actor_person_id=actor.id if actor else actor_person_id,
        actor_email=actor.email if actor else actor_email,
        action=action,
        target_type=target_type,
        target_id=target_id,
        details=_scrub(details or {}),
        ip=ip,
        prev_hash=last.hash if last else None,
    )
    event.hash = _compute_hash(event.prev_hash, event)
    db.add(event)
    db.flush()
    return event


def verify_chain(db: Session) -> tuple[bool, int, int | None]:
    """Returns (ok, events_checked, first_broken_event_id)."""
    prev: bytes | None = None
    checked = 0
    for event in db.scalars(select(AuditEvent).order_by(AuditEvent.id)):
        checked += 1
        if event.prev_hash != prev or _compute_hash(prev, event) != event.hash:
            return False, checked, event.id
        prev = event.hash
    return True, checked, None
