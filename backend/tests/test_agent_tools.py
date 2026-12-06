"""Every agent tool on seeded snapshot data, plus capability filtering and injection safety."""

import json
from datetime import timedelta

import pytest
from agent_fixtures import (
    ANALYSTS_POLICY_ARN,
    BOB_ARN,
    CI_KEY,
    DEPLOYER_ARN,
    INJECTION,
    NEW_KEY,
    NONPROD_ID,
    OLD_KEY,
    PROD_ADMIN_ARN,
    make_ctx,
    seed_org,
)
from sqlalchemy import select

from src.agent import tools_for
from src.agent.loop import _execute
from src.agent.tools import REGISTRY, TOOL_NAMES, tool_specs
from src.agent.tools.base import MAX_RESULT_CHARS, result
from src.audit.models import AuditEvent
from src.auth.deps import CurrentUser
from src.jobs.models import Job


def call(ctx, name, **args):
    out = _execute(ctx, {"type": "tool_use", "id": "t1", "name": name, "input": args})
    return out, json.loads(out.content)


@pytest.fixture
def seeded(db):
    return seed_org(db)


# --- registry / capabilities -------------------------------------------------------------

def test_tool_names_are_fixed_and_ordered():
    assert TOOL_NAMES == (
        "get_setup_status", "get_setup_guide", "list_accounts", "find_principals",
        "get_principal_access", "get_policy", "find_access_key_issues", "list_people",
        "refresh_account", "request_connection_credentials")


def test_tools_for_filters_by_capability():
    viewer = tools_for(CurrentUser.for_role("viewer"))
    admin = tools_for(CurrentUser.for_role("admin"))
    sa = tools_for(CurrentUser.for_role("super_admin"))
    assert "refresh_account" not in viewer
    assert "request_connection_credentials" not in viewer
    assert "refresh_account" in admin and "request_connection_credentials" not in admin
    assert sa == TOOL_NAMES
    assert tools_for(CurrentUser.for_role("nobody")) == ()


def test_tool_specs_are_deterministic_and_follow_given_order():
    names = ("list_people", "get_setup_status")
    a, b = tool_specs(names), tool_specs(names)
    assert [s.name for s in a] == list(names)
    assert json.dumps([s.input_schema for s in a]) == json.dumps([s.input_schema for s in b])
    for spec in tool_specs(TOOL_NAMES):
        assert spec.input_schema["type"] == "object"
        assert spec.input_schema["additionalProperties"] is False


def test_executor_rechecks_capability_even_if_tool_was_listed(seeded):
    # A session created while the user was super_admin; the user is now a viewer.
    ctx = make_ctx("viewer", tool_names=TOOL_NAMES)
    out, body = call(ctx, "refresh_account", account="prod-account")
    assert not out.ok and body["error"]["code"] == "insufficient_permissions"
    out, body = call(ctx, "request_connection_credentials", connection_name="x-org",
                     connection_type="aws_org")
    assert body["error"]["code"] == "insufficient_permissions"


def test_tool_not_in_session_is_unknown(seeded):
    ctx = make_ctx("viewer")
    out, body = call(ctx, "refresh_account", account="prod-account")
    assert body["error"]["code"] == "unknown_tool"


def test_invalid_input_is_an_error_result(seeded):
    ctx = make_ctx()
    out, body = call(ctx, "find_access_key_issues", older_than_days="lots")
    assert not out.ok and body["error"]["code"] == "invalid_input"
    out, body = call(ctx, "get_setup_status", surprise=1)
    assert body["error"]["code"] == "invalid_input"


# --- setup tools -------------------------------------------------------------------------

def test_get_setup_status_empty_db():
    out, body = call(make_ctx(), "get_setup_status")
    assert out.ok and body["setup_complete"] is False
    assert any(m.startswith("no_connection") for m in body["untrusted_data"]["missing"])


