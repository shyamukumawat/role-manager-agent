"""IAM snapshot job, trust parsing and GET /accounts/{id}/principals."""

import sys
import uuid
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from aws_fixtures import (  # noqa: E402
    accounts_by_name,
    aws_world,
    create_connection,
    seed_engg_iam,
)

from src.audit.models import AuditEvent  # noqa: E402
from src.connectors.aws import sessions  # noqa: E402
from src.connectors.aws.iam import parse_trust_policy  # noqa: E402
from src.inventory.models import Account  # noqa: E402
from src.jobs import service as jobs  # noqa: E402
from src.jobs.models import Job  # noqa: E402
from src.snapshot.models import (  # noqa: E402
    IamAccessKey,
    IamPolicy,
    IamPrincipal,
    IamTrust,
    SnapshotRun,
)


@pytest.fixture
def aws_org():
    yield from aws_world()


def _setup(client, login_as, org) -> dict:
    login_as("super_admin")
    create_connection(client, org)
    jobs.run_until_empty()
    return accounts_by_name(client)


def _principals(client, account_id, **params) -> dict:
    r = client.get(f"/api/v1/accounts/{account_id}/principals", params=params)
    assert r.status_code == 200, r.text
    return {p["name"]: p for p in r.json()["items"]}


# --- trust parsing (unit) ---------------------------------------------------------------------

def test_parse_trust_policy():
    doc = {"Statement": [
        {"Effect": "Allow", "Action": "sts:AssumeRole",
         "Principal": {"AWS": ["arn:aws:iam::111111111111:root", "222222222222",
                               "arn:aws:iam::333333333333:role/x", "*"]},
         "Condition": {"Bool": {"aws:MultiFactorAuthPresent": "true"}}},
        {"Effect": "Allow", "Action": "sts:AssumeRoleWithWebIdentity",
         "Principal": {"Federated": "cognito-identity.amazonaws.com"}},
        {"Effect": "Allow", "Action": "sts:AssumeRole", "Principal": {"Service": ["a", "b"]}},
        {"Effect": "Allow", "Action": "sts:AssumeRole", "Principal": "*"},
        {"Effect": "Deny", "Action": "sts:AssumeRole", "Principal": {"AWS": "*"}},
        {"Effect": "Allow", "Action": "s3:GetObject", "Principal": {"AWS": "*"}},
    ]}
    got = [(t["trusted_type"], t["trusted_value"]) for t in parse_trust_policy(doc)]
    assert got == [
        ("account", "111111111111"), ("account", "222222222222"),
        ("principal", "arn:aws:iam::333333333333:role/x"), ("wildcard", "*"),
        ("federated", "cognito-identity.amazonaws.com"),
        ("service", "a"), ("service", "b"), ("wildcard", "*"),
    ]
    assert parse_trust_policy(doc)[0]["conditions"] == {
        "Bool": {"aws:MultiFactorAuthPresent": "true"}}
    assert parse_trust_policy(None) == [] and parse_trust_policy({"Statement": "x"}) == []


# --- snapshot job -----------------------------------------------------------------------------

