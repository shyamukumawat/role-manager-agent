"""Auth dependencies: the INTERFACE every module uses to know who is calling.

    from src.auth.deps import CurrentUser, current_user, require
    from src.common import capabilities as caps

    @router.get("/things")
    def list_things(user: CurrentUser = Depends(require(caps.INVENTORY_READ))):
        ...

`current_user` is implemented by the backend-core agent (bearer JWT -> CurrentUser).
Other modules must NOT depend on its internals; tests override it with
`app.dependency_overrides[current_user] = lambda: some_current_user`.
"""

import uuid
from dataclasses import dataclass, field

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.auth.models import AuthSession
from src.auth.tokens import decode_access_token
from src.common.capabilities import capabilities_for
from src.common.errors import Forbidden, Unauthorized
from src.db.session import get_db
from src.people.models import Person


@dataclass(frozen=True)
class CurrentUser:
    id: uuid.UUID
    email: str
    display_name: str
    role: str
    capabilities: frozenset[str] = field(default_factory=frozenset)
    must_change_password: bool = False
    session_id: uuid.UUID | None = None

    def can(self, capability: str) -> bool:
        return capability in self.capabilities

    @classmethod
    def for_role(cls, role: str, *, email: str = "user@example.com", **kw) -> "CurrentUser":
        """Convenience constructor (used by tests)."""
        return cls(
            id=kw.pop("id", uuid.uuid4()),
            email=email,
            display_name=kw.pop("display_name", email.split("@")[0]),
            role=role,
            capabilities=capabilities_for(role),
            **kw,
        )


_bearer = HTTPBearer(auto_error=False)

# Endpoints still reachable while must_change_password is set.
_PASSWORD_CHANGE_EXEMPT = frozenset(
    {"/api/v1/auth/change-password", "/api/v1/auth/logout", "/api/v1/me"}
)


def current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> CurrentUser:
    """Resolve the caller from `Authorization: Bearer <access JWT>`.

    Contract:
      - missing/invalid/expired token, revoked session -> Unauthorized(code="invalid_token")
      - login disabled, person offboarded             -> Unauthorized(code="invalid_token")
      - must_change_password and the endpoint is not one of
        /auth/change-password, /auth/logout, /me  -> Forbidden(code="password_change_required")
    A temporary lockout (failed logins) does NOT end existing sessions, so an attacker
    guessing passwords can't log the real user out.
    """
    invalid = Unauthorized("Invalid or expired access token", code="invalid_token")
    if credentials is None or not credentials.credentials:
        raise invalid
    person_id, session_id = decode_access_token(credentials.credentials)

    person = db.get(Person, person_id)
    login = person.login if person else None
    if person is None or login is None or person.status != "active" or login.status != "active":
        raise invalid
    if session_id is not None:
        live = db.scalars(
            select(AuthSession.id)
            .where(
                AuthSession.person_id == person.id,
                AuthSession.family_id == session_id,
                AuthSession.revoked_at.is_(None),
            )
            .limit(1)
        ).first()
        if live is None:
            raise invalid

    if login.must_change_password and request.url.path.rstrip("/") not in _PASSWORD_CHANGE_EXEMPT:
        raise Forbidden(
            "You must change your password first (POST /api/v1/auth/change-password)",
            code="password_change_required",
        )
    return CurrentUser(
        id=person.id,
        email=person.email,
        display_name=person.display_name,
        role=person.role or "",
        capabilities=capabilities_for(person.role),
        must_change_password=login.must_change_password,
        session_id=session_id,
    )


def require(capability: str):
    """Dependency factory: the caller must have `capability`."""

    def _dep(user: CurrentUser = Depends(current_user)) -> CurrentUser:
        if not user.can(capability):
            raise Forbidden(
                f"Your role '{user.role}' lacks the '{capability}' capability",
                code="insufficient_permissions",
                details={"required": capability, "role": user.role},
            )
        return user

    return _dep