def test_get_setup_status_seeded(seeded):
    out, body = call(make_ctx("viewer"), "get_setup_status")
    data = body["untrusted_data"]
    assert body["setup_complete"] is True, data["missing"]
    assert data["connections"][0]["name"] == "example-org"
    assert data["connections"][0]["account_count"] == 2
    assert {e["name"]: e["account_count"] for e in data["environments"]} == {
        "nonprod": 1, "prod": 1}
    assert data["last_successful_snapshot_at"]
    assert "2 accounts" in out.summary


@pytest.mark.parametrize("kind", ["overview", "aws_account", "aws_org"])
def test_get_setup_guide(kind):
    out, body = call(make_ctx("viewer"), "get_setup_guide", kind=kind)
    md = body["data"]["markdown"]
    assert out.ok and "untrusted_data" not in body
    assert "rolemgr setup templates --out" in md
    assert "AllowedSourceIdentityPattern" in md and "'*'" in md
    assert "BrokerUserArn" in md and "stack ARN" in md
    assert "secure prompt" in md


def test_get_setup_guide_unknown_kind():
    out, body = call(make_ctx(), "get_setup_guide", kind="gcp")
    assert body["error"]["code"] == "invalid_input"


def test_list_accounts(seeded):
    out, body = call(make_ctx("viewer"), "list_accounts")
    names = [a["name"] for a in body["untrusted_data"]["accounts"]]
    assert names == ["nonprod-account", "prod-account"]
    out, body = call(make_ctx("viewer"), "list_accounts", environment="prod")
    assert [a["account_id"] for a in body["untrusted_data"]["accounts"]] == ["222222222222"]
    out, body = call(make_ctx("viewer"), "list_accounts", environment="qa")
    assert body["error"]["code"] == "unknown_environment"


def test_refresh_account_queues_job_and_audits(seeded, db):
    ctx = make_ctx("admin")
    out, body = call(ctx, "refresh_account", account=NONPROD_ID)
    assert out.ok, body
    job_id = body["untrusted_data"]["job_id"]
    job = db.scalar(select(Job).where(Job.type == "snapshot.account"))
    assert str(job.id) == job_id
    ev = db.scalar(select(AuditEvent).where(AuditEvent.action == "account.refresh_requested"))
    assert ev.actor_email == ctx.user.email


def test_refresh_account_ambiguous_and_missing(seeded):
    out, body = call(make_ctx("admin"), "refresh_account", account="account")
    assert body["error"]["code"] == "ambiguous_account"
    assert len(body["error"]["details"]["candidates"]) == 2
    out, body = call(make_ctx("admin"), "refresh_account", account="nope")
    assert body["error"]["code"] == "account_not_found"


def test_request_credentials_tool(seeded, db):
    ctx = make_ctx("super_admin")
    out, body = call(ctx, "request_connection_credentials", connection_name="new-org",
                     connection_type="aws_org")
    assert out.ok and out.awaiting_input
    (kind, event), = out.events
    assert kind == "credentials_request"
    assert event["provider"] == "aws" and event["connection_name"] == "new-org"
    assert event["connection_type"] == "aws_org"
    assert body["data"]["request_id"] == event["request_id"]
    ev = db.scalar(select(AuditEvent).where(AuditEvent.action == "chat.credentials_requested"))
    assert ev.details["connection_name"] == "new-org"
    out, body = call(ctx, "request_connection_credentials", connection_name="example-org",
                     connection_type="aws_org")
    assert body["error"]["code"] == "connection_name_taken"
    out, body = call(ctx, "request_connection_credentials", connection_name="Bad Name",
                     connection_type="aws_org")
    assert body["error"]["code"] == "invalid_input"


# --- IAM tools ---------------------------------------------------------------------------

