"""Event stream (SSE), TurnIO delta batching, and startup crash recovery."""

import threading
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_chat_fakes import (
    API,
    FakeAgent,
    install_fake_agent,
    install_no_run,
    new_session,
    parse_sse,
    post,
    read_stream,
)

from src.agent.interface import StoredMessage, TurnResult, Usage
from src.audit.models import AuditEvent
from src.chat import api as chat_api
from src.chat import runner
from src.chat.models import ChatEvent, ChatMessage, ChatSession, ChatTurn, LlmUsage


@pytest.fixture
def fake_agent(monkeypatch) -> FakeAgent:
    return install_fake_agent(monkeypatch)


# --- SSE -------------------------------------------------------------------------------------

def test_stream_sends_whole_turn_then_closes(client, login_as, fake_agent):
    login_as("viewer")
    s = new_session(client)
    turn_id = post(client, s["id"], content="hi").json()["turn_id"]
    body, r = read_stream(client, s["id"])
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(body)
    assert [e["event"] for e in events] == [
        "turn_started", "thinking_delta", "tool_started", "tool_finished", "text_delta",
        "turn_finished",
    ]
    assert [e["id"] for e in events] == list(range(1, 7))
    assert all(e["data"]["turn_id"] == turn_id for e in events)
    assert events[1]["data"] == {"turn_id": turn_id, "text": "Let me look."}
    assert events[2]["data"]["label"] == "Listing accounts"
    assert events[4]["data"]["text"] == "Hello world"  # deltas batched into one chunk
    assert events[5]["data"] == {"turn_id": turn_id, "status": "done",
                                 "usage": {"input_tokens": 100, "output_tokens": 20}}


def test_stream_resume_after_seq_and_last_event_id(client, login_as, fake_agent):
    login_as("viewer")
    s = new_session(client)
    post(client, s["id"], content="one")
    post(client, s["id"], content="two")  # events 7..12
    all_events = parse_sse(read_stream(client, s["id"])[0])
    assert len(all_events) == 12

    resumed = parse_sse(read_stream(client, s["id"], params={"after_seq": 6})[0])
    assert [e["id"] for e in resumed] == list(range(7, 13))

    # Last-Event-ID takes precedence over after_seq
    by_header = parse_sse(read_stream(client, s["id"], params={"after_seq": 1},
                                      headers={"Last-Event-ID": "10"})[0])
    assert [e["id"] for e in by_header] == [11, 12]

    assert read_stream(client, s["id"], params={"after_seq": 12})[0] == ""
    r = client.get(f"{API}/chat/sessions/{s['id']}/events", params={"after_seq": -1})
    assert r.status_code == 422


def test_stream_of_idle_session_closes_empty(client, login_as, fake_agent):
    login_as("viewer")
    s = new_session(client)
    body, r = read_stream(client, s["id"])
    assert r.status_code == 200 and body == ""


def test_stream_waits_for_running_turn_and_pings(client, login_as, fake_agent, monkeypatch):
    """A queued turn keeps the stream open (with pings) until its turn_finished is sent."""
    user = login_as("viewer")
    install_no_run(monkeypatch)
    s = new_session(client)
    turn_id = uuid.UUID(post(client, s["id"], content="hi").json()["turn_id"])

    monkeypatch.setattr(chat_api, "POLL_SECONDS", 0.001)
    monkeypatch.setattr(chat_api, "PING_SECONDS", 0.0)
    real_poll = chat_api._poll
    polls = {"n": 0}

    def poll(session_id, after_seq):
        polls["n"] += 1
        if polls["n"] == 3:  # the worker runs the turn while the client is connected
            runner.run_turn_job(turn_id, user)
        return real_poll(session_id, after_seq)

    monkeypatch.setattr(chat_api, "_poll", poll)
    body, _ = read_stream(client, s["id"])
    assert ": ping\n\n" in body
    events = parse_sse(body)
    assert events[0]["event"] == "turn_started" and events[-1]["event"] == "turn_finished"


# --- TurnIO batching -------------------------------------------------------------------------

class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _session_and_turn(db) -> tuple[ChatSession, ChatTurn]:
    chat = ChatSession(person_id=uuid.uuid4(), provider="fake", model="m", tool_names=[])
    db.add(chat)
    db.flush()
    turn = ChatTurn(session_id=chat.id, person_id=chat.person_id, status="running",
                    trigger_message_seq=1)
    db.add(turn)
    db.commit()
    return chat, turn


def _events(db, chat) -> list[tuple[str, dict]]:
    db.expire_all()
    rows = db.scalars(select(ChatEvent).where(ChatEvent.session_id == chat.id)
                      .order_by(ChatEvent.seq))
    return [(e.type, {k: v for k, v in e.data.items() if k != "turn_id"}) for e in rows]


