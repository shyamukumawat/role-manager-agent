"""people commands, pagination, --json and error rendering."""

from __future__ import annotations

import json

import httpx

PID = "0193a5b0-0000-7000-8000-0000000000d2"


def test_people_list_table(run, api, make, logged_in):
    route = api.get("/people").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    make.person(),
                    make.person(
                        id=PID,
                        email="alice@example.com",
                        display_name="Alice",
                        role="admin",
                        has_login=False,
                        login_status=None,
                        last_login_at=None,
                    ),
                ],
                "next_cursor": "abc",
            },
        )
    )
    result = run("people", "list", "--role", "admin", "--q", "nam")
    assert result.exit_code == 0, result.output
    params = route.calls.last.request.url.params
    assert params["role"] == "admin" and params["q"] == "nam" and params["limit"] == "50"
    assert "status" not in params
    assert "alice@example.com" in result.stdout
    assert "no login" in result.stdout and "never" in result.stdout
    assert "--all" in result.stdout  # hint that more pages exist


def test_people_list_all_follows_cursor(run, api, make, logged_in):
    route = api.get("/people").mock(
        side_effect=[
            httpx.Response(200, json={"items": [make.person()], "next_cursor": "c1"}),
            httpx.Response(
                200,
                json={
                    "items": [make.person(id=PID, email="alice@example.com")],
                    "next_cursor": None,
                },
            ),
        ]
    )
    result = run("--json", "people", "list", "--all")
    assert result.exit_code == 0, result.output
    assert route.call_count == 2
    assert "cursor" not in route.calls[0].request.url.params
    assert route.calls[1].request.url.params["cursor"] == "c1"
    data = json.loads(result.stdout)
    assert [p["email"] for p in data["items"]] == ["carol@example.com", "alice@example.com"]
    assert data["next_cursor"] is None


def test_json_flag_anywhere_prints_raw_json(run, api, make, logged_in):
    payload = {"items": [make.person()], "next_cursor": None}
    api.get("/people").mock(return_value=httpx.Response(200, json=payload))
    for args in (("--json", "people", "list"), ("people", "list", "--json")):
        result = run(*args)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == payload


def test_people_show_resolves_email(run, api, make, logged_in):
    route = api.get("/people").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    make.person(email="alice.k@example.com"),
                    make.person(id=PID, email="alice@example.com", display_name="Alice"),
                ],
                "next_cursor": None,
            },
        )
    )
    result = run("people", "show", "Alice@example.com")
    assert result.exit_code == 0, result.output
    assert route.calls.last.request.url.params["q"] == "alice@example.com"
    assert PID in result.stdout and "Alice" in result.stdout


def test_people_show_unknown_email(run, api, logged_in):
    api.get("/people").mock(
        return_value=httpx.Response(200, json={"items": [], "next_cursor": None})
    )
    result = run("people", "show", "ghost@example.com")
    assert result.exit_code == 1
    assert "No person with email" in result.stderr


def test_people_show_by_id_404(run, api, make, logged_in):
    api.get(f"/people/{PID}").mock(
        return_value=httpx.Response(404, json=make.error("person_not_found", "Person not found."))
    )
    result = run("people", "show", PID)
    assert result.exit_code == 1
    assert "Person not found." in result.stderr
    assert "(person_not_found)" in result.stderr
    assert result.stdout == ""


def test_people_add_prints_temp_password_once(run, api, make, logged_in):
    route = api.post("/people").mock(
        return_value=httpx.Response(
            201,
            json={
                "person": make.person(
                    id=PID, email="alice@example.com", role="admin", must_change_password=True
                ),
                "temporary_password": "Tmp-Pa55-xyz-123",
            },
        )
    )
    result = run("people", "add", "alice@example.com", "--name", "Alice", "--role", "admin")
    assert result.exit_code == 0, result.output
    assert json.loads(route.calls.last.request.content) == {
        "email": "alice@example.com",
        "display_name": "Alice",
        "role": "admin",
        "create_login": True,
    }
    assert result.output.count("Tmp-Pa55-xyz-123") == 1
    assert "shown only once" in result.stdout
    assert "securely" in result.stdout


