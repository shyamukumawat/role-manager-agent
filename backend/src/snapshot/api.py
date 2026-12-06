import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from src.auth.deps import CurrentUser, require
from src.common import capabilities as caps
from src.db.session import get_db
from src.inventory.service import get_account
from src.snapshot import jobs as _snapshot_jobs  # noqa: F401 - registers job handlers
from src.snapshot import service
from src.snapshot.schemas import PrincipalList

router = APIRouter(prefix="/accounts", tags=["accounts"])


@router.get("/{account_id}/principals", response_model=PrincipalList)
def list_principals(
    account_id: uuid.UUID,
    type: Literal["user", "role", "group"] | None = None,  # noqa: A002 - contract name
    q: str | None = Query(None, max_length=128),
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = None,
    _: CurrentUser = Depends(require(caps.INVENTORY_READ)),
    db: Session = Depends(get_db),
) -> PrincipalList:
    account = get_account(db, account_id)
    items, next_cursor = service.list_principals(
        db, account, principal_type=type, q=q, limit=limit, cursor=cursor
    )
    return PrincipalList(items=items, next_cursor=next_cursor)
