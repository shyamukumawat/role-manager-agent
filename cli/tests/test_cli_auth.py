"""login / logout / whoami / change-password, token refresh and session expiry."""

from __future__ import annotations

import json
import os
import stat

import httpx

SERVER = "https://rolemgr.test"


def test_login_saves_server_and_tokens(run, api, make, config_dir, tokens_in):
    route = api.post("/auth/login").mock(return_value=httpx.Response(200, json=make.tokens()))

    result = run(
        "login",
        "--server",
        SERVER + "/",
        "--email",
        "carol@example.com",
        input="s3cret-password\n",
    )

    assert result.exit_code == 0, result.output
    body = json.loads(route.calls.last.request.content)
    assert body == {"email": "carol@example.com", "password": "s3cret-password", "client": "cli"}
    assert "Authorization" not in route.calls.last.request.headers
    assert "Carol" in result.stdout and "super_admin" in result.stdout
    assert "s3cret-password" not in result.output
    assert json.loads((config_dir / "config.json").read_text()) == {"server": SERVER}
    assert tokens_in() == {"access_token": "access-1", "refresh_token": "refresh-1"}
    mode = stat.S_IMODE(os.stat(config_dir / "tokens.json").st_mode)
    assert mode == 0o600


def test_login_forces_password_change(run, api, make, tokens_in):
    api.post("/auth/login").mock(
        return_value=httpx.Response(
            200,
            json=make.tokens(
                must_change_password=True, person=make.person(must_change_password=True)
            ),
        )
    )
    change = api.post("/auth/change-password").mock(
        side_effect=[
            httpx.Response(422, json=make.error("weak_password", "Password is too short.")),
            httpx.Response(204),
        ]
    )

    result = run(
        "login",
        "--server",
        SERVER,
        "--email",
        "carol@example.com",
        input="temp-pass\nshort\nshort\nlong-enough-password\nlong-enough-password\n",
    )

    assert result.exit_code == 0, result.output
    assert change.call_count == 2
    last = json.loads(change.calls.last.request.content)
    assert last == {"current_password": "temp-pass", "new_password": "long-enough-password"}
    assert change.calls.last.request.headers["Authorization"] == "Bearer access-1"
    assert "must choose a new password" in result.output
    assert "Password is too short." in result.output
    assert "Password changed" in result.output
    for secret in ("temp-pass", "long-enough-password"):
        assert secret not in result.output
    assert tokens_in()["access_token"] == "access-1"


def test_login_invalid_credentials(run, api, make, tokens_in):
    api.post("/auth/login").mock(
        return_value=httpx.Response(
            401, json=make.error("invalid_credentials", "Invalid email or password.")
        )
    )
    result = run("login", "--server", SERVER, "--email", "x@y.com", input="nope\n")
    assert result.exit_code == 1
    assert "Invalid email or password." in result.stderr
    assert "invalid_credentials" in result.stderr
    assert tokens_in() is None


def test_whoami_shows_role_and_capabilities(run, api, make, logged_in):
    me = make.person() | {"capabilities": ["audit.read_all", "people.read"]}
    route = api.get("/me").mock(return_value=httpx.Response(200, json=me))
    result = run("whoami")
    assert result.exit_code == 0, result.output
    assert route.calls.last.request.headers["Authorization"] == "Bearer access-1"
    assert "super_admin" in result.stdout
    assert "audit.read_all" in result.stdout and "people.read" in result.stdout


def test_auto_refresh_on_invalid_token(run, api, make, logged_in, tokens_in):
    me = make.person() | {"capabilities": []}
    me_route = api.get("/me").mock(
        side_effect=[
            httpx.Response(401, json=make.error("invalid_token", "Token expired.")),
            httpx.Response(200, json=me),
        ]
    )
    refresh = api.post("/auth/refresh").mock(
        return_value=httpx.Response(
            200, json=make.tokens(access_token="access-2", refresh_token="refresh-2")
        )
    )

    result = run("whoami")

    assert result.exit_code == 0, result.output
    assert json.loads(refresh.calls.last.request.content) == {"refresh_token": "refresh-1"}
    assert "Authorization" not in refresh.calls.last.request.headers
    assert me_route.calls[1].request.headers["Authorization"] == "Bearer access-2"
    assert tokens_in() == {"access_token": "access-2", "refresh_token": "refresh-2"}


def test_refresh_token_reuse_logs_out(run, api, make, logged_in, tokens_in):
    api.get("/me").mock(
        return_value=httpx.Response(401, json=make.error("invalid_token", "Token expired."))
    )
    api.post("/auth/refresh").mock(
        return_value=httpx.Response(
            401, json=make.error("refresh_token_reused", "Refresh token reuse detected.")
        )
    )
    result = run("whoami")
    assert result.exit_code == 2
    assert "revoked" in result.stderr
    assert "rolemgr login" in result.stderr
    assert tokens_in() is None


def test_invalid_refresh_token_logs_out(run, api, make, logged_in, tokens_in):
    api.get("/people").mock(
        return_value=httpx.Response(401, json=make.error("invalid_token", "Token expired."))
    )
    api.post("/auth/refresh").mock(
        return_value=httpx.Response(
            401, json=make.error("invalid_refresh_token", "Invalid refresh token.")
        )
    )
    result = run("people", "list")
    assert result.exit_code == 2
    assert "expired" in result.stderr
    assert tokens_in() is None


def test_refresh_happens_only_once(run, api, make, logged_in):
    me = api.get("/me").mock(
        return_value=httpx.Response(401, json=make.error("invalid_token", "Login disabled."))
    )
    refresh = api.post("/auth/refresh").mock(
        return_value=httpx.Response(200, json=make.tokens(access_token="access-2"))
    )
    result = run("whoami")
    assert result.exit_code == 1
    assert me.call_count == 2 and refresh.call_count == 1
    assert "Login disabled." in result.stderr


def test_not_logged_in_exit_2(run, api, config_dir):
    result = run("people", "list")
    assert result.exit_code == 2
    assert "No rolemgr server is configured" in result.stderr

    result = run("--server", SERVER, "whoami")
    assert result.exit_code == 2
    assert "not logged in" in result.stderr
    assert "rolemgr login" in result.stderr


def test_logout_revokes_and_clears(run, api, logged_in, tokens_in):
    route = api.post("/auth/logout").mock(return_value=httpx.Response(204))
    result = run("logout")
    assert result.exit_code == 0, result.output
    assert json.loads(route.calls.last.request.content) == {"refresh_token": "refresh-1"}
    assert tokens_in() is None
    assert "Logged out" in result.stdout


def test_logout_clears_even_if_server_fails(run, api, logged_in, tokens_in):
    api.post("/auth/logout").mock(side_effect=httpx.ConnectError("boom"))
    result = run("logout")
    assert result.exit_code == 0, result.output
    assert tokens_in() is None


def test_change_password(run, api, logged_in):
    route = api.post("/auth/change-password").mock(return_value=httpx.Response(204))
    result = run("change-password", input="old-password-1\nnew-password-12\nnew-password-12\n")
    assert result.exit_code == 0, result.output
    assert json.loads(route.calls.last.request.content) == {
        "current_password": "old-password-1",
        "new_password": "new-password-12",
    }
    assert "old-password-1" not in result.output and "new-password-12" not in result.output


def test_password_change_required_hint(run, api, make, logged_in):
    api.get("/people").mock(
        return_value=httpx.Response(
            403, json=make.error("password_change_required", "You must change your password.")
        )
    )
    result = run("people", "list")
    assert result.exit_code == 1
    assert "rolemgr change-password" in result.stderr
