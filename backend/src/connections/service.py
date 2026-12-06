"""Connections (3P registrations): create / list / get / patch / verify / rotate / discover.

The secret is encrypted here (`crypto.encrypt_secret`) and decrypted only by the AWS connector.
It never appears in a response, a log line, an audit event or a job payload.
"""

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.audit.service import record
from src.auth.deps import CurrentUser
from src.common.errors import AppError, Conflict, NotFound, ValidationFailed
from src.common.ids import uuid7
from src.common.pagination import paginate
from src.common.time import utcnow
from src.connections.crypto import encrypt_secret, key_hint
from src.connections.models import Connection, ConnectionSecret
from src.connections.schemas import (
    AccessKeyCredentials,
    ConnectionCreate,
    ConnectionOut,
    ConnectionPatch,
)
from src.connectors.aws import sessions
from src.connectors.aws.credentials import AwsKeys, SecretDecryptionError, load_keys
from src.connectors.aws.validation import validate_credentials
from src.jobs.service import enqueue

DISCOVER_JOB = "inventory.discover"


def to_out(db: Session, conn: Connection) -> ConnectionOut:
    from src.inventory.models import Account  # local: inventory imports this module's models

    count = db.scalar(
        select(func.count(Account.id)).where(
            Account.connection_id == conn.id, Account.status != "closed"
        )
    )
    return ConnectionOut(
        id=conn.id, provider=conn.provider, name=conn.name, type=conn.type,
        auth_method=conn.auth_method, management_account_id=conn.management_account_id,
        read_role_name=conn.read_role_name, write_role_name=conn.write_role_name,
        region=conn.region, status=conn.status, last_verified_at=conn.last_verified_at,
        last_error=conn.last_error, key_hint=conn.secret.key_hint if conn.secret else None,
        account_count=count or 0, created_at=conn.created_at, created_by=conn.created_by,
    )


def get_connection(db: Session, connection_id: uuid.UUID) -> Connection:
    conn = db.get(Connection, connection_id)
    if conn is None:
        raise NotFound("Connection not found", code="connection_not_found")
    return conn


def list_connections(
    db: Session, limit: int | None, cursor: str | None
) -> tuple[list[Connection], str | None]:
    return paginate(db, select(Connection), Connection.id, limit, cursor)


def _store_secret(
    conn: Connection, creds: AccessKeyCredentials, actor: CurrentUser
) -> ConnectionSecret:
    enc = encrypt_secret(creds.secret_access_key, str(conn.id).encode())
    secret = conn.secret or ConnectionSecret(connection_id=conn.id, created_by=actor.id)
    secret.access_key_id = creds.access_key_id
    secret.key_hint = key_hint(creds.access_key_id)
    secret.ciphertext = enc.ciphertext
    secret.nonce = enc.nonce
    secret.wrapped_data_key = enc.wrapped_data_key
    secret.wrapped_key_nonce = enc.wrapped_key_nonce
    secret.master_key_version = enc.master_key_version
    conn.secret = secret
    return secret


def _validate(
    keys: AwsKeys, conn_type: str, read_role_name: str, region: str, actor_email: str,
    expected_account_id: str | None = None,
) -> str:
    return validate_credentials(
        keys,
        connection_type=conn_type,
        read_role_name=read_role_name,
        region=region,
        source_identity=actor_email,
        expected_account_id=expected_account_id,
    )


