"""Chat API: sessions, messages, cancel, privacy, errors and the credentials flow."""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select
from test_chat_fakes import (
    API,
    HIDDEN_CONTEXT,
    THINKING_MARKER,
    FakeAgent,
    credentials_script,
    install_fake_agent,
    install_no_run,
    new_session,
    parse_sse,
    post,
    read_stream,
)

from src.agent.interface import StoredMessage, TurnResult
from src.audit.models import AuditEvent
from src.chat import runner
from src.chat.models import ChatMessage, ChatSession, ChatTurn, LlmUsage
from src.common.time import utcnow
from src.config import get_settings
from src.db.session import session_scope


@pytest.fixture
def fake_agent(monkeypatch) -> FakeAgent:
    return install_fake_agent(monkeypatch)


@pytest.fixture
def no_run(monkeypatch, fake_agent) -> list:
    return install_no_run(monkeypatch)


def _setting(monkeypatch, name: str, value) -> None:
    monkeypatch.setenv(f"ROLEMGR_{name.upper()}", str(value))
    get_settings.cache_clear()


def _code(r) -> str:
    return r.json()["error"]["code"]


# --- sessions --------------------------------------------------------------------------------

def test_create_session_defaults_and_audit(client, db, login_as, fake_agent):
    user = login_as("viewer")
    s = new_session(client)
    assert s["title"] == "New chat"
    assert s["provider"] == get_settings().llm_provider
    assert s["model"] == get_settings().llm_model
    assert s["status"] == "active"
    assert s["turn_count"] == 0
    assert s["last_message_at"] is None
    assert s["active_turn"] is None
    assert "tool_names" not in s

    row = db.get(ChatSession, uuid.UUID(s["id"]))
    assert row.person_id == user.id
    assert row.tool_names == list(fake_agent.tools)
    audit = db.scalars(select(AuditEvent).where(AuditEvent.action == "chat.session_created")).one()
    assert audit.target_id == s["id"] and audit.actor_person_id == user.id


def test_create_session_with_title_and_validation(client, login_as, fake_agent):
    login_as("viewer")
    assert new_session(client, title="Bob's access")["title"] == "Bob's access"
    r = client.post(f"{API}/chat/sessions", json={"title": "x" * 121})
    assert r.status_code == 422 and _code(r) == "validation_error"


def test_create_session_needs_llm(client, login_as, fake_agent):
    login_as("viewer")
    fake_agent.configured = False
    r = client.post(f"{API}/chat/sessions", json={})
    assert r.status_code == 503 and _code(r) == "llm_not_configured"


def test_unauthenticated(client, fake_agent):
    assert client.get(f"{API}/chat/sessions").status_code == 401


def test_get_patch_list(client, login_as, fake_agent):
    login_as("admin")
    a = new_session(client, title="a")
    b = new_session(client, title="b")
    post(client, a["id"], content="hi")  # a now has the newest activity

    items = client.get(f"{API}/chat/sessions").json()["items"]
    assert [i["id"] for i in items] == [a["id"], b["id"]]

    r = client.patch(f"{API}/chat/sessions/{b['id']}", json={"status": "archived",
                                                            "title": "renamed"})
    assert r.status_code == 200
    assert r.json()["status"] == "archived" and r.json()["title"] == "renamed"
    assert [i["id"] for i in client.get(f"{API}/chat/sessions").json()["items"]] == [a["id"]]
    archived = client.get(f"{API}/chat/sessions", params={"status": "archived"}).json()
    assert [i["id"] for i in archived["items"]] == [b["id"]]

    got = client.get(f"{API}/chat/sessions/{a['id']}").json()
    assert got["turn_count"] == 1 and got["last_message_at"] is not None

    assert client.patch(f"{API}/chat/sessions/{a['id']}", json={"status": "x"}).status_code == 422
    assert client.patch(f"{API}/chat/sessions/{a['id']}", json={"foo": 1}).status_code == 422
    assert client.get(f"{API}/chat/sessions", params={"status": "x"}).status_code == 422


