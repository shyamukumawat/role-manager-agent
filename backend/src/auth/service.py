"""Auth business logic: login, refresh rotation with reuse detection, logout, password changes.

Nothing here ever logs, returns (except to the token's owner) or audits a password or token.
"""

import uuid
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from src.audit.service import record
from src.auth.deps import CurrentUser
from src.auth.models import AppLogin, AuthSession
from src.auth.passwords import (
    dummy_verify,
    hash_password,
    needs_rehash,
    verify_password,
)
from src.auth.ratelimit import login_limiter
from src.auth.schemas import MeOut, TokenResponse
from src.auth.tokens import create_access_token, hash_refresh_token, new_refresh_token
from src.common.capabilities import capabilities_for
from src.common.errors import Forbidden, RateLimited, Unauthorized, ValidationFailed
from src.common.time import as_utc, utcnow
from src.config import get_settings
from src.people.models import Person
from src.people.schemas import person_fields, person_out

_INVALID_CREDENTIALS = "Invalid email or password"


def _invalid_credentials() -> Unauthorized:
    return Unauthorized(_INVALID_CREDENTIALS, code="invalid_credentials")


def _invalid_refresh() -> Unauthorized:
    return Unauthorized(
        "Refresh token is invalid, expired or revoked; log in again",
        code="invalid_refresh_token",
    )


# --- helpers used by other services -----------------------------------------------------


def create_login(
    db: Session, person: Person, password: str, *, must_change_password: bool
) -> AppLogin:
    login = AppLogin(
        person_id=person.id,
        password_hash=hash_password(password),
        status="active",
        failed_attempts=0,
        must_change_password=must_change_password,
        password_changed_at=utcnow(),
        auth_provider="password",
    )
    db.add(login)
    person.login = login
    db.flush()
    return login


def validate_new_password(password: str, *, current: str | None = None) -> None:
    min_len = get_settings().min_password_length
    if len(password) < min_len:
        raise ValidationFailed(
            f"Password must be at least {min_len} characters",
            code="weak_password",
            details={"min_length": min_len},
        )
    if current is not None and password == current:
        raise ValidationFailed(
            "The new password must differ from the current one", code="weak_password"
        )


def revoke_all_sessions(
    db: Session, person_id: uuid.UUID, *, reason: str, except_family: uuid.UUID | None = None
) -> int:
    """Revoke every live session of a person (optionally keeping one family). No commit."""
    stmt = (
        update(AuthSession)
        .where(AuthSession.person_id == person_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=utcnow(), revoked_reason=reason)
    )
    if except_family is not None:
        stmt = stmt.where(AuthSession.family_id != except_family)
    result = db.execute(stmt.execution_options(synchronize_session=False))
    return result.rowcount or 0


def clear_lockout(login: AppLogin) -> None:
    login.failed_attempts = 0
    login.locked_until = None


# --- tokens -------------------------------------------------------------------------------


def _issue(
    db: Session,
    person: Person,
    *,
    client: str,
    ip: str | None,
    user_agent: str | None,
    family_id: uuid.UUID | None = None,
) -> tuple[AuthSession, str]:
    settings = get_settings()
    raw = new_refresh_token()
    session = AuthSession(
        person_id=person.id,
        family_id=family_id or uuid.uuid4(),
        token_hash=hash_refresh_token(raw),
        client=client,
        user_agent=(user_agent or "")[:512] or None,
        ip=ip,
        expires_at=utcnow() + timedelta(days=settings.refresh_token_ttl_days),
    )
    db.add(session)
    db.flush()
    return session, raw


def _token_response(person: Person, session: AuthSession, raw_refresh: str) -> TokenResponse:
    access, expires_in = create_access_token(person.id, session.family_id)
    return TokenResponse(
        access_token=access,
        refresh_token=raw_refresh,
        expires_in=expires_in,
        must_change_password=bool(person.login and person.login.must_change_password),
        person=person_out(person),
    )


# --- endpoints ----------------------------------------------------------------------------


