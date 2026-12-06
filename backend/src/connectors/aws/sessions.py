"""boto3 session factory.

    broker = broker_session(keys, region)                       # the stored access key
    s = assume(connection, "222222222222", role="read", source_identity=user.email)
    iam = client(s, "iam")

Every client honours `settings.aws_endpoint_url` (moto server) and the region.
Assumed-role sessions are cached per (connection, account, role, identity) until near expiry.
"""

import re
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from src.common.time import as_utc, utcnow
from src.config import get_settings
from src.connections.models import Connection
from src.connectors.aws.credentials import AwsKeys, load_keys

SYSTEM_IDENTITY = "rolemgr-system"
RoleKind = Literal["read", "write"]

_REFRESH_MARGIN = timedelta(minutes=5)
_INVALID_CHARS = re.compile(r"[^\w+=,.@-]")
_BOTO_CONFIG = Config(retries={"max_attempts": 3, "mode": "standard"}, connect_timeout=10)


class AwsCallError(Exception):
    """An AWS call failed. `code` is the AWS error code (or the botocore exception name)."""

    def __init__(self, code: str, message: str, *, role_arn: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.role_arn = role_arn


def aws_error(exc: Exception, role_arn: str | None = None) -> AwsCallError:
    if isinstance(exc, ClientError):
        err = exc.response.get("Error", {})
        return AwsCallError(
            err.get("Code") or "ClientError", err.get("Message") or str(exc), role_arn=role_arn
        )
    return AwsCallError(type(exc).__name__, str(exc), role_arn=role_arn)


AWS_ERRORS = (ClientError, BotoCoreError)


def sanitize_identity(value: str) -> str:
    """Make a string valid as SourceIdentity / RoleSessionName: [\\w+=,.@-], 2..64 chars."""
    cleaned = _INVALID_CHARS.sub("-", value or "")[:64]
    if len(cleaned) < 2:
        cleaned = (cleaned + "--")[:2] if cleaned else SYSTEM_IDENTITY
    return cleaned


def role_arn(account_id: str, role_name: str) -> str:
    return f"arn:aws:iam::{account_id}:role/{role_name}"


def broker_session(keys: AwsKeys, region: str | None = None) -> boto3.Session:
    return boto3.Session(
        aws_access_key_id=keys.access_key_id,
        aws_secret_access_key=keys.secret_access_key,
        region_name=region or get_settings().aws_region,
    )


def client(session: boto3.Session, service: str, region: str | None = None) -> Any:
    settings = get_settings()
    return session.client(
        service,
        region_name=region or session.region_name or settings.aws_region,
        endpoint_url=settings.aws_endpoint_url or None,
        config=_BOTO_CONFIG,
    )


def caller_identity(session: boto3.Session) -> dict[str, str]:
    """sts:GetCallerIdentity. Raises AwsCallError."""
    try:
        out = client(session, "sts").get_caller_identity()
    except AWS_ERRORS as exc:
        raise aws_error(exc) from exc
    return {"account": out["Account"], "arn": out["Arn"], "user_id": out["UserId"]}


def assume_role_session(
    base: boto3.Session, arn: str, source_identity: str, region: str | None = None
) -> tuple[boto3.Session, datetime]:
    """sts:AssumeRole with SourceIdentity. Returns (session, expiration). Raises AwsCallError."""
    identity = sanitize_identity(source_identity)
    try:
        out = client(base, "sts").assume_role(
            RoleArn=arn,
            RoleSessionName=sanitize_identity(f"rolemgr-{identity}"),
            SourceIdentity=identity,
            DurationSeconds=get_settings().assume_role_session_seconds,
        )
    except AWS_ERRORS as exc:
        raise aws_error(exc, role_arn=arn) from exc
    creds = out["Credentials"]
    session = boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=region or base.region_name,
    )
    expiration = creds.get("Expiration")
    if not isinstance(expiration, datetime):
        expiration = utcnow() + timedelta(seconds=get_settings().assume_role_session_seconds)
    return session, as_utc(expiration)  # type: ignore[return-value]


@dataclass
class _Cached:
    session: boto3.Session
    expires_at: datetime


_cache: dict[tuple[uuid.UUID, str, str, str], _Cached] = {}
_lock = threading.Lock()


def invalidate(connection_id: uuid.UUID | None = None) -> None:
    """Drop cached sessions (all, or one connection's), e.g. after a key rotation."""
    with _lock:
        if connection_id is None:
            _cache.clear()
            return
        for key in [k for k in _cache if k[0] == connection_id]:
            del _cache[key]


def assume(
    connection: Connection,
    account_id: str,
    role: RoleKind = "read",
    source_identity: str = SYSTEM_IDENTITY,
) -> boto3.Session:
    """A session in `account_id` as the connection's read or write role. Raises AwsCallError."""
    if role not in ("read", "write"):
        raise ValueError(f"role must be 'read' or 'write', not {role!r}")
    identity = sanitize_identity(source_identity)
    key = (connection.id, account_id, role, identity)
    now = utcnow()
    with _lock:
        cached = _cache.get(key)
        if cached and cached.expires_at - _REFRESH_MARGIN > now:
            return cached.session
    name = connection.read_role_name if role == "read" else connection.write_role_name
    base = broker_session(load_keys(connection), connection.region)
    session, expires_at = assume_role_session(
        base, role_arn(account_id, name), identity, connection.region
    )
    with _lock:
        _cache[key] = _Cached(session, expires_at)
    return session
