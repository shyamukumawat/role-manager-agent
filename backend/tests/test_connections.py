"""Connections: encryption, validation errors, CRUD, verify/rotate, permissions, no secret leaks."""

import base64
import json
import sys
import uuid
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from aws_fixtures import (  # noqa: E402
    aws_world,
    broker_in_account,
    connection_body,
    create_broker,
    create_connection,
)

from src.audit.models import AuditEvent  # noqa: E402
from src.config import get_settings  # noqa: E402
from src.connections.crypto import MasterKeyError, encrypt_secret, key_hint  # noqa: E402
from src.connections.models import Connection, ConnectionSecret  # noqa: E402
from src.connectors.aws import sessions  # noqa: E402
from src.connectors.aws.credentials import (  # noqa: E402
    SecretDecryptionError,
    decrypt_secret,
    load_keys,
)
from src.jobs.models import Job  # noqa: E402

URL = "/api/v1/connections"


@pytest.fixture
def aws_org():
    yield from aws_world()


def _secret_row(enc, key_id="AKIAEXAMPLE12345678"):
    return ConnectionSecret(
        access_key_id=key_id, key_hint=key_hint(key_id), ciphertext=enc.ciphertext,
        nonce=enc.nonce, wrapped_data_key=enc.wrapped_data_key,
        wrapped_key_nonce=enc.wrapped_key_nonce, master_key_version=enc.master_key_version,
    )


# --- encryption ---------------------------------------------------------------------------

def test_encryption_round_trip_and_wrong_aad():
    enc = encrypt_secret("s3cr3t/value", b"conn-1")
    assert b"s3cr3t" not in enc.ciphertext and len(enc.nonce) == 12
    row = _secret_row(enc)
    assert decrypt_secret(row, b"conn-1") == "s3cr3t/value"
    with pytest.raises(SecretDecryptionError):
        decrypt_secret(row, b"conn-2")


def test_each_secret_gets_its_own_data_key():
    a, b = encrypt_secret("same", b"x"), encrypt_secret("same", b"x")
    assert a.wrapped_data_key != b.wrapped_data_key and a.ciphertext != b.ciphertext


def test_wrong_master_key_fails(monkeypatch):
    row = _secret_row(encrypt_secret("value", b"c"))
    monkeypatch.setenv("ROLEMGR_MASTER_KEY", base64.b64encode(b"z" * 32).decode())
    get_settings.cache_clear()
    with pytest.raises(SecretDecryptionError):
        decrypt_secret(row, b"c")


@pytest.mark.parametrize("value", ["", "not base64!!", base64.b64encode(b"short").decode()])
def test_missing_or_invalid_master_key_fails_clearly(monkeypatch, value):
    monkeypatch.setenv("ROLEMGR_MASTER_KEY", value)
    get_settings.cache_clear()
    with pytest.raises(MasterKeyError) as exc:
        encrypt_secret("value", b"c")
    assert "ROLEMGR_MASTER_KEY" in exc.value.message


def test_key_hint():
    assert key_hint("AKIAIOSFODNN7EXAMPLE") == "AKIA…MPLE"


def test_sanitize_identity():
    assert sessions.sanitize_identity("alice@example.com") == "alice@example.com"
    assert sessions.sanitize_identity("a b/c") == "a-b-c"
    assert len(sessions.sanitize_identity("x" * 100)) == 64
    assert sessions.sanitize_identity("") == sessions.SYSTEM_IDENTITY


# --- create ---------------------------------------------------------------------------------

def test_create_connection_stores_encrypted_secret_and_queues_discovery(
    client, db, login_as, aws_org
):
    user = login_as("super_admin", email="carol@example.com")
    body = create_connection(client, aws_org)
    conn = body["connection"]
    assert conn["management_account_id"] == aws_org.mgmt_id
    assert conn["status"] == "active" and conn["type"] == "aws_org"
    assert conn["key_hint"] == key_hint(aws_org.broker_key_id)
    assert conn["read_role_name"] == "RoleManagerRead" and conn["region"] == "us-east-1"
    assert conn["created_by"] == str(user.id) and conn["account_count"] == 0
    assert conn["created_at"].endswith(("Z", "+00:00"))

    job = db.get(Job, uuid.UUID(body["discovery_job_id"]))
    assert job.type == "inventory.discover" and job.payload == {"connection_id": conn["id"]}

    row = db.scalar(select(ConnectionSecret))
    assert aws_org.broker_secret.encode() not in row.ciphertext
    assert load_keys(db.scalar(select(Connection))).secret_access_key == aws_org.broker_secret

    events = db.scalars(select(AuditEvent).where(AuditEvent.action == "connection.created"))
    assert len(list(events)) == 1


