"""Environments, rules, classification, discovery and accounts."""

import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from aws_fixtures import (  # noqa: E402
    accounts_by_name,
    aws_world,
    create_connection,
    make_envs,
    put_rules,
)

from src.audit.models import AuditEvent  # noqa: E402
from src.inventory.models import Account, EnvironmentRule  # noqa: E402
from src.inventory.service import classify  # noqa: E402
from src.jobs import service as jobs  # noqa: E402
from src.jobs.models import Job  # noqa: E402

EXAMPLE_RULES = [
    {"match_type": "account_id", "match_key": None, "match_value": "123456789012",
     "environment": "management"},
    {"match_type": "tag", "match_key": "env", "match_value": "prod", "environment": "prod"},
    {"match_type": "ou_path", "match_key": None, "match_value": "/Workloads/Engg*",
     "environment": "nonprod"},
]


@pytest.fixture
def aws_org():
    yield from aws_world()


def _discover(client, org) -> dict:
    created = create_connection(client, org)
    jobs.run_until_empty()
    return created


# --- classification (unit) ------------------------------------------------------------------

def _acct(**kw) -> Account:
    base = {"external_id": "222222222222", "name": "nonprod-account", "ou_path": "/Workloads/Engg",
            "tags": {"env": "nonprod"}}
    return Account(**{**base, **kw})


def _rule(match_type, value, key=None, env=None) -> EnvironmentRule:
    return EnvironmentRule(match_type=match_type, match_key=key, match_value=value,
                           environment_id=env or uuid.uuid4())


@pytest.mark.parametrize("rule,matches", [
    (("tag", "nonprod", "env"), True),
    (("tag", "prod", "env"), False),
    (("tag", "nonprod", "stage"), False),
    (("ou_path", "/Workloads/*"), True),
    (("ou_path", "/Workloads/Prod/*"), False),
    (("name_regex", "nonprod-.*"), True),
    (("name_regex", "nonprod"), False),  # fullmatch, not search
    (("account_id", "222222222222"), True),
    (("account_id", "333333333333"), False),
])
def test_rule_types(rule, matches):
    r = _rule(*rule)
    assert (classify(_acct(), [r]) == r.environment_id) is matches


def test_first_match_wins():
    first, second = _rule("tag", "nonprod", "env"), _rule("name_regex", ".*")
    assert classify(_acct(), [first, second]) == first.environment_id
    assert classify(_acct(tags={}), [first, second]) == second.environment_id
    assert classify(_acct(tags={}), [first]) is None


# --- environments -----------------------------------------------------------------------------

