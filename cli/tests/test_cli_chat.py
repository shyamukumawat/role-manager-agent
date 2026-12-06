"""``rolemgr chat``: streaming, rendering, reconnects, cancel, slash commands, errors."""

from __future__ import annotations

import io
import json

import httpx
import pytest
from chat_helpers import (
    SID,
    SID2,
    TID,
    TID2,
    broken_stream,
    ev,
    session,
    simple_turn,
    stream,
)
from rich.console import Console

from rolemgr_cli.chat.api import ChatEvent
from rolemgr_cli.chat.render import TurnRenderer
from rolemgr_cli.render import console as console_mod

EVENTS = f"/chat/sessions/{SID}/events"
MESSAGES = f"/chat/sessions/{SID}/messages"


def _post_ok(turn: str = TID, seq: int = 1) -> httpx.Response:
    return httpx.Response(202, json={"turn_id": turn, "message_seq": seq})


@pytest.fixture
def chat_api(api):
    """A new session, a message that starts TID, and one stream with a complete turn."""
    api.post("/chat/sessions").mock(return_value=httpx.Response(201, json=session()))
    api.post(MESSAGES).mock(return_value=_post_ok())
    api.get(EVENTS).mock(return_value=stream(*simple_turn()))
    return api


def _render(*events: ChatEvent) -> str:
    buf = io.StringIO()
    con = Console(file=buf, width=100, no_color=True, highlight=False)
    r = TurnRenderer(con, TID)
    for e in events:
        r.handle(e)
    r.close()
    return buf.getvalue()


def _e(seq: int, type_: str, **data) -> ChatEvent:
    return ChatEvent(seq, type_, {"turn_id": TID, **data})


# ------------------------------------------------------------------ rendering


def test_render_thinking_and_text():
    out = _render(
        _e(1, "turn_started"),
        _e(2, "thinking_delta", text="Looking at bob's "),
        _e(3, "thinking_delta", text="policies."),
        _e(4, "text_delta", text="Bob has "),
        _e(5, "text_delta", text="**ReadOnlyAccess**."),
    )
    assert "thinking" in out
    assert "Looking at bob's policies." in out
    assert "Bob has ReadOnlyAccess." in out  # rendered as Markdown (no asterisks)
    assert out.index("policies.") < out.index("Bob has")


def test_render_tools_notice_and_usage():
    out = _render(
        _e(1, "tool_started", tool_use_id="t1", name="get_access", label="Looking up bob's access"),
        _e(2, "tool_finished", tool_use_id="t1", name="get_access", ok=True, summary="3 policies"),
        _e(3, "tool_started", tool_use_id="t2", name="x", label="Checking groups"),
        _e(4, "tool_finished", tool_use_id="t2", name="x", ok=False, summary="account unreachable"),
        _e(5, "notice", level="warning", message="Snapshot is 3 days old"),
        _e(6, "turn_finished", status="done", usage={"input_tokens": 1500, "output_tokens": 20}),
    )
    assert "🔎 Looking up bob's access…" in out
    assert "✓ 3 policies" in out
    assert "✗ account unreachable" in out
    assert "Snapshot is 3 days old" in out
    assert "1,500 in · 20 out tokens" in out


@pytest.mark.parametrize(
    ("status", "code", "expect"),
    [
        ("failed", "llm_unavailable", "AI provider is unavailable"),
        ("refused", "llm_refused", "declined"),
        ("max_steps", "max_steps", "step limit"),
        ("failed", "internal_error", "went wrong"),
    ],
)
def test_render_turn_errors(status, code, expect):
    out = _render(
        _e(1, "turn_finished", status=status, error_code=code, error_message="details here")
    )
    assert "✗" in out and expect in out
    assert f"details here ({code})" in out


def test_render_cancelled_and_markup_is_escaped():
    out = _render(
        _e(1, "notice", level="info", message="[bold]not markup[/bold]"),
        _e(2, "turn_finished", status="cancelled"),
    )
    assert "[bold]not markup[/bold]" in out
    assert "Cancelled." in out


def test_render_ignores_unknown_events():
    assert _render(_e(1, "something_new", foo=1)).strip() == ""


# ------------------------------------------------------------------ one-shot


def test_one_shot_message(run, chat_api, logged_in):
    result = run("chat", "-m", "what can bob do?")
    assert result.exit_code == 0, result.output
    assert "Bob has ReadOnlyAccess." in result.stdout
    assert "1,200 in · 34 out tokens" in result.stdout
    body = json.loads(chat_api.routes[1].calls.last.request.content)
    assert body == {"content": "what can bob do?"}
    req = chat_api.routes[2].calls.last.request
    assert req.url.params["after_seq"] == "0"
    assert req.headers["accept"] == "text/event-stream"
    assert req.headers["authorization"] == "Bearer access-1"
    assert "Last-Event-ID" not in req.headers