def test_secret_never_in_responses_or_audit(client, db, login_as, aws_org):
    login_as("super_admin")
    created = create_connection(client, aws_org)
    cid = created["connection"]["id"]
    texts = [
        json.dumps(created),
        client.get(URL).text,
        client.get(f"{URL}/{cid}").text,
        client.post(f"{URL}/{cid}/verify").text,
        client.patch(f"{URL}/{cid}", json={"read_role_name": "RoleManagerRead"}).text,
    ]
    new_id, new_secret = create_broker(user="rolemgr-broker-2")
    texts.append(client.post(f"{URL}/{cid}/rotate-credentials", json={
        "access_key_id": new_id, "secret_access_key": new_secret}).text)
    texts += [json.dumps(e.details) for e in db.scalars(select(AuditEvent))]
    texts += [json.dumps(j.payload) for j in db.scalars(select(Job))]
    for text in texts:
        assert aws_org.broker_secret not in text
        assert new_secret not in text
        assert "secret_access_key" not in text


def test_create_rejects_unsupported_auth_method(client, login_as, aws_org):
    login_as("super_admin")
    r = client.post(URL, json=connection_body(aws_org, auth_method="assume_role"))
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "auth_method_not_supported"


def test_create_validation_errors(client, login_as, aws_org):
    login_as("super_admin")
    r = client.post(URL, json=connection_body(aws_org, name="Bad Name"))
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    r = client.post(URL, json=connection_body(aws_org, credentials=None))
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"


def test_create_name_taken(client, login_as, aws_org):
    login_as("super_admin")
    create_connection(client, aws_org)
    r = client.post(URL, json=connection_body(aws_org))
    assert r.status_code == 409 and r.json()["error"]["code"] == "connection_name_taken"