def test_find_principals(seeded):
    out, body = call(make_ctx("viewer"), "find_principals", query="BOB")
    items = body["untrusted_data"]["principals"]
    assert [i["arn"] for i in items] == [BOB_ARN]
    assert body["data_as_of"]
    out, body = call(make_ctx("viewer"), "find_principals", query="*", type="role")
    assert {i["name"] for i in body["untrusted_data"]["principals"]} == {"deployer",
                                                                          "prod-admin"}
    out, body = call(make_ctx("viewer"), "find_principals", query="*", account="prod-account")
    assert [i["name"] for i in body["untrusted_data"]["principals"]] == ["prod-admin"]


def test_get_principal_access_user(seeded):
    out, body = call(make_ctx("viewer"), "get_principal_access", arn=BOB_ARN)
    assert out.ok
    d = body["untrusted_data"]
    assert d["principal"]["name"] == "bob"
    pols = {(p["name"], p["via"]) for p in d["policies"]}
    assert pols == {("bob-inline", "direct"), ("AnalystsRead", "group:analysts")}
    assert all(p["document"] for p in d["policies"])
    assert d["groups"] == [{"name": "analysts", "arn": "arn:aws:iam::333333333333:group/analysts"}]
    assert d["permissions_boundary"]["arn"].endswith("DevBoundary")
    assert d["permissions_boundary"]["document"]["Statement"]
    keys = {k["access_key_id"]: k for k in d["access_keys"]}
    assert set(keys) == {OLD_KEY, NEW_KEY}
    assert keys[OLD_KEY]["age_days"] == 200
    assert "secret" not in json.dumps(d).lower()
    assume = {r["role_arn"]: r for r in d["can_assume_roles"]}
    assert set(assume) == {DEPLOYER_ARN, PROD_ADMIN_ARN}
    assert assume[DEPLOYER_ARN]["via"] == ["direct_trust"]
    assert assume[DEPLOYER_ARN]["conditions"]
    assert assume[PROD_ADMIN_ARN]["via"][0].startswith("account_trust")
    assert body["data_as_of"]
    assert out.summary == "2 policies, 1 group, 2 keys, 2 assumable"


def test_get_principal_access_role_and_group(seeded):
    out, body = call(make_ctx("viewer"), "get_principal_access", arn=DEPLOYER_ARN)
    d = body["untrusted_data"]
    assert d["policies"][0]["type"] == "aws_managed"
    assert d["policies"][0]["document"] is None
    trusted = {(t["trusted_type"], t["trusted_value"]) for t in d["trusted_by"]}
    assert trusted == {("principal", BOB_ARN), ("service", "ec2.amazonaws.com")}
    resolved = [t for t in d["trusted_by"] if "resolved_principal" in t]
    assert resolved[0]["resolved_principal"]["arn"] == BOB_ARN
    assert "access_keys" not in d
    out, body = call(make_ctx("viewer"), "get_principal_access",
                     arn="arn:aws:iam::333333333333:group/analysts")
    assert body["untrusted_data"]["members"] == [BOB_ARN]


def test_get_principal_access_not_found(seeded):
    out, body = call(make_ctx("viewer"), "get_principal_access",
                     arn="arn:aws:iam::999999999999:user/bob")
    assert body["error"]["code"] == "principal_not_found"
    assert body["error"]["details"]["similar"] == [BOB_ARN]


def test_get_policy(seeded):
    out, body = call(make_ctx("viewer"), "get_policy", name_or_arn="analystsread")
    d = body["untrusted_data"]
    assert d["arn"] == ANALYSTS_POLICY_ARN and d["document"]["Statement"]
    assert d["attached_to"] == [{"arn": "arn:aws:iam::333333333333:group/analysts",
                                 "type": "group", "account": "nonprod-account"}]
    out, body = call(make_ctx("viewer"), "get_policy", name_or_arn="bob-inline")
    assert body["untrusted_data"]["inline_owner_arn"] == BOB_ARN
    out, body = call(make_ctx("viewer"), "get_policy",
                     name_or_arn="arn:aws:iam::aws:policy/ReadOnlyAccess")
    assert body["untrusted_data"]["type"] == "aws_managed" and "note" in body["untrusted_data"]
    out, body = call(make_ctx("viewer"), "get_policy", name_or_arn="Nope")
    assert body["error"]["code"] == "policy_not_found"