def test_environment_crud(client, db, login_as):
    login_as("super_admin")
    r = client.post("/api/v1/environments", json={"name": "prod", "risk_level": "high",
                                                  "description": "Production"})
    assert r.status_code == 201
    env = r.json()
    assert env["account_count"] == 0 and env["description"] == "Production"
    r = client.post("/api/v1/environments", json={"name": "prod", "risk_level": "low"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "environment_name_taken"
    r = client.post("/api/v1/environments", json={"name": "Bad_Name", "risk_level": "low"})
    assert r.status_code == 422
    r = client.post("/api/v1/environments", json={"name": "dev", "risk_level": "extreme"})
    assert r.status_code == 422
    client.post("/api/v1/environments", json={"name": "dev", "risk_level": "low"})

    r = client.patch(f"/api/v1/environments/{env['id']}", json={"risk_level": "critical"})
    assert r.status_code == 200 and r.json()["risk_level"] == "critical"
    r = client.patch(f"/api/v1/environments/{env['id']}", json={"name": "dev"})
    assert r.status_code == 409

    login_as("viewer")
    names = [e["name"] for e in client.get("/api/v1/environments").json()["items"]]
    assert names == ["dev", "prod"]

    login_as("super_admin")
    put_rules(client, [{"match_type": "tag", "match_key": "env", "match_value": "p",
                        "environment": "prod"}])
    r = client.delete(f"/api/v1/environments/{env['id']}")
    assert r.status_code == 409 and r.json()["error"]["code"] == "environment_in_use"
    put_rules(client, [])
    assert client.delete(f"/api/v1/environments/{env['id']}").status_code == 204
    r = client.delete(f"/api/v1/environments/{env['id']}")
    assert r.status_code == 404 and r.json()["error"]["code"] == "environment_not_found"
    actions = [e.action for e in db.scalars(select(AuditEvent))]
    for a in ("environment.created", "environment.updated", "environment.deleted",
              "environment_rules.replaced"):
        assert a in actions


def test_rules_validation(client, login_as):
    login_as("super_admin")
    make_envs(client)
    bad = [{"match_type": "tag", "match_key": "env", "match_value": "x", "environment": "nope"}]
    r = client.put("/api/v1/environment-rules", json={"rules": bad})
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_environment"
    bad = [{"match_type": "name_regex", "match_value": "([", "environment": "prod"}]
    r = client.put("/api/v1/environment-rules", json={"rules": bad})
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_rule"
    bad = [{"match_type": "tag", "match_key": None, "match_value": "x", "environment": "prod"}]
    r = client.put("/api/v1/environment-rules", json={"rules": bad})
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_rule"
    bad = [{"match_type": "colour", "match_value": "x", "environment": "prod"}]
    assert client.put("/api/v1/environment-rules", json={"rules": bad}).status_code == 422
    assert client.get("/api/v1/environment-rules").json()["items"] == []


def test_rules_full_replace_and_order(client, login_as):
    login_as("super_admin")
    make_envs(client)
    body = put_rules(client, EXAMPLE_RULES)
    assert [r["priority"] for r in body["items"]] == [0, 1, 2]
    assert [r["environment_name"] for r in body["items"]] == ["management", "prod", "nonprod"]
    assert body["reclassified"] == 0 and body["next_cursor"] is None
    body = put_rules(client, EXAMPLE_RULES[1:])
    assert [r["environment_name"] for r in body["items"]] == ["prod", "nonprod"]
    login_as("viewer")
    assert len(client.get("/api/v1/environment-rules").json()["items"]) == 2


# --- discovery --------------------------------------------------------------------------------

def test_discovery_lists_org_and_classifies(client, db, login_as, aws_org):
    login_as("super_admin")
    make_envs(client)
    put_rules(client, EXAMPLE_RULES)
    created = _discover(client, aws_org)

    job = db.get(Job, uuid.UUID(created["discovery_job_id"]))
    assert job.status == "done"
    assert job.result == {"accounts_found": 3, "accounts_new": 3, "snapshots_queued": 3}

    accts = accounts_by_name(client)
    assert set(accts) == {"management-account", "prod-account", "nonprod-account"}
    mgmt, ops, engg = accts["management-account"], accts["prod-account"], accts["nonprod-account"]
    assert mgmt["is_management"] and not ops["is_management"]
    assert mgmt["external_id"] == aws_org.mgmt_id and mgmt["ou_path"] == "/"
    assert ops["ou_path"] == "/Workloads/Prod" and engg["ou_path"] == "/Workloads/Engg"
    assert ops["tags"] == {"env": "prod", "team": "platform"}
    assert engg["email"] == "aws-engg@example.com"
    assert engg["connection_name"] == "example-org"
    assert (mgmt["environment_name"], mgmt["risk_level"]) == ("management", "critical")
    assert (ops["environment_name"], ops["environment_source"]) == ("prod", "rule")
    assert engg["environment_name"] == "nonprod" and engg["risk_level"] == "medium"
    assert all(a["status"] == "active" and a["last_discovered_at"] for a in accts.values())

    discovered = db.scalars(select(AuditEvent).where(AuditEvent.action == "account.discovered"))
    assert len(list(discovered)) == 3
    conn = client.get(f"/api/v1/connections/{created['connection']['id']}").json()
    assert conn["account_count"] == 3

    # Filters
    items = client.get("/api/v1/accounts", params={"environment": "prod"}).json()["items"]
    assert [a["name"] for a in items] == ["prod-account"]
    r = client.get("/api/v1/accounts", params={"connection_id": str(uuid.uuid4())})
    assert r.json()["items"] == []
    r = client.get("/api/v1/accounts", params={"limit": 2})
    assert len(r.json()["items"]) == 2 and r.json()["next_cursor"]
    nxt = client.get("/api/v1/accounts", params={"limit": 2, "cursor": r.json()["next_cursor"]})
    assert len(nxt.json()["items"]) == 1


def test_rediscovery_is_idempotent_and_marks_closed(client, db, login_as, aws_org):
    login_as("super_admin")
    created = _discover(client, aws_org)
    import boto3

    boto3.client("organizations", region_name="us-east-1").remove_account_from_organization(
        AccountId=aws_org.ops_id)
    r = client.post(f"/api/v1/connections/{created['connection']['id']}/discover")
    jobs.run_until_empty()
    job = db.get(Job, uuid.UUID(r.json()["job_id"]))
    assert job.result == {"accounts_found": 2, "accounts_new": 0, "snapshots_queued": 2}
    accts = accounts_by_name(client)
    assert accts["prod-account"]["status"] == "closed"
    assert db.query(Account).count() == 3


def test_reclassification_count_and_unclassified(client, login_as, aws_org):
    login_as("super_admin")
    make_envs(client)
    _discover(client, aws_org)
    unclassified = client.get("/api/v1/accounts", params={"environment": "unclassified"})
    assert len(unclassified.json()["items"]) == 3
    assert all(a["environment_source"] == "unclassified" and a["environment_id"] is None
               for a in unclassified.json()["items"])

    assert put_rules(client, EXAMPLE_RULES)["reclassified"] == 3
    assert put_rules(client, EXAMPLE_RULES)["reclassified"] == 0
    # Every *-account goes nonprod now; mgmt still matches rule 0.
    rules = [EXAMPLE_RULES[0], {"match_type": "name_regex", "match_value": ".*-account",
                                 "environment": "nonprod"}]
    assert put_rules(client, rules)["reclassified"] == 1
    assert accounts_by_name(client)["prod-account"]["environment_name"] == "nonprod"
    r = client.get("/api/v1/accounts", params={"environment": "nope"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_environment"


def test_manual_environment_override(client, db, login_as, aws_org):
    login_as("super_admin")
    make_envs(client)
    put_rules(client, EXAMPLE_RULES)
    _discover(client, aws_org)
    engg = accounts_by_name(client)["nonprod-account"]

    r = client.patch(f"/api/v1/accounts/{engg['id']}", json={"environment": "prod"})
    assert r.status_code == 200
    assert (r.json()["environment_name"], r.json()["environment_source"]) == ("prod", "manual")
    # Rules no longer touch it...
    assert put_rules(client, EXAMPLE_RULES)["reclassified"] == 0
    assert accounts_by_name(client)["nonprod-account"]["environment_name"] == "prod"
    # ...until it is handed back to the rules.
    r = client.patch(f"/api/v1/accounts/{engg['id']}", json={"environment": None})
    assert (r.json()["environment_name"], r.json()["environment_source"]) == ("nonprod", "rule")

    r = client.patch(f"/api/v1/accounts/{engg['id']}", json={"environment": "nope"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_environment"
    assert client.patch(f"/api/v1/accounts/{engg['id']}", json={}).status_code == 422
    events = db.scalars(select(AuditEvent).where(AuditEvent.action == "account.environment_set"))
    assert [(e.details["from"], e.details["to"]) for e in events] == [
        ("nonprod", "prod"), ("prod", "nonprod")]


def test_account_get_refresh_and_permissions(client, db, login_as, aws_org):
    login_as("super_admin")
    make_envs(client)
    _discover(client, aws_org)
    engg = accounts_by_name(client)["nonprod-account"]

    login_as("viewer")
    assert client.get(f"/api/v1/accounts/{engg['id']}").json()["name"] == "nonprod-account"
    r = client.get(f"/api/v1/accounts/{uuid.uuid4()}")
    assert r.status_code == 404 and r.json()["error"]["code"] == "account_not_found"
    assert client.post(f"/api/v1/accounts/{engg['id']}/refresh").status_code == 403
    assert client.patch(f"/api/v1/accounts/{engg['id']}",
                        json={"environment": "prod"}).status_code == 403
    assert client.post("/api/v1/environments",
                       json={"name": "x", "risk_level": "low"}).status_code == 403
    assert client.put("/api/v1/environment-rules", json={"rules": []}).status_code == 403

    login_as("admin")  # inventory.refresh, but not inventory.manage
    r = client.post(f"/api/v1/accounts/{engg['id']}/refresh")
    assert r.status_code == 202
    job = db.get(Job, uuid.UUID(r.json()["job_id"]))
    assert job.type == "snapshot.account" and job.payload["account_id"] == engg["id"]
    assert client.patch(f"/api/v1/accounts/{engg['id']}",
                        json={"environment": "prod"}).status_code == 403
    assert db.scalar(select(AuditEvent).where(
        AuditEvent.action == "account.refresh_requested")) is not None


def test_aws_account_connection_discovers_single_account(client, db, login_as, aws_org):
    login_as("super_admin")
    created = create_connection(client, aws_org, name="mgmt-only", type="aws_account")
    jobs.run_until_empty()
    job = db.get(Job, uuid.UUID(created["discovery_job_id"]))
    assert job.result == {"accounts_found": 1, "accounts_new": 1, "snapshots_queued": 1}
    (acct,) = client.get("/api/v1/accounts").json()["items"]
    assert acct["external_id"] == aws_org.mgmt_id and not acct["is_management"]


def test_disabled_connection_is_skipped(client, db, login_as, aws_org):
    login_as("super_admin")
    created = create_connection(client, aws_org)
    cid = created["connection"]["id"]
    client.patch(f"/api/v1/connections/{cid}", json={"status": "disabled"})
    jobs.run_until_empty()
    job = db.get(Job, uuid.UUID(created["discovery_job_id"]))
    assert job.result == {"accounts_found": 0, "accounts_new": 0, "snapshots_queued": 0}