def test_list_pagination(client, login_as, fake_agent):
    login_as("viewer")
    ids = [new_session(client)["id"] for _ in range(5)]
    seen, cursor = [], None
    while True:
        params = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        page = client.get(f"{API}/chat/sessions", params=params).json()
        seen += [i["id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == list(reversed(ids))
    r = client.get(f"{API}/chat/sessions", params={"cursor": "%%%"})
    assert r.status_code == 400 and _code(r) == "invalid_cursor"


def test_bad_session_id_is_422(client, login_as, fake_agent):
    login_as("viewer")
    assert client.get(f"{API}/chat/sessions/not-a-uuid").status_code == 422
    r = client.get(f"{API}/chat/sessions/{uuid.uuid4()}")
    assert r.status_code == 404 and _code(r) == "session_not_found"


def test_sessions_are_private(client, login_as, fake_agent):
    login_as("viewer", email="alice@example.com")
    s = new_session(client)
    post(client, s["id"], content="mine")

    login_as("super_admin", email="root@example.com")  # even a super_admin can't see it
    sid = s["id"]
    calls = [
        client.get(f"{API}/chat/sessions/{sid}"),
        client.patch(f"{API}/chat/sessions/{sid}", json={"title": "x"}),
        client.get(f"{API}/chat/sessions/{sid}/messages"),
        post(client, sid, content="hi"),
        client.post(f"{API}/chat/sessions/{sid}/cancel"),
        client.get(f"{API}/chat/sessions/{sid}/events"),
    ]
    for r in calls:
        assert r.status_code == 404 and _code(r) == "session_not_found", r.text
    assert client.get(f"{API}/chat/sessions").json()["items"] == []


# --- messages --------------------------------------------------------------------------------

def test_post_message_runs_turn(client, db, login_as, fake_agent):
    user = login_as("viewer")
    s = new_session(client)
    r = post(client, s["id"], content="what can bob do?")
    assert r.status_code == 202
    body = r.json()
    assert body["message_seq"] == 1

    turn = db.get(ChatTurn, uuid.UUID(body["turn_id"]))
    assert turn.status == "done" and turn.trigger_message_seq == 1
    assert (turn.input_tokens, turn.output_tokens, turn.cache_read_tokens) == (100, 20, 50)
    assert turn.started_at and turn.finished_at

    ctx, history = fake_agent.run_calls[0]
    assert ctx.user == user and ctx.turn_id == turn.id and ctx.tool_names == fake_agent.tools
    assert [m.role for m in history] == ["user"]
    assert history[0].content[0]["hidden"] is True  # the agent sees hidden blocks

    s2 = client.get(f"{API}/chat/sessions/{s['id']}").json()
    assert s2["title"] == "what can bob do?" and s2["turn_count"] == 1
    assert s2["active_turn"] is None


def test_title_from_first_message_only(client, login_as, fake_agent):
    login_as("viewer")
    s = new_session(client)
    post(client, s["id"], content="  " + "a" * 100)
    post(client, s["id"], content="second")
    assert client.get(f"{API}/chat/sessions/{s['id']}").json()["title"] == "a" * 60
    titled = new_session(client, title="keep me")
    post(client, titled["id"], content="hello")
    assert client.get(f"{API}/chat/sessions/{titled['id']}").json()["title"] == "keep me"


def test_messages_hide_hidden_blocks_and_provider_payload(client, db, login_as, fake_agent):
    login_as("viewer")
    s = new_session(client)
    post(client, s["id"], content="hi")
    r = client.get(f"{API}/chat/sessions/{s['id']}/messages")
    assert r.status_code == 200
    data = r.json()
    assert HIDDEN_CONTEXT not in r.text and THINKING_MARKER not in r.text
    assert "provider_payload" not in r.text
    assert [(m["seq"], m["role"]) for m in data["items"]] == [(1, "user"), (2, "assistant")]
    assert data["items"][0]["content"] == [{"type": "text", "text": "hi"}]
    assert data["items"][1]["content"] == [{"type": "text", "text": "Hello world"}]
    assert data["next_after_seq"] is None
    # ...but both are stored for the agent.
    stored = db.scalars(select(ChatMessage).order_by(ChatMessage.seq)).all()
    assert stored[0].content[0]["hidden"] is True
    assert stored[1].provider_payload["content"][0]["thinking"] == THINKING_MARKER


def test_messages_pagination(client, login_as, fake_agent):
    login_as("viewer")
    s = new_session(client)
    for i in range(3):
        post(client, s["id"], content=f"m{i}")  # 6 messages
    url = f"{API}/chat/sessions/{s['id']}/messages"
    page = client.get(url, params={"limit": 4}).json()
    assert [m["seq"] for m in page["items"]] == [1, 2, 3, 4] and page["next_after_seq"] == 4
    page = client.get(url, params={"after_seq": 4, "limit": 4}).json()
    assert [m["seq"] for m in page["items"]] == [5, 6] and page["next_after_seq"] is None
    assert client.get(url, params={"limit": 0}).status_code == 422
    assert client.get(url, params={"limit": 501}).status_code == 422


@pytest.mark.parametrize("body", [
    {"content": ""},
    {"content": "   "},
    {"content": "x" * 8001},
    {},
    {"content": "hi", "event": {"kind": "connection_result"}},
    {"content": "hi", "extra": 1},
])
def test_post_message_validation(client, login_as, fake_agent, body):
    login_as("viewer")
    s = new_session(client)
    r = post(client, s["id"], **body)
    assert r.status_code == 422 and _code(r) == "validation_error"


def test_post_message_max_length_ok(client, login_as, fake_agent):
    login_as("viewer")
    s = new_session(client)
    assert post(client, s["id"], content="x" * 8000).status_code == 202


def test_turn_in_progress(client, login_as, no_run):
    login_as("viewer")
    s = new_session(client)
    first = post(client, s["id"], content="one").json()
    r = post(client, s["id"], content="two")
    assert r.status_code == 409 and _code(r) == "turn_in_progress"
    assert r.json()["error"]["details"]["turn_id"] == first["turn_id"]
    active = client.get(f"{API}/chat/sessions/{s['id']}").json()["active_turn"]
    assert active == {"id": first["turn_id"], "status": "queued"}


def test_session_archived(client, login_as, fake_agent):
    login_as("viewer")
    s = new_session(client)
    client.patch(f"{API}/chat/sessions/{s['id']}", json={"status": "archived"})
    r = post(client, s["id"], content="hi")
    assert r.status_code == 409 and _code(r) == "session_archived"


def test_session_full(client, login_as, fake_agent, monkeypatch):
    _setting(monkeypatch, "chat_max_turns_per_session", 2)
    login_as("viewer")
    s = new_session(client)
    assert post(client, s["id"], content="1").status_code == 202
    assert post(client, s["id"], content="2").status_code == 202
    r = post(client, s["id"], content="3")
    assert r.status_code == 409 and _code(r) == "session_full"


def test_post_needs_llm(client, login_as, fake_agent):
    login_as("viewer")
    s = new_session(client)
    fake_agent.configured = False
    r = post(client, s["id"], content="hi")
    assert r.status_code == 503 and _code(r) == "llm_not_configured"


def test_budget_exceeded(client, db, login_as, fake_agent, monkeypatch):
    _setting(monkeypatch, "chat_daily_token_budget", 1000)
    user = login_as("viewer")
    s = new_session(client)
    now = utcnow()
    db.add_all([
        LlmUsage(person_id=user.id, provider="fake", model="m", input_tokens=600,
                 output_tokens=300, cache_read_tokens=100_000, created_at=now),
        # yesterday's and other people's usage don't count
        LlmUsage(person_id=user.id, provider="fake", model="m", input_tokens=10_000,
                 created_at=now - timedelta(days=1, hours=1)),
        LlmUsage(person_id=uuid.uuid4(), provider="fake", model="m", input_tokens=10_000,
                 created_at=now),
    ])
    db.commit()
    assert post(client, s["id"], content="ok, 900 used").status_code == 202  # +120 -> 1020

    r = post(client, s["id"], content="over budget")
    assert r.status_code == 429 and _code(r) == "budget_exceeded"
    details = r.json()["error"]["details"]
    assert details["limit"] == 1000 and details["used"] == 1020
    assert details["resets_at"].endswith("T00:00:00Z")

    _setting(monkeypatch, "chat_daily_token_budget", 0)  # 0 = no budget
    assert post(client, s["id"], content="unlimited").status_code == 202


def test_rate_limited(client, db, login_as, fake_agent):
    user = login_as("viewer")
    s = new_session(client)
    for i in range(10):
        db.add(ChatTurn(session_id=uuid.UUID(s["id"]), person_id=user.id, status="done",
                        trigger_message_seq=i))
    db.commit()
    r = post(client, s["id"], content="hi")
    assert r.status_code == 429 and _code(r) == "rate_limited"


def test_rate_limit_window_is_one_minute(client, db, login_as, fake_agent):
    user = login_as("viewer")
    s = new_session(client)
    old = utcnow() - timedelta(minutes=2)
    for i in range(10):
        db.add(ChatTurn(session_id=uuid.UUID(s["id"]), person_id=user.id, status="done",
                        trigger_message_seq=i, created_at=old))
    for i in range(9):
        db.add(ChatTurn(session_id=uuid.UUID(s["id"]), person_id=user.id, status="done",
                        trigger_message_seq=i))
    db.commit()
    assert post(client, s["id"], content="10th in the last minute").status_code == 202
    assert post(client, s["id"], content="11th").status_code == 429


# --- cancel ----------------------------------------------------------------------------------

def test_cancel_without_turn(client, login_as, fake_agent):
    login_as("viewer")
    s = new_session(client)
    r = client.post(f"{API}/chat/sessions/{s['id']}/cancel")
    assert r.status_code == 409 and _code(r) == "no_active_turn"
    post(client, s["id"], content="hi")  # finished turn: still nothing to cancel
    assert _code(client.post(f"{API}/chat/sessions/{s['id']}/cancel")) == "no_active_turn"


def test_cancel_queued_turn(client, db, login_as, fake_agent, no_run):
    user = login_as("viewer")
    s = new_session(client)
    turn_id = post(client, s["id"], content="hi").json()["turn_id"]
    r = client.post(f"{API}/chat/sessions/{s['id']}/cancel")
    assert r.status_code == 202 and r.json() == {"turn_id": turn_id}

    runner.run_turn_job(uuid.UUID(turn_id), user)  # the worker picks it up later
    db.expire_all()
    assert db.get(ChatTurn, uuid.UUID(turn_id)).status == "cancelled"
    assert fake_agent.run_calls == []  # never reached the LLM
    events = parse_sse(read_stream(client, s["id"])[0])
    assert events[-1]["event"] == "turn_finished"
    assert events[-1]["data"]["status"] == "cancelled"


def test_cancel_running_turn_via_io(client, db, login_as, fake_agent):
    """The agent sees cancel_requested through io.cancelled() between steps."""
    login_as("viewer")
    s = new_session(client)

    def script(ctx, history, io):
        assert io.cancelled() is False
        with session_scope() as d:  # what POST /cancel does while the turn runs
            d.get(ChatTurn, ctx.turn_id).cancel_requested = True
        assert io.cancelled() is True
        return TurnResult(status="cancelled")

    fake_agent.script = script
    turn_id = post(client, s["id"], content="hi").json()["turn_id"]
    db.expire_all()
    assert db.get(ChatTurn, uuid.UUID(turn_id)).status == "cancelled"


# --- credentials flow ------------------------------------------------------------------------

def test_credentials_flow(client, db, login_as, fake_agent):
    login_as("super_admin")
    s = new_session(client)
    sid = s["id"]
    fake_agent.script = credentials_script
    first = post(client, sid, content="help me connect AWS").json()

    assert client.get(f"{API}/chat/sessions/{sid}").json()["active_turn"] == {
        "id": first["turn_id"], "status": "awaiting_input"}
    events = parse_sse(read_stream(client, sid)[0])  # closes: awaiting_input is not running
    req = next(e for e in events if e["event"] == "credentials_request")
    assert req["data"]["request_id"] == "req-1" and req["data"]["turn_id"] == first["turn_id"]
    assert events[-1]["event"] == "turn_finished"
    assert events[-1]["data"]["status"] == "awaiting_input"

    # A secret smuggled into the event is rejected (agent's validation), nothing is stored.
    bad = {"kind": "connection_result", "request_id": "req-1", "connection_name": "my-account",
           "ok": True, "connection_id": str(uuid.uuid4()), "secret_access_key": "abc/123"}
    r = post(client, sid, event=bad)
    assert r.status_code == 422 and _code(r) == "invalid_event"
    db.expire_all()
    assert db.get(ChatTurn, uuid.UUID(first["turn_id"])).status == "awaiting_input"
    assert "abc/123" not in client.get(f"{API}/chat/sessions/{sid}/messages").text
    r = post(client, sid, event={"kind": "something_else"})
    assert r.status_code == 422 and _code(r) == "invalid_event"

    # The real result continues the guide in a new turn and closes the waiting one.
    fake_agent.script = lambda ctx, history, io: TurnResult(status="done")
    good = {k: v for k, v in bad.items() if k != "secret_access_key"}
    r = post(client, sid, event=good)
    assert r.status_code == 202
    db.expire_all()
    assert db.get(ChatTurn, uuid.UUID(first["turn_id"])).status == "done"
    assert db.get(ChatTurn, uuid.UUID(r.json()["turn_id"])).status == "done"
    last = client.get(f"{API}/chat/sessions/{sid}/messages").json()["items"][-1]
    assert last["role"] == "event"
    assert last["content"] == [{"type": "event", **good}]
    assert fake_agent.run_calls[-1][1][-1].role == "event"


def test_event_validation_is_delegated_to_the_agent(client, login_as, fake_agent):
    """chat-api passes the raw event to build_user_message; allowed kinds/keys are agent-core's
    job (src.agent.build_user_message raises ValidationFailed(code="invalid_event"))."""
    login_as("super_admin")
    s = new_session(client)
    ev = {"kind": "connection_result", "request_id": "r", "connection_name": "n", "ok": False,
          "connection_id": None, "error_code": "user_cancelled"}
    assert post(client, s["id"], event=ev).status_code == 202
    call = fake_agent.build_calls[-1]
    assert call["event"] == ev and call["text"] is None
    assert call["ctx"].session_id == uuid.UUID(s["id"])


def test_cancel_awaiting_input(client, db, login_as, fake_agent):
    login_as("super_admin")
    s = new_session(client)
    fake_agent.script = credentials_script
    turn_id = post(client, s["id"], content="connect").json()["turn_id"]
    r = client.post(f"{API}/chat/sessions/{s['id']}/cancel")
    assert r.status_code == 202 and r.json()["turn_id"] == turn_id
    db.expire_all()
    assert db.get(ChatTurn, uuid.UUID(turn_id)).status == "cancelled"
    assert client.get(f"{API}/chat/sessions/{s['id']}").json()["active_turn"] is None


# --- runner robustness -----------------------------------------------------------------------

def _boom(ctx, history, io):
    io.emit("text_delta", {"text": "partial"})
    raise RuntimeError("kaboom")


@pytest.mark.parametrize("script", [_boom, lambda ctx, h, io: "not a TurnResult",
                                    lambda ctx, h, io: TurnResult(status="running")])
def test_agent_errors_fail_the_turn(client, db, login_as, fake_agent, script):
    user = login_as("viewer")
    s = new_session(client)
    fake_agent.script = script
    turn_id = post(client, s["id"], content="hi").json()["turn_id"]
    db.expire_all()
    turn = db.get(ChatTurn, uuid.UUID(turn_id))
    assert turn.status == "failed" and turn.error_code == "internal_error"
    audit = db.scalars(select(AuditEvent).where(AuditEvent.action == "chat.turn_failed")).one()
    assert audit.target_id == turn_id and audit.actor_person_id == user.id
    assert audit.details == {"error_code": "internal_error"}
    events = parse_sse(read_stream(client, s["id"])[0])
    assert events[-1]["event"] == "turn_finished"
    assert events[-1]["data"]["error_code"] == "internal_error"
    # the session is usable again
    fake_agent.script = lambda ctx, h, io: TurnResult(status="done")
    assert post(client, s["id"], content="again").status_code == 202


def test_agent_reported_failure_is_audited(client, db, login_as, fake_agent):
    login_as("viewer")
    s = new_session(client)
    fake_agent.script = lambda ctx, h, io: TurnResult(
        status="failed", error_code="llm_unavailable", error_message="provider down")
    post(client, s["id"], content="hi")
    events = parse_sse(read_stream(client, s["id"])[0])
    assert events[-1]["data"] == {"turn_id": events[-1]["data"]["turn_id"], "status": "failed",
                                  "error_code": "llm_unavailable",
                                  "error_message": "provider down",
                                  "usage": {"input_tokens": 0, "output_tokens": 0}}
    audit = db.scalars(select(AuditEvent).where(AuditEvent.action == "chat.turn_failed")).one()
    assert audit.details == {"error_code": "llm_unavailable"}


def test_history_is_replayed_in_order(client, login_as, fake_agent):
    login_as("viewer")
    s = new_session(client)
    post(client, s["id"], content="one")

    def script(ctx, history, io):
        io.append_message(StoredMessage(role="assistant", content=[{"type": "text", "text": "2"}]))
        return TurnResult(status="done")

    fake_agent.script = script
    post(client, s["id"], content="two")
    history = fake_agent.run_calls[-1][1]
    assert [m.role for m in history] == ["user", "assistant", "user"]
    assert history[1].provider_payload["content"][0]["thinking"] == THINKING_MARKER