def _client_error(code: str, op: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": f"{code} happened"}}, op)


def test_create_credentials_invalid(client, login_as, aws_org, monkeypatch):
    # moto accepts any access key for GetCallerIdentity, so simulate AWS rejecting it.
    def boom(_session):
        raise sessions.aws_error(_client_error("InvalidClientTokenId", "GetCallerIdentity"))

    monkeypatch.setattr(sessions, "caller_identity", boom)
    login_as("super_admin")
    r = client.post(URL, json=connection_body(aws_org))
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "credentials_invalid"
    assert err["details"]["aws_error_code"] == "InvalidClientTokenId"


def test_create_assume_role_failed(client, db, login_as, aws_org, monkeypatch):
    # moto lets AssumeRole succeed even if the role doesn't exist; simulate a denial.
    def boom(_base, arn, _identity, _region=None):
        raise sessions.aws_error(_client_error("AccessDenied", "AssumeRole"), role_arn=arn)

    monkeypatch.setattr(sessions, "assume_role_session", boom)
    login_as("super_admin")
    r = client.post(URL, json=connection_body(aws_org, read_role_name="CustomRead"))
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "assume_role_failed"
    assert err["details"] == {"role_arn": f"arn:aws:iam::{aws_org.mgmt_id}:role/CustomRead",
                              "aws_error_code": "AccessDenied"}
    assert db.scalar(select(Connection)) is None  # nothing saved


def test_create_not_an_organization(client, login_as, aws_org):
    # The broker of a standalone account (no organization) registered as aws_org.
    login_as("super_admin")
    key_id, secret = broker_in_account("999999999999")
    body = connection_body(aws_org, name="standalone",
                           credentials={"access_key_id": key_id, "secret_access_key": secret})
    r = client.post(URL, json=body)
    assert r.status_code == 422 and r.json()["error"]["code"] == "not_an_organization"
    # ...but it is fine as a single-account connection.
    r = client.post(URL, json={**body, "type": "aws_account"})
    assert r.status_code == 201
    assert r.json()["connection"]["management_account_id"] == "999999999999"


# --- list / get / patch / verify / rotate / discover --------------------------------------

def test_list_get_patch(client, db, login_as, aws_org):
    login_as("super_admin")
    cid = create_connection(client, aws_org)["connection"]["id"]
    login_as("viewer")
    assert [c["id"] for c in client.get(URL).json()["items"]] == [cid]
    assert client.get(f"{URL}/{cid}").json()["name"] == "example-org"
    r = client.get(f"{URL}/00000000-0000-0000-0000-000000000000")
    assert r.status_code == 404 and r.json()["error"]["code"] == "connection_not_found"

    login_as("super_admin")
    r = client.patch(f"{URL}/{cid}", json={"status": "disabled", "write_role_name": "W"})
    assert r.status_code == 200
    assert r.json()["status"] == "disabled" and r.json()["write_role_name"] == "W"
    r = client.patch(f"{URL}/{cid}", json={"status": "error"})
    assert r.status_code == 422
    audit = db.scalar(select(AuditEvent).where(AuditEvent.action == "connection.updated"))
    assert audit.details["changes"]["status"] == {"from": "active", "to": "disabled"}


def test_verify_reports_failure_in_body(client, db, login_as, aws_org, monkeypatch):
    login_as("super_admin")
    cid = create_connection(client, aws_org)["connection"]["id"]
    r = client.post(f"{URL}/{cid}/verify")
    assert r.status_code == 200 and r.json()["status"] == "active"

    def boom(_base, arn, _identity, _region=None):
        raise sessions.aws_error(_client_error("AccessDenied", "AssumeRole"), role_arn=arn)

    monkeypatch.setattr(sessions, "assume_role_session", boom)
    r = client.post(f"{URL}/{cid}/verify")
    assert r.status_code == 200
    assert r.json()["status"] == "error" and "AccessDenied" in r.json()["last_error"]
    monkeypatch.undo()
    r = client.post(f"{URL}/{cid}/verify")
    assert r.json()["status"] == "active" and r.json()["last_error"] is None
    actions = [e.action for e in db.scalars(select(AuditEvent))]
    assert actions.count("connection.verified") == 3


def test_rotate_credentials(client, db, login_as, aws_org):
    login_as("super_admin")
    cid = create_connection(client, aws_org)["connection"]["id"]
    new_id, new_secret = create_broker(user="rolemgr-broker-2")
    r = client.post(f"{URL}/{cid}/rotate-credentials",
                    json={"access_key_id": new_id, "secret_access_key": new_secret})
    assert r.status_code == 200 and r.json()["key_hint"] == key_hint(new_id)
    db.expire_all()
    conn = db.scalar(select(Connection))
    assert load_keys(conn).access_key_id == new_id
    assert conn.secret.rotated_at is not None
    assert db.scalar(select(AuditEvent).where(
        AuditEvent.action == "connection.credentials_rotated")) is not None


def test_rotate_rejects_other_account(client, login_as, aws_org):
    login_as("super_admin")
    cid = create_connection(client, aws_org)["connection"]["id"]
    key_id, secret = broker_in_account("999999999999")
    r = client.post(f"{URL}/{cid}/rotate-credentials",
                    json={"access_key_id": key_id, "secret_access_key": secret})
    assert r.status_code == 422 and r.json()["error"]["code"] == "account_mismatch"


def test_discover_endpoint_queues_job(client, db, login_as, aws_org):
    login_as("super_admin")
    cid = create_connection(client, aws_org)["connection"]["id"]
    r = client.post(f"{URL}/{cid}/discover")
    assert r.status_code == 202
    job = db.get(Job, uuid.UUID(r.json()["job_id"]))
    assert job.type == "inventory.discover"


# --- permissions ------------------------------------------------------------------------------

@pytest.mark.parametrize("role", ["viewer", "admin"])
def test_only_super_admin_manages_connections(client, login_as, aws_org, role):
    login_as("super_admin")
    cid = create_connection(client, aws_org)["connection"]["id"]
    login_as(role)
    calls = [
        client.post(URL, json=connection_body(aws_org, name="other")),
        client.patch(f"{URL}/{cid}", json={"status": "disabled"}),
        client.post(f"{URL}/{cid}/verify"),
        client.post(f"{URL}/{cid}/rotate-credentials",
                    json={"access_key_id": "AKIAAAAAAAAAAAAAAAAA", "secret_access_key": "x"}),
        client.post(f"{URL}/{cid}/discover"),
    ]
    for r in calls:
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "insufficient_permissions"
    assert client.get(URL).status_code == 200  # inventory.read