def test_delta_batching(db):
    chat, turn = _session_and_turn(db)
    clock = Clock()
    io = runner.DbTurnIO(chat.id, turn.id, chat.person_id, clock=clock)

    io.emit("text_delta", {"text": "a"})
    clock.now = 0.05
    io.emit("text_delta", {"text": "b"})
    assert _events(db, chat) == []  # still buffered
    clock.now = 0.10
    io.emit("text_delta", {"text": "c"})  # 100 ms since the chunk started -> flushed
    assert _events(db, chat) == [("text_delta", {"text": "abc"})]

    clock.now = 0.12
    io.emit("text_delta", {"text": "d"})
    io.emit("thinking_delta", {"text": "t1"})  # type change flushes the text first
    io.emit("tool_started", {"tool_use_id": "x", "name": "n", "label": "l"})  # flushes thinking
    io.emit("text_delta", {"text": "e"})
    io.append_message(StoredMessage(role="assistant", content=[{"type": "text", "text": "e"}]))
    io.emit("text_delta", {"text": "f"})
    io.flush()  # turn end
    io.flush()  # idempotent
    assert _events(db, chat)[1:] == [
        ("text_delta", {"text": "d"}),
        ("thinking_delta", {"text": "t1"}),
        ("tool_started", {"tool_use_id": "x", "name": "n", "label": "l"}),
        ("text_delta", {"text": "e"}),  # flushed before the message is stored
        ("text_delta", {"text": "f"}),
    ]
    seqs = [e.seq for e in db.scalars(select(ChatEvent).where(ChatEvent.session_id == chat.id))]
    assert sorted(seqs) == list(range(1, 7))


def test_turn_io_messages_usage_and_turn_id(db):
    chat, turn = _session_and_turn(db)
    io = runner.DbTurnIO(chat.id, turn.id, chat.person_id)
    io.emit("notice", {"level": "info", "message": "fallback", "turn_id": "spoofed"})
    io.append_message(StoredMessage(role="assistant", content=[{"type": "text", "text": "x"}],
                                    provider_payload={"raw": 1}))
    io.append_message(StoredMessage(role="tool", content=[{"type": "tool_result",
                                                           "tool_use_id": "t", "content": "{}",
                                                           "is_error": False}]))
    io.record_usage("fake", "m", Usage(input_tokens=5, output_tokens=6, cache_read_tokens=7,
                                       cache_write_tokens=8))
    db.expire_all()
    ev = db.scalars(select(ChatEvent)).one()
    assert ev.data["turn_id"] == str(turn.id) and ev.turn_id == turn.id
    msgs = db.scalars(select(ChatMessage).order_by(ChatMessage.seq)).all()
    assert [(m.seq, m.role, m.turn_id) for m in msgs] == [(1, "assistant", turn.id),
                                                          (2, "tool", turn.id)]
    assert msgs[0].provider_payload == {"raw": 1}
    u = db.scalars(select(LlmUsage)).one()
    assert (u.person_id, u.session_id, u.turn_id) == (chat.person_id, chat.id, turn.id)
    assert (u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens) == (
        5, 6, 7, 8)
    assert db.get(ChatSession, chat.id).last_message_at is not None


def test_turn_totals_come_from_recorded_usage(client, db, login_as, fake_agent):
    login_as("viewer")
    s = new_session(client)

    def script(ctx, history, io):
        io.record_usage(ctx.provider, ctx.model, Usage(input_tokens=10, output_tokens=1))
        io.record_usage(ctx.provider, ctx.model, Usage(input_tokens=20, output_tokens=2))
        return TurnResult(status="max_steps", error_code="max_steps")

    fake_agent.script = script
    turn_id = post(client, s["id"], content="hi").json()["turn_id"]
    db.expire_all()
    turn = db.get(ChatTurn, uuid.UUID(turn_id))
    assert (turn.status, turn.input_tokens, turn.output_tokens) == ("max_steps", 30, 3)


# --- crash recovery --------------------------------------------------------------------------

def test_startup_fails_interrupted_turns(app, db):
    chat = ChatSession(person_id=uuid.uuid4(), provider="fake", model="m", tool_names=[])
    db.add(chat)
    db.flush()
    turns = {
        status: ChatTurn(session_id=chat.id, person_id=chat.person_id, status=status,
                         trigger_message_seq=i)
        for i, status in enumerate(["queued", "running", "awaiting_input", "done"])
    }
    db.add_all(turns.values())
    db.commit()
    ids = {k: t.id for k, t in turns.items()}

    with TestClient(app):
        pass  # lifespan: on_startup -> crash recovery
    db.expire_all()
    for status in ("queued", "running"):
        t = db.get(ChatTurn, ids[status])
        assert t.status == "failed" and t.error_code == "internal_error"
        assert t.error_message == "server restarted" and t.finished_at is not None
    assert db.get(ChatTurn, ids["awaiting_input"]).status == "awaiting_input"
    assert db.get(ChatTurn, ids["done"]).status == "done"
    finished = db.scalars(select(ChatEvent).where(ChatEvent.type == "turn_finished")).all()
    assert len(finished) == 2
    audits = db.scalars(select(AuditEvent).where(AuditEvent.action == "chat.turn_failed")).all()
    assert len(audits) == 2 and all(a.actor_person_id == chat.person_id for a in audits)


def test_submit_runs_on_the_worker_pool(monkeypatch):
    ran = threading.Event()
    seen = []
    monkeypatch.setattr(runner, "run_turn_job",
                        lambda turn_id, user: (seen.append((turn_id, user)), ran.set()))
    turn_id = uuid.uuid4()
    try:
        runner.submit(turn_id, None)
        assert ran.wait(5)
        assert seen == [(turn_id, None)]
    finally:
        runner.stop()
