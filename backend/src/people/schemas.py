import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from src.common.time import as_utc, utcnow
from src.people.models import Person

RoleName = Literal["viewer", "admin", "super_admin"]


class PersonOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    display_name: str
    kind: str
    role: str | None
    status: str
    has_login: bool
    login_status: str | None
    must_change_password: bool
    last_login_at: datetime | None
    created_at: datetime
    created_by: uuid.UUID | None


def login_status_of(person: Person, now: datetime | None = None) -> str | None:
    login = person.login
    if login is None:
        return None
    if login.status != "active":
        return login.status
    locked_until = as_utc(login.locked_until)
    if locked_until is not None and locked_until > (now or utcnow()):
        return "locked"
    return "active"


def person_fields(person: Person) -> dict:
    login = person.login
    return {
        "id": person.id,
        "email": person.email,
        "display_name": person.display_name,
        "kind": person.kind,
        "role": person.role,
        "status": person.status,
        "has_login": login is not None,
        "login_status": login_status_of(person),
        "must_change_password": bool(login and login.must_change_password),
        "last_login_at": as_utc(login.last_login_at) if login else None,
        "created_at": as_utc(person.created_at),
        "created_by": person.created_by,
    }


def person_out(person: Person) -> PersonOut:
    return PersonOut(**person_fields(person))


class PersonPage(BaseModel):
    items: list[PersonOut]
    next_cursor: str | None = None


class PersonCreate(BaseModel):
    email: EmailStr
    display_name: str = Field(min_length=1, max_length=200)
    role: RoleName
    create_login: bool = True


class PersonCreated(BaseModel):
    person: PersonOut
    temporary_password: str | None


class PersonUpdate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    role: RoleName | None = None
    login_status: Literal["active", "disabled"] | None = None


class TemporaryPasswordOut(BaseModel):
    temporary_password: str
