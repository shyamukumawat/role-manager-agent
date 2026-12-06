import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from src.auth.deps import CurrentUser, require
from src.common import capabilities as caps
from src.db.session import get_db
from src.people import service
from src.people.schemas import (
    PersonCreate,
    PersonCreated,
    PersonOut,
    PersonPage,
    PersonUpdate,
    TemporaryPasswordOut,
    person_out,
)

router = APIRouter(prefix="/people", tags=["people"])


@router.get("", response_model=PersonPage)
def list_people(
    status: Literal["active", "offboarded"] | None = None,
    role: Literal["viewer", "admin", "super_admin"] | None = None,
    q: str | None = Query(None, max_length=200),
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = None,
    _: CurrentUser = Depends(require(caps.PEOPLE_READ)),
    db: Session = Depends(get_db),
) -> PersonPage:
    rows, next_cursor = service.list_people(
        db, status=status, role=role, q=q, limit=limit, cursor=cursor
    )
    return PersonPage(items=[person_out(p) for p in rows], next_cursor=next_cursor)


@router.get("/{person_id}", response_model=PersonOut)
def get_person(
    person_id: uuid.UUID,
    _: CurrentUser = Depends(require(caps.PEOPLE_READ)),
    db: Session = Depends(get_db),
) -> PersonOut:
    return person_out(service.get_person(db, person_id))


@router.post("", status_code=201, response_model=PersonCreated)
def create_person(
    body: PersonCreate,
    user: CurrentUser = Depends(require(caps.APP_USER_MANAGE)),
    db: Session = Depends(get_db),
) -> PersonCreated:
    person, temporary_password = service.create_person(
        db,
        user,
        email=str(body.email),
        display_name=body.display_name,
        role=body.role,
        create_login=body.create_login,
    )
    return PersonCreated(person=person_out(person), temporary_password=temporary_password)


@router.patch("/{person_id}", response_model=PersonOut)
def update_person(
    person_id: uuid.UUID,
    body: PersonUpdate,
    user: CurrentUser = Depends(require(caps.APP_USER_MANAGE)),
    db: Session = Depends(get_db),
) -> PersonOut:
    person = service.update_person(
        db,
        user,
        person_id,
        display_name=body.display_name,
        role=body.role,
        login_status=body.login_status,
    )
    return person_out(person)


@router.post("/{person_id}/reset-password", response_model=TemporaryPasswordOut)
def reset_password(
    person_id: uuid.UUID,
    user: CurrentUser = Depends(require(caps.APP_USER_MANAGE)),
    db: Session = Depends(get_db),
) -> TemporaryPasswordOut:
    return TemporaryPasswordOut(temporary_password=service.reset_password(db, user, person_id))


@router.post("/{person_id}/revoke-sessions", status_code=204, response_class=Response)
def revoke_sessions(
    person_id: uuid.UUID,
    user: CurrentUser = Depends(require(caps.APP_USER_MANAGE)),
    db: Session = Depends(get_db),
) -> Response:
    service.revoke_sessions(db, user, person_id)
    return Response(status_code=204)
