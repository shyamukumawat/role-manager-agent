from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.audit.models import AuditEvent
from src.audit.schemas import AuditEventOut, AuditPage, AuditVerifyOut
from src.audit.service import verify_chain
from src.auth.deps import CurrentUser, require
from src.common import capabilities as caps
from src.common.errors import BadRequest
from src.db.session import get_db

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("", response_model=AuditPage)
def list_events(
    action: str | None = None,
    actor_id: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = None,
    user: CurrentUser = Depends(require(caps.AUDIT_READ)),
    db: Session = Depends(get_db),
) -> AuditPage:
    """Newest first. Admins see only their own events; audit.read_all sees everything.
    Cursor is the id of the last event of the previous page (events have integer ids)."""
    stmt = select(AuditEvent)
    if not user.can(caps.AUDIT_READ_ALL):
        stmt = stmt.where(AuditEvent.actor_person_id == user.id)
    elif actor_id:
        stmt = stmt.where(AuditEvent.actor_person_id == actor_id)
    if action:
        stmt = stmt.where(AuditEvent.action == action)
    if cursor:
        try:
            stmt = stmt.where(AuditEvent.id < int(cursor))
        except ValueError as exc:
            raise BadRequest("Invalid cursor", code="invalid_cursor") from exc
    rows = list(db.scalars(stmt.order_by(AuditEvent.id.desc()).limit(limit + 1)))
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = str(rows[-1].id)
    return AuditPage(items=[AuditEventOut.model_validate(r) for r in rows], next_cursor=next_cursor)


@router.get("/verify", response_model=AuditVerifyOut)
def verify(
    _: CurrentUser = Depends(require(caps.AUDIT_READ_ALL)), db: Session = Depends(get_db)
) -> AuditVerifyOut:
    ok, checked, broken = verify_chain(db)
    return AuditVerifyOut(ok=ok, checked=checked, broken_at_id=broken)
