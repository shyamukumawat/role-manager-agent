"""connections, accounts, jobs, environments, env-rules and audit commands."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import respx

CID = "0193a5b0-0000-7000-8000-0000000000c1"
AID = "0193a5b0-0000-7000-8000-0000000000a1"
JID = "0193a5b0-0000-7000-8000-0000000000b1"
EID = "0193a5b0-0000-7000-8000-0000000000e1"


def _ago(**delta) -> str:
    return (datetime.now(UTC) - timedelta(**delta)).isoformat().replace("+00:00", "Z")


SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


# ------------------------------------------------------------------ connections


def test_connections_add_prompts_hidden_secret(run, api, make, logged_in):
    route = api.post("/connections").mock(
        return_value=httpx.Response(
            201, json={"connection": make.connection(), "discovery_job_id": JID}
        )
    )
    result = run(
        "connections",
        "add",
        "--name",
        "example-org",
        "--type",
        "aws_org",
        "--region",
        "eu-west-1",
        input=f"AKIAEXAMPLE7XQZ\n{SECRET}\n",
    )
    assert result.exit_code == 0, result.output
    body = json.loads(route.calls.last.request.content)
    assert body == {
        "provider": "aws",
        "name": "example-org",
        "type": "aws_org",
        "auth_method": "access_key",
        "credentials": {"access_key_id": "AKIAEXAMPLE7XQZ", "secret_access_key": SECRET},
        "region": "eu-west-1",
    }
    assert SECRET not in result.output
    assert "AKIA…7XQZ" in result.stdout
    assert JID in result.stdout


def test_connections_add_from_env_with_wait(run, api, make, logged_in, monkeypatch):
    monkeypatch.setenv("ROLEMGR_AWS_ACCESS_KEY_ID", "AKIAENV")
    monkeypatch.setenv("ROLEMGR_AWS_SECRET_ACCESS_KEY", SECRET)
    route = api.post("/connections").mock(
        return_value=httpx.Response(
            201, json={"connection": make.connection(type="aws_account"), "discovery_job_id": JID}
        )
    )
    api.get(f"/jobs/{JID}").mock(
        side_effect=[
            httpx.Response(200, json=make.job(status="running")),
            httpx.Response(
                200,
                json=make.job(
                    status="done",
                    result={"accounts_found": 3, "accounts_new": 3, "snapshots_queued": 3},
                ),
            ),
        ]
    )
    result = run(
        "connections",
        "add",
        "--name",
        "acct",
        "--type",
        "aws_account",
        "--read-role",
        "R",
        "--write-role",
        "W",
        "--wait",
    )
    assert result.exit_code == 0, result.output
    body = json.loads(route.calls.last.request.content)
    assert body["credentials"] == {"access_key_id": "AKIAENV", "secret_access_key": SECRET}
    assert body["read_role_name"] == "R" and body["write_role_name"] == "W"
    assert "region" not in body
    assert SECRET not in result.output
    assert "accounts_found=3" in result.stdout


def test_connections_add_assume_role_failed(run, api, make, logged_in, monkeypatch):
    monkeypatch.setenv("ROLEMGR_AWS_ACCESS_KEY_ID", "AKIAENV")
    monkeypatch.setenv("ROLEMGR_AWS_SECRET_ACCESS_KEY", SECRET)
    api.post("/connections").mock(
        return_value=httpx.Response(
            422,
            json=make.error(
                "assume_role_failed",
                "Could not assume the read role.",
                {
                    "role_arn": "arn:aws:iam::111111111111:role/RoleManagerRead",
                    "aws_error_code": "AccessDenied",
                },
            ),
        )
    )
    result = run("connections", "add", "--name", "x1", "--type", "aws_org")
    assert result.exit_code == 1
    assert "Could not assume the read role." in result.stderr
    assert "role_arn: arn:aws:iam::111111111111:role/RoleManagerRead" in result.stderr
    assert SECRET not in result.output


def test_connections_resolve_name_and_actions(run, api, make, logged_in):
    api.get("/connections").mock(
        return_value=httpx.Response(200, json={"items": [make.connection()], "next_cursor": None})
    )
    patch = api.patch(f"/connections/{CID}").mock(
        return_value=httpx.Response(200, json=make.connection(status="disabled"))
    )
    discover = api.post(f"/connections/{CID}/discover").mock(
        return_value=httpx.Response(202, json={"job_id": JID})
    )
    result = run("connections", "disable", "example-org")
    assert result.exit_code == 0, result.output
    assert json.loads(patch.calls.last.request.content) == {"status": "disabled"}

    result = run("connections", "discover", "example-org")
    assert result.exit_code == 0, result.output
    assert discover.called and JID in result.stdout

    result = run("connections", "show", "nope")
    assert result.exit_code == 1
    assert "No connection named 'nope'" in result.stderr


def test_connections_rotate_never_prints_secret(run, api, make, logged_in):
    route = api.post(f"/connections/{CID}/rotate-credentials").mock(
        return_value=httpx.Response(200, json=make.connection(key_hint="AKIA…NEW1"))
    )
    result = run("connections", "rotate", CID, input=f"AKIANEW1\n{SECRET}\n")
    assert result.exit_code == 0, result.output
    assert json.loads(route.calls.last.request.content) == {
        "access_key_id": "AKIANEW1",
        "secret_access_key": SECRET,
    }
    assert SECRET not in result.output


def test_connections_verify_failure_exits_1(run, api, make, logged_in):
    api.post(f"/connections/{CID}/verify").mock(
        return_value=httpx.Response(
            200, json=make.connection(status="error", last_error="AccessDenied on AssumeRole")
        )
    )
    result = run("connections", "verify", CID)
    assert result.exit_code == 1
    assert "AccessDenied on AssumeRole" in result.stdout


# ------------------------------------------------------------------ jobs


def test_jobs_wait_success(run, api, make, logged_in):
    route = api.get(f"/jobs/{JID}").mock(
        side_effect=[
            httpx.Response(200, json=make.job(status="queued")),
            httpx.Response(200, json=make.job(status="running", attempts=1)),
            httpx.Response(
                200, json=make.job(status="done", attempts=1, result={"accounts_found": 3})
            ),
        ]
    )
    result = run("jobs", "wait", JID)
    assert result.exit_code == 0, result.output
    assert route.call_count == 3
    assert "finished" in result.stdout


def test_jobs_wait_failure(run, api, make, logged_in):
    api.get(f"/jobs/{JID}").mock(
        return_value=httpx.Response(
            200, json=make.job(status="failed", attempts=3, last_error="AccessDenied")
        )
    )
    result = run("jobs", "wait", JID)
    assert result.exit_code == 1
    assert "Job failed" in result.stderr and "AccessDenied" in result.stderr

    result = run("--json", "jobs", "wait", JID)
    assert result.exit_code == 1
    assert json.loads(result.stdout)["status"] == "failed"


def test_jobs_wait_timeout(run, api, make, logged_in):
    api.get(f"/jobs/{JID}").mock(return_value=httpx.Response(200, json=make.job()))
    result = run("jobs", "wait", JID, "--timeout", "0")
    assert result.exit_code == 1
    assert "Timed out" in result.stderr


def test_jobs_show_not_found(run, api, make, logged_in):
    api.get(f"/jobs/{JID}").mock(
        return_value=httpx.Response(404, json=make.error("job_not_found", "Job not found."))
    )
    result = run("jobs", "show", JID)
    assert result.exit_code == 1 and "Job not found." in result.stderr


# ------------------------------------------------------------------ accounts


def test_accounts_list_rendering(run, api, make, logged_in):
    route = api.get("/accounts").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    make.account(
                        id="0193a5b0-0000-7000-8000-0000000000a0",
                        name="mgmt-account",
                        external_id="111111111111",
                        environment_name="prod",
                        risk_level="critical",
                        environment_source="manual",
                        is_management=True,
                        last_snapshot_at=_ago(minutes=12),
                    ),
                    make.account(),
                    make.account(
                        id="0193a5b0-0000-7000-8000-0000000000a2",
                        name="sandbox",
                        external_id="333333333333",
                        environment_id=None,
                        environment_name=None,
                        risk_level=None,
                        environment_source="unclassified",
                    ),
                ],
                "next_cursor": None,
            },
        )
    )
    result = run("accounts", "list", "--environment", "prod")
    assert result.exit_code == 0, result.output
    assert route.calls.last.request.url.params["environment"] == "prod"
    out = result.stdout
    for text in (
        "mgmt-account",
        "111111111111",
        "prod",
        "critical",
        "manual",
        "★",
        "nonprod-account",
        "nonprod",
        "medium",
        "rule",
        "unclassified",
        "never",
    ):
        assert text in out, text
    assert "12 min ago" in out


def test_accounts_list_by_connection_name(run, api, make, logged_in):
    api.get("/connections").mock(
        return_value=httpx.Response(200, json={"items": [make.connection()], "next_cursor": None})
    )
    route = api.get("/accounts").mock(
        return_value=httpx.Response(200, json={"items": [], "next_cursor": None})
    )
    result = run("accounts", "list", "--connection", "example-org")
    assert result.exit_code == 0, result.output
    assert route.calls.last.request.url.params["connection_id"] == CID
    assert "No accounts found." in result.stdout


def test_accounts_set_env_and_refresh(run, api, make, logged_in):
    api.get("/accounts").mock(
        return_value=httpx.Response(200, json={"items": [make.account()], "next_cursor": None})
    )
    patch = api.patch(f"/accounts/{AID}").mock(
        return_value=httpx.Response(
            200, json=make.account(environment_name="prod", environment_source="manual")
        )
    )
    refresh = api.post(f"/accounts/{AID}/refresh").mock(
        return_value=httpx.Response(202, json={"job_id": JID})
    )
    api.get(f"/jobs/{JID}").mock(
        return_value=httpx.Response(
            200, json=make.job(type="snapshot.account", status="done", result={"principals": 12})
        )
    )

    result = run("accounts", "set-env", "nonprod-account", "prod")
    assert result.exit_code == 0, result.output
    assert json.loads(patch.calls.last.request.content) == {"environment": "prod"}
    assert "manually" in result.stdout

    result = run("accounts", "set-env", "222222222222", "none")
    assert result.exit_code == 0, result.output
    assert json.loads(patch.calls.last.request.content) == {"environment": None}

    result = run("accounts", "refresh", AID, "--wait")
    assert result.exit_code == 0, result.output
    assert refresh.called and "principals=12" in result.stdout


def test_accounts_principals(run, api, make, logged_in):
    route = api.get(f"/accounts/{AID}/principals").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "0193a5b0-0000-7000-8000-000000000f01",
                        "arn": "arn:aws:iam::222222222222:user/bob",
                        "name": "bob",
                        "principal_type": "user",
                        "path": "/",
                        "tags": {"team": "data"},
                        "permission_boundary_arn": None,
                        "is_service_linked": False,
                        "aws_created_at": "2025-01-01T00:00:00Z",
                        "last_used_at": None,
                        "attached_policies": ["ReadOnlyAccess"],
                        "groups": ["analysts"],
                        "access_keys": [
                            {
                                "access_key_id": "AKIA...12",
                                "status": "Active",
                                "aws_created_at": "2025-01-01T00:00:00Z",
                                "last_used_at": None,
                            }
                        ],
                    }
                ],
                "next_cursor": None,
            },
        )
    )
    result = run("accounts", "principals", AID, "--type", "user", "--q", "ri")
    assert result.exit_code == 0, result.output
    params = route.calls.last.request.url.params
    assert params["type"] == "user" and params["q"] == "ri"
    assert "bob" in result.stdout and "ReadOnlyAccess" in result.stdout
    assert "1/1 active" in result.stdout


# ------------------------------------------------------------------ environments & rules


def _env(**over):
    e = {
        "id": EID,
        "name": "prod",
        "risk_level": "critical",
        "description": "Production",
        "account_count": 2,
        "created_at": "2026-12-06T10:00:00Z",
    }
    e.update(over)
    return e


def test_environments_crud(run, api, make, logged_in):
    api.get("/environments").mock(
        return_value=httpx.Response(200, json={"items": [_env()], "next_cursor": None})
    )
    create = api.post("/environments").mock(
        return_value=httpx.Response(201, json=_env(name="staging", risk_level="medium"))
    )
    patch = api.patch(f"/environments/{EID}").mock(
        return_value=httpx.Response(200, json=_env(risk_level="high"))
    )
    delete = api.delete(f"/environments/{EID}").mock(
        side_effect=[
            httpx.Response(409, json=make.error("environment_in_use", "Environment is in use.")),
            httpx.Response(204),
        ]
    )

    result = run("environments", "list")
    assert result.exit_code == 0 and "Production" in result.stdout

    result = run("environments", "add", "staging", "--risk", "medium")
    assert result.exit_code == 0, result.output
    assert json.loads(create.calls.last.request.content) == {
        "name": "staging",
        "risk_level": "medium",
    }

    result = run("environments", "update", "prod", "--risk", "high")
    assert result.exit_code == 0, result.output
    assert json.loads(patch.calls.last.request.content) == {"risk_level": "high"}

    result = run("environments", "remove", "prod", "--yes")
    assert result.exit_code == 1 and "environment_in_use" in result.stderr
    result = run("environments", "remove", "prod", input="y\n")
    assert result.exit_code == 0, result.output
    assert delete.call_count == 2


def test_env_rules_set_from_file(run, api, logged_in, tmp_path):
    rules = [
        {
            "match_type": "name_regex",
            "match_key": None,
            "match_value": ".*-ops$",
            "environment": "prod",
        },
        {
            "match_type": "tag",
            "match_key": "env",
            "match_value": "nonprod",
            "environment": "nonprod",
        },
    ]
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(rules))
    route = api.put("/environment-rules").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "r1",
                        "priority": 0,
                        "match_type": "name_regex",
                        "match_key": None,
                        "match_value": ".*-ops$",
                        "environment_id": EID,
                        "environment_name": "prod",
                    },
                    {
                        "id": "r2",
                        "priority": 1,
                        "match_type": "tag",
                        "match_key": "env",
                        "match_value": "nonprod",
                        "environment_id": "e2",
                        "environment_name": "nonprod",
                    },
                ],
                "next_cursor": None,
                "reclassified": 3,
            },
        )
    )
    result = run("env-rules", "set", "--file", str(path))
    assert result.exit_code == 0, result.output
    assert json.loads(route.calls.last.request.content) == {"rules": rules}
    assert "Reclassified 3" in result.stdout
    assert ".*-ops$" in result.stdout


def test_env_rules_set_bad_file(run, api, logged_in, tmp_path, make):
    path = tmp_path / "rules.json"
    path.write_text('{"not": "a list"}')
    result = run("env-rules", "set", "--file", str(path))
    assert result.exit_code == 1 and "JSON array" in result.stderr

    path.write_text("[")
    result = run("env-rules", "set", "--file", str(path))
    assert result.exit_code == 1 and "not valid JSON" in result.stderr

    path.write_text('[{"match_type":"name_regex","match_value":"(","environment":"prod"}]')
    api.put("/environment-rules").mock(
        return_value=httpx.Response(422, json=make.error("invalid_rule", "Invalid regex."))
    )
    result = run("env-rules", "set", "--file", str(path))
    assert result.exit_code == 1 and "Invalid regex." in result.stderr


def test_env_rules_show(run, api, logged_in):
    api.get("/environment-rules").mock(
        return_value=httpx.Response(200, json={"items": [], "next_cursor": None})
    )
    result = run("env-rules", "show")
    assert result.exit_code == 0 and "No rules" in result.stdout


# ------------------------------------------------------------------ audit


def test_audit_tail(run, api, logged_in):
    route = api.get("/audit").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": 2,
                        "occurred_at": "2026-12-06T10:29:00Z",
                        "actor_type": "person",
                        "actor_person_id": "p",
                        "actor_email": "carol@example.com",
                        "action": "person.created",
                        "target_type": "person",
                        "target_id": "x",
                        "details": {"role": "admin"},
                    },
                    {
                        "id": 1,
                        "occurred_at": "2026-12-06T10:00:00Z",
                        "actor_type": "person",
                        "actor_person_id": "p",
                        "actor_email": "carol@example.com",
                        "action": "auth.login_succeeded",
                        "target_type": None,
                        "target_id": None,
                        "details": {},
                    },
                ],
                "next_cursor": None,
            },
        )
    )
    result = run("audit", "tail", "--action", "person.created", "--limit", "5")
    assert result.exit_code == 0, result.output
    params = route.calls.last.request.url.params
    assert params["action"] == "person.created" and params["limit"] == "5"
    out = result.stdout
    assert out.index("auth.login_succeeded") < out.index("person.created")  # newest last


def test_connections_add_json_wait(run, api, make, logged_in, monkeypatch):
    monkeypatch.setenv("ROLEMGR_AWS_ACCESS_KEY_ID", "AKIAENV")
    monkeypatch.setenv("ROLEMGR_AWS_SECRET_ACCESS_KEY", SECRET)
    api.post("/connections").mock(
        return_value=httpx.Response(
            201, json={"connection": make.connection(), "discovery_job_id": JID}
        )
    )
    api.get(f"/jobs/{JID}").mock(return_value=httpx.Response(200, json=make.job(status="done")))
    result = run("--json", "connections", "add", "--name", "x1", "--type", "aws_org", "--wait")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["discovery_job_id"] == JID and data["job"]["status"] == "done"
    assert SECRET not in result.output


def test_server_flag_overrides_config(run, api, make, logged_in, config_dir):
    other = "https://other.test"
    (config_dir / "tokens.json").write_text(
        json.dumps({other: {"access_token": "other-access", "refresh_token": "r"}})
    )
    with respx.mock(base_url=other + "/api/v1") as router:
        route = router.get("/me").mock(
            return_value=httpx.Response(200, json=make.person() | {"capabilities": []})
        )
        result = run("--server", other, "whoami")
    assert result.exit_code == 0, result.output
    assert route.calls.last.request.headers["Authorization"] == "Bearer other-access"
