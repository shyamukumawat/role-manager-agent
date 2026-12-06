import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from src.auth.deps import CurrentUser, require
from src.common import capabilities as caps
from src.connections import service
from src.connections.schemas import (
    AccessKeyCredentials,
    ConnectionCreate,
    ConnectionCreated,
    ConnectionList,
    ConnectionOut,
    ConnectionPatch,
    JobAccepted,
)
from src.db.session import get_db
from src.inventory import jobs as _inventory_jobs  # noqa: F401 - registers job handlers

router = APIRouter(prefix="/connections", tags=["connections"])


@router.get("", response_model=ConnectionList)
def list_connections(
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = None,
    _: CurrentUser = Depends(require(caps.INVENTORY_READ)),
    db: Session = Depends(get_db),
) -> ConnectionList:
    rows, next_cursor = service.list_connections(db, limit, cursor)
    return ConnectionList(items=[service.to_out(db, c) for c in rows], next_cursor=next_cursor)


@router.post("", response_model=ConnectionCreated, status_code=status.HTTP_201_CREATED)
def create_connection(
    body: ConnectionCreate,
    user: CurrentUser = Depends(require(caps.CONNECTION_MANAGE)),
    db: Session = Depends(get_db),
) -> ConnectionCreated:
    conn, job_id = service.create_connection(db, user, body)
    return ConnectionCreated(connection=service.to_out(db, conn), discovery_job_id=job_id)


@router.get("/{connection_id}", response_model=ConnectionOut)
def get_connection(
    connection_id: uuid.UUID,
    _: CurrentUser = Depends(require(caps.INVENTORY_READ)),
    db: Session = Depends(get_db),
) -> ConnectionOut:
    return service.to_out(db, service.get_connection(db, connection_id))


@router.patch("/{connection_id}", response_model=ConnectionOut)
def update_connection(
    connection_id: uuid.UUID,
    body: ConnectionPatch,
    user: CurrentUser = Depends(require(caps.CONNECTION_MANAGE)),
    db: Session = Depends(get_db),
) -> ConnectionOut:
    return service.to_out(db, service.update_connection(db, user, connection_id, body))


@router.post("/{connection_id}/verify", response_model=ConnectionOut)
def verify_connection(
    connection_id: uuid.UUID,
    user: CurrentUser = Depends(require(caps.CONNECTION_MANAGE)),
    db: Session = Depends(get_db),
) -> ConnectionOut:
    return service.to_out(db, service.verify_connection(db, user, connection_id))


@router.post("/{connection_id}/rotate-credentials", response_model=ConnectionOut)
def rotate_credentials(
    connection_id: uuid.UUID,
    body: AccessKeyCredentials,
    user: CurrentUser = Depends(require(caps.CONNECTION_MANAGE)),
    db: Session = Depends(get_db),
) -> ConnectionOut:
    return service.to_out(db, service.rotate_credentials(db, user, connection_id, body))


@router.post(
    "/{connection_id}/discover",
    response_model=JobAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
def discover(
    connection_id: uuid.UUID,
    _: CurrentUser = Depends(require(caps.CONNECTION_MANAGE)),
    db: Session = Depends(get_db),
) -> JobAccepted:
    return JobAccepted(job_id=service.request_discovery(db, connection_id))
