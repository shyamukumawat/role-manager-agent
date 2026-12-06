"""The secure credentials flow: the secret goes to POST /connections and nowhere else."""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from chat_helpers import CONN_ID, REQ_ID, SID, TID, TID2, ev, session, simple_turn, stream

from rolemgr_cli.chat import credentials

SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
KEY_ID = "AKIAIOSFODNN7EXAMPLE"
EVENTS = f"/chat/sessions/{SID}/events"
MESSAGES = f"/chat/sessions/{SID}/messages"


def _request_turn():
    return [
        ev(1, "turn_started"),
        ev(2, "text_delta", text="I'll help you connect your AWS account."),
        ev(
            3,
            "credentials_request",
            request_id=REQ_ID,
            provider="aws",
            connection_name="prod-account",
            connection_type="aws_account",
            message="Paste the access key of the rolemgr-broker user.",
        ),
        ev(4, "turn_finished", status="awaiting_input", usage={}),
    ]


@pytest.fixture
def flow(api):
    api.post("/chat/sessions").mock(return_value=httpx.Response(201, json=session()))
    messages = api.post(MESSAGES).mock(
        side_effect=[
            httpx.Response(202, json={"turn_id": TID, "message_seq": 1}),
            httpx.Response(202, json={"turn_id": TID2, "message_seq": 4}),
        ]
    )
    events = api.get(EVENTS).mock(
        side_effect=[
            stream(*_request_turn()),
            stream(*simple_turn(TID2, start=5, text="Connected! Discovering accounts now.")),
        ]
    )
    return messages, events


@pytest.fixture
def tty(monkeypatch):
    """A TTY with mocked prompts. ``prompts.hidden`` records the hidden-prompt labels."""
    asked: dict[str, list[str]] = {"visible": [], "hidden": []}
    monkeypatch.setattr(credentials, "stdin_is_tty", lambda: True)

    def visible(label):
        asked["visible"].append(label)
        return f"  {KEY_ID} "

    def hidden(label):
        asked["hidden"].append(label)
        return SECRET

    monkeypatch.setattr(credentials, "prompt_visible", visible)
    monkeypatch.setattr(credentials, "prompt_hidden", hidden)
    return asked


def _event_body(messages_route) -> dict:
    return json.loads(messages_route.calls[1].request.content)


def test_credentials_flow_end_to_end(run, api, make, logged_in, flow, tty, caplog):
    caplog.set_level(logging.DEBUG)
    messages, events = flow
    conns = api.post("/connections").mock(
        return_value=httpx.Response(
            201,
            json={
                "connection": make.connection(id=CONN_ID, name="prod-account", type="aws_account"),
                "discovery_job_id": "0193a5b0-0000-7000-8000-0000000000b1",
            },
        )
    )
    result = run("chat", "-m", "connect my aws account")
    assert result.exit_code == 0, result.output

    # The keys were asked for: the access key visibly, the secret through the hidden prompt.
    assert tty["visible"] == ["AWS Access Key ID"]
    assert len(tty["hidden"]) == 1 and "Secret Access Key" in tty["hidden"][0]

    # POST /connections got the Phase 1 body.
    assert json.loads(conns.calls.last.request.content) == {
        "provider": "aws",
        "name": "prod-account",
        "type": "aws_account",
        "auth_method": "access_key",
        "credentials": {"access_key_id": KEY_ID, "secret_access_key": SECRET},
    }

    # The chat got a connection_result event with only the allowed keys.
    assert _event_body(messages) == {
        "event": {
            "kind": "connection_result",
            "request_id": REQ_ID,
            "connection_name": "prod-account",
            "ok": True,
            "connection_id": CONN_ID,
            "error_code": None,
        }
    }

    # ...and the new turn was rendered.
    assert "Paste the access key of the rolemgr-broker user." in result.stdout
    assert "Connected! Discovering accounts now." in result.stdout
    assert events.calls[1].request.url.params["after_seq"] == "4"

    # The secret appears ONLY in the POST /connections body.
    for call in api.calls:
        req = call.request
        where = f"{req.method} {req.url.path}"
        assert SECRET not in str(req.url), where
        assert all(SECRET not in v for v in req.headers.values()), where
        if req.url.path.endswith("/connections"):
            continue
        assert SECRET not in req.content.decode(), where
    assert SECRET not in result.stdout
    assert SECRET not in result.stderr
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    ("status", "code"),
    [(422, "credentials_invalid"), (422, "assume_role_failed"), (409, "connection_name_taken")],
)
def test_credentials_flow_connection_error(run, api, make, logged_in, flow, tty, status, code):
    messages, _ = flow
    api.post("/connections").mock(
        return_value=httpx.Response(
            status, json=make.error(code, "AWS rejected the key", {"aws_error_code": "X"})
        )
    )
    result = run("chat", "-m", "connect my aws account")
    assert result.exit_code == 0, result.output
    event = _event_body(messages)["event"]
    assert event["ok"] is False and event["error_code"] == code
    assert event["connection_id"] is None
    assert "AWS rejected the key" in result.stderr
    assert SECRET not in result.output
    assert SECRET not in json.dumps(event)