def test_one_shot_failed_turn_exits_1(run, api, logged_in):
    api.post("/chat/sessions").mock(return_value=httpx.Response(201, json=session()))
    api.post(MESSAGES).mock(return_value=_post_ok())
    api.get(EVENTS).mock(
        return_value=stream(
            ev(1, "turn_started"),
            ev(
                2,
                "turn_finished",
                status="failed",
                error_code="llm_unavailable",
                error_message="provider timeout",
            ),
        )
    )
    result = run("chat", "-m", "hi")
    assert result.exit_code == 1
    assert "provider timeout (llm_unavailable)" in result.stdout


def test_events_of_other_turns_are_not_rendered(run, api, logged_in):
    api.post("/chat/sessions").mock(return_value=httpx.Response(201, json=session()))
    api.post(MESSAGES).mock(return_value=_post_ok())
    api.get(EVENTS).mock(
        return_value=stream(
            ev(1, "text_delta", "other-turn", text="OLD TEXT"), *simple_turn(start=2)
        )
    )
    result = run("chat", "-m", "hi")
    assert result.exit_code == 0
    assert "OLD TEXT" not in result.stdout
    assert "Bob has" in result.stdout


def test_stream_refreshes_token_before_streaming(run, api, make, logged_in, tokens_in):
    api.post("/chat/sessions").mock(return_value=httpx.Response(201, json=session()))
    api.post(MESSAGES).mock(return_value=_post_ok())
    refresh = api.post("/auth/refresh").mock(
        return_value=httpx.Response(
            200, json=make.tokens(access_token="access-2", refresh_token="refresh-2")
        )
    )
    events = api.get(EVENTS).mock(
        side_effect=[
            httpx.Response(401, json=make.error("invalid_token", "Token expired")),
            stream(*simple_turn()),
        ]
    )
    result = run("chat", "-m", "hi")
    assert result.exit_code == 0, result.output
    assert refresh.called
    assert events.calls[1].request.headers["authorization"] == "Bearer access-2"
    assert tokens_in()["refresh_token"] == "refresh-2"


# ------------------------------------------------------------------ reconnect


def test_reconnect_with_last_event_id(run, api, logged_in):
    api.post("/chat/sessions").mock(return_value=httpx.Response(201, json=session()))
    api.post(MESSAGES).mock(return_value=_post_ok())
    turn = simple_turn(text="Hello again")
    events = api.get(
        EVENTS
    ).mock(
        side_effect=[
            broken_stream(turn[0], exc=httpx.ReadError("connection reset")),
            httpx.ConnectError("refused"),  # first reconnect fails too
            stream(turn[0], *turn[1:]),  # the server replays seq 1; the client skips it
        ]
    )
    result = run("chat", "-m", "hi")
    assert result.exit_code == 0, result.output
    assert result.stdout.count("Hello again") == 1
    assert len(events.calls) == 3
    assert "Last-Event-ID" not in events.calls[0].request.headers
    assert events.calls[1].request.headers["Last-Event-ID"] == "1"
    assert events.calls[2].request.headers["Last-Event-ID"] == "1"


def test_stream_closed_early_counts_as_a_drop(run, api, logged_in):
    api.post("/chat/sessions").mock(return_value=httpx.Response(201, json=session()))
    api.post(MESSAGES).mock(return_value=_post_ok())
    turn = simple_turn()
    events = api.get(EVENTS).mock(side_effect=[stream(*turn[:2]), stream(turn[2])])
    result = run("chat", "-m", "hi")
    assert result.exit_code == 0, result.output
    assert events.calls[1].request.headers["Last-Event-ID"] == "2"


def test_gives_up_after_three_reconnects(run, api, logged_in):
    api.post("/chat/sessions").mock(return_value=httpx.Response(201, json=session()))
    api.post(MESSAGES).mock(return_value=_post_ok())
    events = api.get(EVENTS).mock(side_effect=httpx.ConnectError("down"))
    result = run("chat", "-m", "hi")
    assert result.exit_code == 1
    assert len(events.calls) == 4  # the first attempt + 3 reconnects
    assert "Lost the connection" in result.stderr
    assert f"rolemgr chat --session {SID}" in result.stderr


# ------------------------------------------------------------------ cancel (Ctrl-C)