def test_people_add_no_login(run, api, make, logged_in):
    route = api.post("/people").mock(
        return_value=httpx.Response(
            201,
            json={
                "person": make.person(id=PID, has_login=False, login_status=None),
                "temporary_password": None,
            },
        )
    )
    result = run(
        "people", "add", "svc@example.com", "--name", "Svc", "--role", "viewer", "--no-login"
    )
    assert result.exit_code == 0, result.output
    assert json.loads(route.calls.last.request.content)["create_login"] is False
    assert "Temporary password" not in result.stdout


def test_people_add_role_not_assignable(run, api, make, logged_in):
    api.post("/people").mock(
        return_value=httpx.Response(
            403,
            json=make.error(
                "role_not_assignable", "You can't assign that role.", {"role": "super_admin"}
            ),
        )
    )
    result = run("people", "add", "x@example.com", "--name", "X", "--role", "super_admin")
    assert result.exit_code == 1
    assert "You can't assign that role." in result.stderr
    assert "role_not_assignable" in result.stderr


def test_set_role_disable_enable(run, api, make, logged_in):
    api.get("/people").mock(
        return_value=httpx.Response(
            200,
            json={"items": [make.person(id=PID, email="alice@example.com")], "next_cursor": None},
        )
    )
    patch = api.patch(f"/people/{PID}").mock(
        return_value=httpx.Response(
            200, json=make.person(id=PID, email="alice@example.com", role="viewer")
        )
    )
    assert run("people", "set-role", "alice@example.com", "viewer").exit_code == 0
    assert json.loads(patch.calls.last.request.content) == {"role": "viewer"}
    assert run("people", "disable", PID).exit_code == 0
    assert json.loads(patch.calls.last.request.content) == {"login_status": "disabled"}
    assert run("people", "enable", PID).exit_code == 0
    assert json.loads(patch.calls.last.request.content) == {"login_status": "active"}


def test_last_super_admin_conflict(run, api, make, logged_in):
    api.patch(f"/people/{PID}").mock(
        return_value=httpx.Response(
            409, json=make.error("last_super_admin", "At least one super admin must remain.")
        )
    )
    result = run("people", "set-role", PID, "admin")
    assert result.exit_code == 1
    assert "At least one super admin must remain." in result.stderr


def test_reset_password_and_revoke_sessions(run, api, make, logged_in):
    api.get(f"/people/{PID}").mock(
        return_value=httpx.Response(200, json=make.person(id=PID, email="alice@example.com"))
    )
    api.post(f"/people/{PID}/reset-password").mock(
        return_value=httpx.Response(200, json={"temporary_password": "Reset-Pw-0001"})
    )
    revoke = api.post(f"/people/{PID}/revoke-sessions").mock(return_value=httpx.Response(204))

    result = run("people", "reset-password", PID)
    assert result.exit_code == 0, result.output
    assert result.output.count("Reset-Pw-0001") == 1

    result = run("people", "revoke-sessions", PID)
    assert result.exit_code == 0, result.output
    assert revoke.called

    result = run("--json", "people", "revoke-sessions", PID)
    assert json.loads(result.stdout) == {"ok": True}


def test_validation_error_details(run, api, make, logged_in):
    api.get("/people").mock(
        return_value=httpx.Response(
            422,
            json=make.error(
                "validation_error",
                "Invalid request.",
                {
                    "errors": [
                        {"loc": ["query", "limit"], "msg": "too big", "type": "less_than_equal"}
                    ]
                },
            ),
        )
    )
    result = run("people", "list")
    assert result.exit_code == 1
    assert "limit: too big" in result.stderr


def test_insufficient_permissions_shows_capability(run, api, make, logged_in):
    api.post("/people").mock(
        return_value=httpx.Response(
            403,
            json=make.error(
                "insufficient_permissions", "Not allowed.", {"required": "app.user.manage"}
            ),
        )
    )
    result = run("people", "add", "a@b.com", "--name", "A", "--role", "viewer")
    assert result.exit_code == 1
    assert "app.user.manage" in result.stderr


def test_non_json_error_body(run, api, logged_in):
    api.get("/people").mock(return_value=httpx.Response(502, text="Bad Gateway"))
    result = run("people", "list")
    assert result.exit_code == 1
    assert "Bad Gateway" in result.stderr and "http_502" in result.stderr


def test_connection_refused(run, api, logged_in):
    api.get("/people").mock(side_effect=httpx.ConnectError("refused"))
    result = run("people", "list")
    assert result.exit_code == 1
    assert "Could not connect" in result.stderr