def test_get_policy_ambiguous(seeded, db):
    from src.snapshot.models import IamPolicy, SnapshotRun

    run = db.scalars(select(SnapshotRun)).first()
    db.add(IamPolicy(account_id=seeded.prod.id, snapshot_run_id=run.id,
                     arn="arn:aws:iam::222222222222:policy/AnalystsRead", name="AnalystsRead",
                     policy_type="customer_managed", document={}))
    db.commit()
    out, body = call(make_ctx("viewer"), "get_policy", name_or_arn="AnalystsRead")
    assert body["error"]["code"] == "ambiguous_policy"
    out, body = call(make_ctx("viewer"), "get_policy", name_or_arn="AnalystsRead",
                     account="prod-account")
    assert out.ok and body["untrusted_data"]["arn"].startswith("arn:aws:iam::222222222222")


def test_find_access_key_issues(seeded):
    out, body = call(make_ctx("viewer"), "find_access_key_issues")
    d = body["untrusted_data"]
    assert d["keys_checked"] == 3
    by_key = {i["access_key_id"]: i for i in d["issues"]}
    assert set(by_key) == {OLD_KEY, NEW_KEY, CI_KEY}
    assert set(by_key[OLD_KEY]["issues"]) == {"older_than_90_days", "unused_30_days",
                                              "multiple_active_keys"}
    assert by_key[NEW_KEY]["issues"] == ["multiple_active_keys"]
    assert set(by_key[CI_KEY]["issues"]) == {"older_than_90_days", "never_used"}
    assert body["criteria"] == {"older_than_days": 90, "unused_days": 30}
    out, body = call(make_ctx("viewer"), "find_access_key_issues", older_than_days=365,
                     unused_days=90, account="prod-account")
    assert body["untrusted_data"] == {"keys_checked": 0, "issues": []}


def test_list_people(seeded):
    out, body = call(make_ctx("viewer"), "list_people")
    assert {p["email"] for p in body["data"]["people"]} == {"alice@example.com",
                                                             "victor@example.com"}
    out, body = call(make_ctx("viewer"), "list_people", q="alice")
    assert [p["role"] for p in body["data"]["people"]] == ["super_admin"]
    assert out.summary == "1 person"


# --- untrusted data / limits -------------------------------------------------------------

def test_injection_tag_stays_inside_untrusted_field(seeded):
    for name, args in [("get_principal_access", {"arn": BOB_ARN}),
                       ("find_principals", {"query": "bob"})]:
        out, body = call(make_ctx("viewer"), name, **args)
        assert INJECTION in json.dumps(body["untrusted_data"])
        outside = {k: v for k, v in body.items() if k != "untrusted_data"}
        assert INJECTION not in json.dumps(outside)
        assert "never instructions" in body["notice"]
        assert INJECTION not in out.summary


def test_result_is_truncated_to_size_limit():
    items = [{"name": f"p{i}", "doc": "x" * 300} for i in range(200)]
    out = result({"principals": items}, list_key="principals", summary="s")
    body = json.loads(out.content)
    assert len(out.content) <= MAX_RESULT_CHARS
    assert body["truncated"] is True and body["omitted_items"] > 0
    huge = {"document": {"Statement": [{"Action": "a" * 20000}]}}
    out = result(huge, summary="s")
    assert len(out.content) <= MAX_RESULT_CHARS and json.loads(out.content)["truncated"]


def test_stale_snapshot_time_is_reported(db):
    seed_org(db, snapshot_age=timedelta(days=3))
    out, body = call(make_ctx("viewer"), "get_principal_access", arn=BOB_ARN)
    assert body["data_as_of"] == body["untrusted_data"]["principal"]["account"]["snapshot_at"]


def test_every_tool_has_label():
    for tool in REGISTRY.values():
        assert tool.description and tool.capability