def test_snapshot_contents(client, db, login_as, aws_org):
    accts = _setup(client, login_as, aws_org)
    engg = db.get(Account, uuid.UUID(accts["nonprod-account"]["id"]))
    assert engg.last_snapshot_at is not None and accts["nonprod-account"]["last_snapshot_at"]

    run = db.scalar(select(SnapshotRun).where(SnapshotRun.account_id == engg.id))
    assert run.status == "success" and run.finished_at is not None
    # users bob, ci-bot; group analysts; roles deployer + moto's OrganizationAccountAccessRole
    assert run.stats["users"] == 2 and run.stats["groups"] == 1 and run.stats["roles"] == 2

    job = db.scalar(select(Job).where(Job.type == "snapshot.account",
                                      Job.payload["account_id"].as_string() == str(engg.id)))
    # AnalystsRead (customer managed) + bob-extra (inline) [+ none AWS-managed]
    assert job.result == {"principals": 5, "policies": 2, "access_keys": 2}

    policies = {p.name: p for p in db.scalars(
        select(IamPolicy).where(IamPolicy.account_id == engg.id))}
    assert policies["AnalystsRead"].policy_type == "customer_managed"
    assert policies["AnalystsRead"].document["Statement"][0]["Action"] == [
        "s3:GetObject", "s3:ListBucket"]
    assert policies["bob-extra"].policy_type == "inline"
    assert policies["bob-extra"].owner_principal_id is not None

    deployer = db.scalar(select(IamPrincipal).where(IamPrincipal.account_id == engg.id,
                                                    IamPrincipal.name == "deployer"))
    trusts = {(t.trusted_type, t.trusted_value): t for t in db.scalars(
        select(IamTrust).where(IamTrust.role_principal_id == deployer.id))}
    broker_arn = f"arn:aws:iam::{aws_org.mgmt_id}:user/rolemgr-broker"
    assert set(trusts) == {
        ("principal", broker_arn), ("service", "ec2.amazonaws.com"),
        ("federated", f"arn:aws:iam::{aws_org.engg_id}:saml-provider/okta")}
    assert trusts[("principal", broker_arn)].conditions == {
        "StringEquals": {"sts:ExternalId": "example"}}
    # The broker user is snapshotted in mgmt, so the trust resolves to it.
    assert trusts[("principal", broker_arn)].resolved_principal_id is not None

    keys = db.scalars(select(IamAccessKey).where(IamAccessKey.account_id == engg.id)).all()
    assert {k.access_key_id for k in keys} >= {aws_org.bob_key_id}
    assert all(k.status == "Active" for k in keys)
    assert not hasattr(IamAccessKey, "secret_access_key")

    events = [e.action for e in db.scalars(select(AuditEvent))]
    assert events.count("snapshot.completed") == 3


def test_snapshot_replaces_rows(client, db, login_as, aws_org):
    accts = _setup(client, login_as, aws_org)
    engg_id = accts["nonprod-account"]["id"]
    before = db.query(IamPrincipal).count()

    import boto3
    from aws_fixtures import as_account  # noqa: E402

    creds = as_account(aws_org.engg_id)
    iam = boto3.client("iam", region_name="us-east-1", aws_access_key_id=creds["AccessKeyId"],
                       aws_secret_access_key=creds["SecretAccessKey"],
                       aws_session_token=creds["SessionToken"])
    iam.create_user(UserName="alice")

    r = client.post(f"/api/v1/accounts/{engg_id}/refresh")
    jobs.run_until_empty()
    assert db.get(Job, uuid.UUID(r.json()["job_id"])).status == "done"
    assert db.query(IamPrincipal).count() == before + 1
    names = [p.name for p in db.scalars(select(IamPrincipal).where(
        IamPrincipal.account_id == uuid.UUID(engg_id), IamPrincipal.name == "bob"))]
    assert names == ["bob"]  # replaced, not duplicated
    runs = db.scalars(select(SnapshotRun).where(SnapshotRun.account_id == uuid.UUID(engg_id)))
    assert [r.trigger_type for r in runs] == ["schedule", "manual"]