def test_credentials_flow_ctrl_c_sends_user_cancelled(run, api, logged_in, flow, tty, monkeypatch):
    messages, _ = flow
    conns = api.post("/connections")

    def interrupted(_label):
        raise KeyboardInterrupt

    monkeypatch.setattr(credentials, "prompt_hidden", interrupted)
    result = run("chat", "-m", "connect my aws account")
    assert result.exit_code == 0, result.output
    assert not conns.called
    event = _event_body(messages)["event"]
    assert event["ok"] is False and event["error_code"] == "user_cancelled"
    assert "No credentials were sent" in result.stdout


def test_credentials_flow_without_tty(run, api, logged_in, flow, monkeypatch):
    messages, _ = flow
    conns = api.post("/connections")
    monkeypatch.setattr(credentials, "stdin_is_tty", lambda: False)

    def never(_label):
        raise AssertionError("must not prompt without a TTY")

    monkeypatch.setattr(credentials, "prompt_visible", never)
    monkeypatch.setattr(credentials, "prompt_hidden", never)
    result = run("chat", "-m", "connect my aws account")
    assert result.exit_code == 0, result.output
    assert not conns.called
    assert "regular terminal" in result.stdout
    event = _event_body(messages)["event"]
    assert event == {
        "kind": "connection_result",
        "request_id": REQ_ID,
        "connection_name": "prod-account",
        "ok": False,
        "connection_id": None,
        "error_code": "user_cancelled",
    }


def test_real_stdin_under_cli_runner_is_not_a_tty(run, api, logged_in, flow):
    """Without mocks, CliRunner's stdin isn't a TTY, so the flow never prompts."""
    messages, _ = flow
    result = run("chat", "-m", "connect my aws account")
    assert result.exit_code == 0, result.output
    assert _event_body(messages)["event"]["error_code"] == "user_cancelled"


def test_cancelled_turn_does_not_start_credentials_flow(run, api, logged_in, tty):
    api.post("/chat/sessions").mock(return_value=httpx.Response(201, json=session()))
    messages = api.post(MESSAGES).mock(
        return_value=httpx.Response(202, json={"turn_id": TID, "message_seq": 1})
    )
    turn = _request_turn()
    api.get(EVENTS).mock(return_value=stream(*turn[:3], ev(4, "turn_finished", status="cancelled")))
    result = run("chat", "-m", "connect")
    assert result.exit_code == 1
    assert messages.call_count == 1
    assert tty["hidden"] == []


def test_connection_result_only_has_allowed_keys():
    req = {"request_id": REQ_ID, "connection_name": "x", "message": "m", "provider": "aws"}
    event = credentials.connection_result(req, ok=True, connection_id="c", secret_access_key="s")
    assert set(event) == {
        "kind",
        "request_id",
        "connection_name",
        "ok",
        "connection_id",
        "error_code",
    }


def test_resume_awaiting_credentials_reads_back_bounded(run, api, make, logged_in, tty):
    api.get(f"/chat/sessions/{SID}").mock(
        return_value=httpx.Response(
            200,
            json=session(active_turn={"id": TID, "status": "awaiting_input"}, last_event_seq=4),
        )
    )
    api.get(MESSAGES).mock(
        return_value=httpx.Response(200, json={"items": [], "next_after_seq": None})
    )
    messages = api.post(MESSAGES).mock(
        return_value=httpx.Response(202, json={"turn_id": TID2, "message_seq": 4})
    )
    events = api.get(EVENTS).mock(
        side_effect=[
            stream(*_request_turn()),
            stream(*simple_turn(TID2, start=5, text="Connected!")),
        ]
    )
    api.post("/connections").mock(
        return_value=httpx.Response(
            201, json={"connection": make.connection(id=CONN_ID), "discovery_job_id": "j"}
        )
    )
    result = run("chat", "--session", SID, input="/exit\n")
    assert result.exit_code == 0, result.output
    assert "waiting for AWS credentials" in result.stdout
    assert events.calls[0].request.url.params["after_seq"] == "0"
    event = json.loads(messages.calls.last.request.content)["event"]
    assert event["ok"] is True and event["request_id"] == REQ_ID
    assert "Connected!" in result.stdout
    assert SECRET not in result.output
