"""People business logic: CRUD, role-assignment rank rule, last-super-admin guard."""

import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.audit.service import record
from src.auth import service as auth_service
from src.auth.deps import CurrentUser
from src.auth.models import AppLogin
from src.auth.passwords import generate_temporary_password, hash_password
from src.auth.service import clear_lockout, revoke_all_sessions
from src.common.capabilities import ROLE_RANK, SUPER_ADMIN
from src.common.errors import Conflict, Forbidden, NotFound, ValidationFailed
from src.common.pagination import paginate
from src.common.time import utcnow
from src.people.models import Person


def get_person(db: Session, person_id: uuid.UUID) -> Person:
    person = db.get(Person, person_id)
    if person is None:
        raise NotFound("Person not found", code="person_not_found")
    return person


def list_people(
    db: Session,
    *,
    status: str | None = None,
    role: str | None = None,
    q: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> tuple[list[Person], str | None]:
    stmt = select(Person)
    if status:
        stmt = stmt.where(Person.status == status)
    if role:
        stmt = stmt.where(Person.role == role)
    if q:
        needle = q.strip().lower()
        stmt = stmt.where(
            or_(
                func.lower(Person.email).contains(needle, autoescape=True),
                func.lower(Person.display_name).contains(needle, autoescape=True),
            )
        )
    return paginate(db, stmt, Person.id, limit, cursor)


def _check_assignable(actor: CurrentUser, role: str) -> None:
    """A caller may only assign roles below their own rank; a super_admin may assign any."""
    if actor.role == SUPER_ADMIN:
        return
    if ROLE_RANK.get(role, 0) >= ROLE_RANK.get(actor.role, 0):
        raise Forbidden(
            f"Your role '{actor.role}' cannot assign the '{role}' role",
            code="role_not_assignable",
            details={"role": role},
        )


def _counts_as_super_admin(person: Person) -> bool:
    return (
        person.role == SUPER_ADMIN
        and person.status == "active"
        and person.login is not None
        and person.login.status == "active"
    )


def _ensure_other_super_admin(db: Session, person: Person) -> None:
    others = db.scalar(
        select(func.count())
        .select_from(Person)
        .join(AppLogin, AppLogin.person_id == Person.id)
        .where(
            Person.id != person.id,
            Person.role == SUPER_ADMIN,
            Person.status == "active",
            AppLogin.status == "active",
        )
    )
    if not others:
        raise Conflict(
            "This change would leave no active super_admin with an active login",
            code="last_super_admin",
        )


def create_person(
    db: Session,
    actor: CurrentUser,
    *,
    email: str,
    display_name: str,
    role: str,
    create_login: bool = True,
) -> tuple[Person, str | None]:
    _check_assignable(actor, role)
    email = email.strip().lower()
    if db.scalars(select(Person.id).where(Person.email == email)).first() is not None:
        raise Conflict("A person with this email already exists", code="email_taken")

    person = Person(
        email=email,
        display_name=display_name.strip(),
        kind="human",
        role=role,
        status="active",
        created_by=actor.id,
    )
    db.add(person)
    try:
        db.flush()
    except IntegrityError as exc:  # lost a race with a concurrent insert of the same email
        db.rollback()
        if db.scalars(select(Person.id).where(Person.email == email)).first() is None:
            raise
        raise Conflict("A person with this email already exists", code="email_taken") from exc

    temporary_password = None
    if create_login:
        temporary_password = generate_temporary_password()
        auth_service.create_login(db, person, temporary_password, must_change_password=True)

    record(
        db,
        actor=actor,
        action="person.created",
        target_type="person",
        target_id=str(person.id),
        details={"email": email, "role": role, "create_login": create_login},
    )
    db.commit()
    return person, temporary_password


def update_person(
    db: Session,
    actor: CurrentUser,
    person_id: uuid.UUID,
    *,
    display_name: str | None = None,
    role: str | None = None,
    login_status: str | None = None,
) -> Person:
    person = get_person(db, person_id)
    login = person.login

    if role is not None and role != person.role:
        _check_assignable(actor, role)
    if login_status is not None and login is None:
        raise ValidationFailed("This person has no login", code="no_login")

    loses_super_admin = (role is not None and role != SUPER_ADMIN) or login_status == "disabled"
    if loses_super_admin and _counts_as_super_admin(person):
        _ensure_other_super_admin(db, person)

    changes: dict[str, dict] = {}
    if display_name is not None and display_name.strip() != person.display_name:
        changes["display_name"] = {"from": person.display_name, "to": display_name.strip()}
        person.display_name = display_name.strip()
    if role is not None and role != person.role:
        changes["role"] = {"from": person.role, "to": role}
        person.role = role
    sessions_revoked = 0
    if login_status is not None and login is not None:
        if login_status != login.status:
            changes["login_status"] = {"from": login.status, "to": login_status}
        if login_status == "active":
            if login.failed_attempts or login.locked_until:
                changes["lockout_cleared"] = {"from": True, "to": False}
            clear_lockout(login)
            login.status = "active"
        else:
            login.status = "disabled"
            sessions_revoked = revoke_all_sessions(db, person.id, reason="disabled")

    if changes or sessions_revoked:
        details: dict = {"changes": changes}
        if sessions_revoked:
            details["sessions_revoked"] = sessions_revoked
        record(
            db,
            actor=actor,
            action="person.updated",
            target_type="person",
            target_id=str(person.id),
            details=details,
        )
    db.commit()
    return person


def reset_password(db: Session, actor: CurrentUser, person_id: uuid.UUID) -> str:
    person = get_person(db, person_id)
    login = person.login
    if login is None:
        raise ValidationFailed("This person has no login", code="no_login")
    temporary_password = generate_temporary_password()
    login.password_hash = hash_password(temporary_password)
    login.must_change_password = True
    login.password_changed_at = utcnow()
    clear_lockout(login)
    revoked = revoke_all_sessions(db, person.id, reason="password_reset")
    record(
        db,
        actor=actor,
        action="person.password_reset",
        target_type="person",
        target_id=str(person.id),
        details={"sessions_revoked": revoked},
    )
    db.commit()
    return temporary_password


def revoke_sessions(db: Session, actor: CurrentUser, person_id: uuid.UUID) -> int:
    person = get_person(db, person_id)
    revoked = revoke_all_sessions(db, person.id, reason="admin")
    record(
        db,
        actor=actor,
        action="person.sessions_revoked",
        target_type="person",
        target_id=str(person.id),
        details={"sessions_revoked": revoked},
    )
    db.commit()
    return revoked