def test_snapshot_assume_role_failure_marks_unreachable(
    client, db, login_as, aws_org, monkeypatch
):
    accts = _setup(client, login_as, aws_org)
    ops_id = accts["prod-account"]["id"]
    sessions.invalidate()

    def denied(_base, arn, _identity, _region=None):
        err = ClientError({"Error": {"Code": "AccessDenied", "Message": "nope"}}, "AssumeRole")
        raise sessions.aws_error(err, role_arn=arn)

    monkeypatch.setattr(sessions, "assume_role_session", denied)
    r = client.post(f"/api/v1/accounts/{ops_id}/refresh")
    jobs.run_until_empty()

    job = db.get(Job, uuid.UUID(r.json()["job_id"]))
    assert job.status == "queued" and job.attempts == 1 and "AccessDenied" in job.last_error
    assert client.get(f"/api/v1/accounts/{ops_id}").json()["status"] == "unreachable"
    failed = db.scalar(select(SnapshotRun).where(SnapshotRun.status == "failed"))
    assert failed.account_id == uuid.UUID(ops_id) and "AccessDenied" in failed.error
    event = db.scalar(select(AuditEvent).where(AuditEvent.action == "snapshot.failed"))
    assert event.details["unreachable"] is True
    # The previous successful snapshot is kept.
    assert db.query(IamPrincipal).filter(IamPrincipal.account_id == uuid.UUID(ops_id)).count()

    # Once the role works again, the account recovers.
    monkeypatch.undo()
    job.run_after = job.created_at
    db.commit()
    jobs.run_until_empty()
    db.refresh(job)
    assert job.status == "done"
    assert client.get(f"/api/v1/accounts/{ops_id}").json()["status"] == "active"


# --- principals endpoint ----------------------------------------------------------------------

def test_principals_endpoint(client, login_as, aws_org):
    accts = _setup(client, login_as, aws_org)
    engg_id = accts["nonprod-account"]["id"]
    login_as("viewer")

    items = _principals(client, engg_id)
    assert set(items) == {"bob", "ci-bot", "analysts", "deployer",
                          "OrganizationAccountAccessRole"}
    bob = items["bob"]
    assert bob["arn"] == f"arn:aws:iam::{aws_org.engg_id}:user/bob"
    assert bob["principal_type"] == "user" and bob["path"] == "/"
    assert bob["tags"] == {"team": "data"}
    assert bob["attached_policies"] == ["AnalystsRead"]
    assert bob["groups"] == ["analysts"]
    assert bob["permission_boundary_arn"] is None and bob["is_service_linked"] is False
    assert bob["aws_created_at"]
    (key,) = bob["access_keys"]
    assert key["access_key_id"] == aws_org.bob_key_id and key["status"] == "Active"
    assert set(key) == {"access_key_id", "status", "aws_created_at", "last_used_at"}

    assert items["ci-bot"]["path"] == "/automation/" and items["ci-bot"]["groups"] == []
    assert items["analysts"]["attached_policies"] == ["AnalystsRead"]
    assert items["analysts"]["groups"] == [] and items["analysts"]["access_keys"] == []
    assert items["deployer"]["tags"] == {"team": "platform"}

    assert set(_principals(client, engg_id, type="role")) == {
        "deployer", "OrganizationAccountAccessRole"}
    assert set(_principals(client, engg_id, type="user", q="BOB")) == {"bob"}
    assert _principals(client, engg_id, q="zzz") == {}
    r = client.get(f"/api/v1/accounts/{engg_id}/principals", params={"type": "robot"})
    assert r.status_code == 422

    page = client.get(f"/api/v1/accounts/{engg_id}/principals", params={"limit": 3}).json()
    assert len(page["items"]) == 3 and page["next_cursor"]
    rest = client.get(f"/api/v1/accounts/{engg_id}/principals",
                      params={"limit": 3, "cursor": page["next_cursor"]}).json()
    assert len(rest["items"]) == 2 and rest["next_cursor"] is None

    r = client.get(f"/api/v1/accounts/{uuid.uuid4()}/principals")
    assert r.status_code == 404 and r.json()["error"]["code"] == "account_not_found"


def test_principals_requires_auth(client):
    r = client.get(f"/api/v1/accounts/{uuid.uuid4()}/principals")
    assert r.status_code == 401


def test_seed_helper_is_reusable(aws_org):
    # The fixture's IAM seeding also works for another member (used for ad-hoc scenarios).
    assert seed_engg_iam(aws_org.ops_id).startswith(("AKIA", "ASIA"))