def test_ctrl_c_during_turn_cancels_and_keeps_repl(run, api, logged_in):
    api.post("/chat/sessions").mock(return_value=httpx.Response(201, json=session()))
    api.post(MESSAGES).mock(side_effect=[_post_ok(TID), _post_ok(TID2, 5)])
    cancel = api.post(f"/chat/sessions/{SID}/cancel").mock(
        return_value=httpx.Response(202, json={"turn_id": TID})
    )
    events = api.get(EVENTS).mock(
        side_effect=[
            broken_stream(
                ev(1, "turn_started"), ev(2, "text_delta", text="Partial"), exc=KeyboardInterrupt()
            ),
            stream(ev(3, "turn_finished", status="cancelled")),
            stream(*simple_turn(TID2, start=4, text="Second answer")),
        ]
    )
    result = run("chat", input="long question\nnext question\n/exit\n")
    assert result.exit_code == 0, result.output
    assert cancel.call_count == 1
    assert "Cancelling…" in result.stdout
    assert "Cancelled." in result.stdout
    assert "Second answer" in result.stdout  # the REPL kept going
    assert events.calls[1].request.headers["Last-Event-ID"] == "2"
    assert events.calls[2].request.url.params["after_seq"] == "3"


def test_ctrl_c_at_prompt_exits(run, chat_api, logged_in, monkeypatch):
    def boom(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(console_mod.out, "input", boom)
    result = run("chat")
    assert result.exit_code == 0
    assert not chat_api.routes[1].called


def test_ctrl_d_exits(run, chat_api, logged_in):
    result = run("chat", input="")
    assert result.exit_code == 0


# ------------------------------------------------------------------ REPL & slash commands


def test_repl_header_and_two_messages(run, api, logged_in):
    api.post("/chat/sessions").mock(return_value=httpx.Response(201, json=session()))
    api.post(MESSAGES).mock(side_effect=[_post_ok(TID), _post_ok(TID2, 5)])
    events = api.get(EVENTS).mock(
        side_effect=[
            stream(*simple_turn(TID, 1, "First")),
            stream(*simple_turn(TID2, 4, "Second")),
        ]
    )
    result = run("chat", input="one\ntwo\n")
    assert result.exit_code == 0, result.output
    assert "New chat" in result.stdout and "anthropic/claude-opus-5-5" in result.stdout
    assert "First" in result.stdout and "Second" in result.stdout
    # The last seen seq is kept per session.
    assert events.calls[1].request.url.params["after_seq"] == "3"


def test_slash_commands(run, api, logged_in):
    create = api.post("/chat/sessions").mock(
        side_effect=[
            httpx.Response(201, json=session()),
            httpx.Response(201, json=session(id=SID2, title="Fresh chat")),
        ]
    )
    api.get("/chat/sessions").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    session(
                        id=SID,
                        title="Who can access prod?",
                        turn_count=3,
                        active_turn={"id": TID, "status": "running"},
                    ),
                    session(id=SID2, title="Fresh chat"),
                ],
                "next_cursor": None,
            },
        )
    )
    post2 = api.post(f"/chat/sessions/{SID2}/messages").mock(return_value=_post_ok(TID2))
    api.get(f"/chat/sessions/{SID2}/events").mock(return_value=stream(*simple_turn(TID2)))
    result = run("chat", input="/help\n/sessions\n/bogus\n/new\nhello\n/exit\nnever sent\n")
    assert result.exit_code == 0, result.output
    assert "/sessions" in result.stdout and "list your chats" in result.stdout
    assert "Who can access prod?" in result.stdout and "(running)" in result.stdout
    assert "Unknown command /bogus" in result.stdout
    assert create.call_count == 2
    assert "Fresh chat" in result.stdout
    assert json.loads(post2.calls.last.request.content) == {"content": "hello"}
    assert post2.call_count == 1


def test_resume_session_prints_history_and_catches_up(run, api, logged_in):
    api.get(f"/chat/sessions/{SID}").mock(
        return_value=httpx.Response(
            200, json=session(title="Bob's access", turn_count=1, last_event_seq=3)
        )
    )
    api.get(MESSAGES).mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "seq": 1,
                        "role": "user",
                        "turn_id": TID,
                        "created_at": "x",
                        "content": [{"type": "text", "text": "what can bob do?"}],
                    },
                    {
                        "seq": 2,
                        "role": "assistant",
                        "turn_id": TID,
                        "created_at": "x",
                        "content": [
                            {"type": "tool_use", "id": "t", "name": "get_access", "input": {}},
                            {"type": "text", "text": "Bob is a **viewer**."},
                        ],
                    },
                    {
                        "seq": 3,
                        "role": "event",
                        "turn_id": TID,
                        "created_at": "x",
                        "content": [
                            {
                                "type": "event",
                                "kind": "connection_result",
                                "connection_name": "prod",
                                "ok": True,
                            }
                        ],
                    },
                ],
                "next_after_seq": None,
            },
        )
    )
    api.post(MESSAGES).mock(return_value=_post_ok(TID2, 4))
    events = api.get(EVENTS).mock(return_value=stream(*simple_turn(TID2, 4, "New answer")))
    result = run("chat", "--session", SID, input="and alice?\n")
    assert result.exit_code == 0, result.output
    out = result.stdout
    assert "Bob's access" in out
    assert "what can bob do?" in out and "Bob is a viewer." in out
    assert "🔎 get_access" in out and "connection prod registered" in out
    assert "New answer" in out
    # No replay: the only stream starts at last_event_seq.
    assert len(events.calls) == 1
    assert events.calls[0].request.url.params["after_seq"] == "3"