def create_connection(
    db: Session, actor: CurrentUser, body: ConnectionCreate
) -> tuple[Connection, uuid.UUID]:
    if body.auth_method != "access_key":
        raise ValidationFailed(
            f"auth_method '{body.auth_method}' is not supported yet; use 'access_key'",
            code="auth_method_not_supported",
            details={"supported": ["access_key"]},
        )
    if body.credentials is None:
        raise ValidationFailed(
            "credentials are required for auth_method 'access_key'",
            details={"errors": [{"loc": ["body", "credentials"], "msg": "Field required",
                                 "type": "missing"}]},
        )
    if db.scalar(select(Connection.id).where(Connection.name == body.name)) is not None:
        raise Conflict(f"A connection named '{body.name}' already exists",
                       code="connection_name_taken")

    keys = AwsKeys(body.credentials.access_key_id, body.credentials.secret_access_key)
    account_id = _validate(keys, body.type, body.read_role_name, body.region, actor.email)

    now = utcnow()
    conn = Connection(
        id=uuid7(), provider=body.provider, name=body.name, type=body.type,
        auth_method=body.auth_method, management_account_id=account_id,
        read_role_name=body.read_role_name, write_role_name=body.write_role_name,
        region=body.region, status="active", last_verified_at=now, created_by=actor.id,
    )
    db.add(conn)
    secret = _store_secret(conn, body.credentials, actor)
    db.flush()
    job = enqueue(db, DISCOVER_JOB, {"connection_id": str(conn.id)})
    record(
        db, actor=actor, action="connection.created", target_type="connection",
        target_id=str(conn.id),
        details={"name": conn.name, "type": conn.type, "auth_method": conn.auth_method,
                 "management_account_id": account_id, "key_hint": secret.key_hint,
                 "region": conn.region, "read_role_name": conn.read_role_name,
                 "write_role_name": conn.write_role_name},
    )
    db.commit()
    return conn, job.id


def update_connection(
    db: Session, actor: CurrentUser, connection_id: uuid.UUID, body: ConnectionPatch
) -> Connection:
    conn = get_connection(db, connection_id)
    changes: dict[str, dict[str, str]] = {}
    for field in ("status", "read_role_name", "write_role_name"):
        value = getattr(body, field)
        if value is not None and value != getattr(conn, field):
            changes[field] = {"from": getattr(conn, field), "to": value}
            setattr(conn, field, value)
    if changes:
        if "status" in changes and conn.status == "active":
            conn.last_error = None
        sessions.invalidate(conn.id)
        record(db, actor=actor, action="connection.updated", target_type="connection",
               target_id=str(conn.id), details={"changes": changes})
        db.commit()
    return conn


def verify_connection(db: Session, actor: CurrentUser, connection_id: uuid.UUID) -> Connection:
    """Re-run the validation steps. A failure is reported in the connection, not as an error."""
    conn = get_connection(db, connection_id)
    error: str | None = None
    error_code: str | None = None
    try:
        _validate(load_keys(conn), conn.type, conn.read_role_name, conn.region, actor.email,
                  expected_account_id=conn.management_account_id)
    except ValidationFailed as exc:
        error, error_code = exc.message, exc.code
    except SecretDecryptionError as exc:
        error, error_code = str(exc), "secret_unreadable"
    except AppError:
        raise  # e.g. master key misconfigured: a server problem, surface it

    conn.last_verified_at = utcnow()
    if error is None:
        if conn.status != "disabled":
            conn.status = "active"
        conn.last_error = None
    else:
        if conn.status != "disabled":
            conn.status = "error"
        conn.last_error = error
    sessions.invalidate(conn.id)
    record(db, actor=actor, action="connection.verified", target_type="connection",
           target_id=str(conn.id),
           details={"ok": error is None, "error_code": error_code, "status": conn.status})
    db.commit()
    return conn


def rotate_credentials(
    db: Session, actor: CurrentUser, connection_id: uuid.UUID, creds: AccessKeyCredentials
) -> Connection:
    conn = get_connection(db, connection_id)
    keys = AwsKeys(creds.access_key_id, creds.secret_access_key)
    _validate(keys, conn.type, conn.read_role_name, conn.region, actor.email,
              expected_account_id=conn.management_account_id)
    old_hint = conn.secret.key_hint if conn.secret else None
    secret = _store_secret(conn, creds, actor)
    now = utcnow()
    secret.rotated_at = now
    conn.last_verified_at = now
    conn.last_error = None
    if conn.status != "disabled":
        conn.status = "active"
    sessions.invalidate(conn.id)
    record(db, actor=actor, action="connection.credentials_rotated", target_type="connection",
           target_id=str(conn.id),
           details={"old_key_hint": old_hint, "new_key_hint": secret.key_hint})
    db.commit()
    return conn


def request_discovery(db: Session, connection_id: uuid.UUID) -> uuid.UUID:
    conn = get_connection(db, connection_id)  # a disabled connection's job is a no-op
    job = enqueue(db, DISCOVER_JOB, {"connection_id": str(conn.id)})
    db.commit()
    return job.id