def login(
    db: Session,
    *,
    email: str,
    password: str,
    client: str,
    ip: str | None,
    user_agent: str | None,
) -> TokenResponse:
    settings = get_settings()
    email = email.strip().lower()
    if not login_limiter.hit(
        [f"email:{email}", f"ip:{ip or 'unknown'}"], settings.login_rate_limit_per_minute
    ):
        raise RateLimited(
            "Too many login attempts; wait a minute and try again", code="rate_limited"
        )

    person = db.scalars(select(Person).where(Person.email == email)).first()
    login_row = person.login if person else None

    def _fail(reason: str) -> Unauthorized:
        record(
            db,
            action="auth.login_failed",
            actor_type="person" if person else "system",
            actor_person_id=person.id if person else None,
            actor_email=person.email if person else None,
            target_type="person" if person else None,
            target_id=str(person.id) if person else None,
            details={"email": email, "reason": reason, "client": client},
            ip=ip,
        )
        db.commit()
        return _invalid_credentials()

    if person is None or login_row is None:
        dummy_verify(password)
        raise _fail("unknown_email" if person is None else "no_login")

    now = utcnow()
    locked_until = as_utc(login_row.locked_until)
    if locked_until is not None and locked_until > now:
        raise Forbidden(
            "Account is temporarily locked after too many failed attempts",
            code="account_locked",
            details={"locked_until": locked_until.isoformat()},
        )
    if locked_until is not None:  # an expired lock: start counting afresh
        clear_lockout(login_row)

    if not verify_password(login_row.password_hash, password):
        if login_row.status != "active" or person.status != "active":
            raise _fail("login_disabled" if login_row.status != "active" else "offboarded")
        login_row.failed_attempts += 1
        if login_row.failed_attempts >= settings.login_max_failures:
            until = now + timedelta(minutes=settings.login_lockout_minutes)
            login_row.locked_until = until
            _fail("wrong_password")
            record(
                db,
                action="auth.account_locked",
                actor_type="system",
                target_type="person",
                target_id=str(person.id),
                details={"failed_attempts": login_row.failed_attempts,
                         "locked_until": until.isoformat()},
                ip=ip,
            )
            db.commit()
            raise Forbidden(
                "Account is temporarily locked after too many failed attempts",
                code="account_locked",
                details={"locked_until": until.isoformat()},
            )
        raise _fail("wrong_password")

    if login_row.status != "active":
        raise _fail("login_disabled")
    if person.status != "active":
        raise _fail("offboarded")

    clear_lockout(login_row)
    login_row.last_login_at = now
    if login_row.password_hash and needs_rehash(login_row.password_hash):
        login_row.password_hash = hash_password(password)
    session, raw = _issue(db, person, client=client, ip=ip, user_agent=user_agent)
    record(
        db,
        action="auth.login_succeeded",
        actor_person_id=person.id,
        actor_email=person.email,
        target_type="person",
        target_id=str(person.id),
        details={"client": client, "session_id": str(session.family_id)},
        ip=ip,
    )
    db.commit()
    return _token_response(person, session, raw)


def refresh(
    db: Session, *, refresh_token: str, ip: str | None, user_agent: str | None
) -> TokenResponse:
    row = db.scalars(
        select(AuthSession)
        .where(AuthSession.token_hash == hash_refresh_token(refresh_token))
        .with_for_update()
    ).first()
    if row is None:
        raise _invalid_refresh()

    if row.replaced_by_id is not None:
        # An already-rotated token came back: assume it was stolen. Kill everything.
        revoked = revoke_all_sessions(db, row.person_id, reason="reuse_detected")
        person = db.get(Person, row.person_id)
        record(
            db,
            action="auth.refresh_reuse_detected",
            actor_type="system",
            target_type="person",
            target_id=str(row.person_id),
            details={
                "session_id": str(row.family_id),
                "sessions_revoked": revoked,
                "email": person.email if person else None,
            },
            ip=ip,
        )
        db.commit()
        raise Unauthorized(
            "This refresh token was already used; all sessions have been revoked. Log in again.",
            code="refresh_token_reused",
        )

    now = utcnow()
    if row.revoked_at is not None or as_utc(row.expires_at) <= now:
        raise _invalid_refresh()

    person = db.get(Person, row.person_id)
    if (
        person is None
        or person.status != "active"
        or person.login is None
        or person.login.status != "active"
    ):
        raise _invalid_refresh()

    new_session, raw = _issue(
        db, person, client=row.client, ip=ip, user_agent=user_agent, family_id=row.family_id
    )
    row.revoked_at = now
    row.revoked_reason = "rotated"
    row.replaced_by_id = new_session.id
    row.last_used_at = now
    db.commit()
    return _token_response(person, new_session, raw)


def logout(db: Session, user: CurrentUser, *, refresh_token: str, ip: str | None) -> None:
    row = db.scalars(
        select(AuthSession).where(AuthSession.token_hash == hash_refresh_token(refresh_token))
    ).first()
    if row is None or row.person_id != user.id or row.revoked_at is not None:
        return  # idempotent; never reveal anything about other people's tokens
    row.revoked_at = utcnow()
    row.revoked_reason = "logout"
    record(
        db,
        actor=user,
        action="auth.logout",
        target_type="person",
        target_id=str(user.id),
        details={"session_id": str(row.family_id)},
        ip=ip,
    )
    db.commit()


def change_password(
    db: Session,
    user: CurrentUser,
    *,
    current_password: str,
    new_password: str,
    ip: str | None,
) -> None:
    person = db.get(Person, user.id)
    login_row = person.login if person else None
    if login_row is None or not verify_password(login_row.password_hash, current_password):
        raise _invalid_credentials()
    validate_new_password(new_password, current=current_password)

    login_row.password_hash = hash_password(new_password)
    login_row.must_change_password = False
    login_row.password_changed_at = utcnow()
    revoked = revoke_all_sessions(
        db, user.id, reason="password_changed", except_family=user.session_id
    )
    record(
        db,
        actor=user,
        action="auth.password_changed",
        target_type="person",
        target_id=str(user.id),
        details={"other_sessions_revoked": revoked},
        ip=ip,
    )
    db.commit()


def me(db: Session, user: CurrentUser) -> MeOut:
    person = db.get(Person, user.id)
    if person is None:
        raise Unauthorized("Invalid or expired access token", code="invalid_token")
    return MeOut(**person_fields(person), capabilities=sorted(capabilities_for(person.role)))