def test_resume_without_last_event_seq_replays_silently(run, api, logged_in):
    legacy = session()
    del legacy["last_event_seq"]
    api.get(f"/chat/sessions/{SID}").mock(return_value=httpx.Response(200, json=legacy))
    api.get(MESSAGES).mock(
        return_value=httpx.Response(200, json={"items": [], "next_after_seq": None})
    )
    api.post(MESSAGES).mock(return_value=_post_ok(TID2, 4))
    events = api.get(EVENTS).mock(
        side_effect=[
            stream(*simple_turn(TID, 1, "OLD ANSWER")),
            stream(*simple_turn(TID2, 4, "New answer")),
        ]
    )
    result = run("chat", "--session", SID, input="and alice?\n")
    assert result.exit_code == 0, result.output
    assert "OLD ANSWER" not in result.stdout and "New answer" in result.stdout
    assert events.calls[0].request.url.params["after_seq"] == "0"
    assert events.calls[1].request.url.params["after_seq"] == "3"


def test_resume_follows_running_turn(run, api, logged_in):
    api.get(f"/chat/sessions/{SID}").mock(
        return_value=httpx.Response(
            200,
            json=session(active_turn={"id": TID, "status": "running"}, last_event_seq=1002),
        )
    )
    api.get(MESSAGES).mock(
        return_value=httpx.Response(200, json={"items": [], "next_after_seq": None})
    )
    events = api.get(EVENTS).mock(
        return_value=stream(*simple_turn(TID, 1001, "Still running answer"))
    )
    result = run("chat", "--session", SID, input="/exit\n")
    assert result.exit_code == 0, result.output
    assert "Still running answer" in result.stdout
    # Bounded read-back: at most 500 events before last_event_seq.
    assert events.calls[0].request.url.params["after_seq"] == "502"


def test_session_and_new_are_exclusive(run, logged_in):
    result = run("chat", "--session", SID, "--new")
    assert result.exit_code == 1
    assert "either --session or --new" in result.stderr


# ------------------------------------------------------------------ error codes


@pytest.mark.parametrize(
    ("status", "code", "details", "expect"),
    [
        (409, "turn_in_progress", {"turn_id": TID}, "still answering"),
        (409, "session_full", {}, "/new"),
        (
            429,
            "budget_exceeded",
            {"limit": 2000000, "used": 2000100, "resets_at": "2026-12-07T00:00:00Z"},
            "used 2,000,100 of 2,000,000 tokens today",
        ),
        (429, "rate_limited", {}, "Wait a minute"),
        (503, "llm_not_configured", {}, "administrator"),
    ],
)
def test_error_codes_in_repl(run, api, make, logged_in, status, code, details, expect):
    api.post("/chat/sessions").mock(return_value=httpx.Response(201, json=session()))
    api.post(MESSAGES).mock(
        side_effect=[
            httpx.Response(status, json=make.error(code, "Server says no", details)),
            _post_ok(),
        ]
    )
    api.get(EVENTS).mock(return_value=stream(*simple_turn(text="Recovered")))
    result = run("chat", input="first\nsecond\n")
    assert result.exit_code == 0, result.output
    assert "Server says no" in result.stderr
    assert f"({code})" in result.stderr
    assert expect in result.stderr
    assert "Recovered" in result.stdout  # the REPL stayed alive
    if code == "budget_exceeded":
        assert "2026-12-07 00:00 UTC" in result.stderr


def test_llm_not_configured_on_create(run, api, make, logged_in):
    api.post("/chat/sessions").mock(
        return_value=httpx.Response(503, json=make.error("llm_not_configured", "No LLM key"))
    )
    result = run("chat", "-m", "hi")
    assert result.exit_code == 1
    assert "No LLM key" in result.stderr and "administrator" in result.stderr


def test_one_shot_session_full_exits_1(run, api, make, logged_in):
    api.get(f"/chat/sessions/{SID}").mock(return_value=httpx.Response(200, json=session()))
    api.get(EVENTS).mock(return_value=stream(*simple_turn()))
    api.post(MESSAGES).mock(
        return_value=httpx.Response(409, json=make.error("session_full", "Chat is full"))
    )
    result = run("chat", "--session", SID, "-m", "hi")
    assert result.exit_code == 1
    assert "rolemgr chat --new" in result.stderr
    assert "Bob has" not in result.stdout  # catch-up events are never rendered


def test_not_logged_in(run, config_dir):
    result = run("chat", "-m", "hi")
    assert result.exit_code == 2
