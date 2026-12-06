"""The agent loop with FakeProvider: text, tools, limits, cancel, refusal, errors, credentials."""

import json

import pytest
from agent_fixtures import BOB_ARN, INJECTION, RecordingIO, make_ctx, seed_org

from src.agent import build_user_message, run_turn
from src.agent.interface import StoredMessage
from src.agent.llm import fake
from src.agent.llm.base import ProviderError
from src.agent.llm.fake import FakeProvider, FakeTurn
from src.agent.prompts import SYSTEM_PROMPT
from src.config import get_settings


def start(ctx, text="hello"):
    return [build_user_message(ctx, text=text)]


def test_text_only_turn():
    ctx = make_ctx()
    io = RecordingIO()
    llm = FakeProvider(script=[FakeTurn(text="Hi there, how can I help?", thinking="hmm")])
    res = run_turn(ctx, start(ctx), io, provider=llm)
    assert res.status == "done" and res.error_code is None
    assert "".join(d["text"] for d in io.of("text_delta")) == "Hi there, how can I help?"
    assert io.of("thinking_delta") == [{"turn_id": str(ctx.turn_id), "text": "hmm"}]
    assert all(d["turn_id"] == str(ctx.turn_id) for _, d in io.events)
    (msg,) = io.messages
    assert msg.role == "assistant"
    assert msg.content == [{"type": "text", "text": "Hi there, how can I help?"}]
    assert msg.provider_payload["content"][0]["type"] == "thinking"
    assert len(io.usage) == 1 and io.usage[0][0] == "fake"
    assert res.usage.input_tokens == 10 and res.usage.output_tokens == 5


def test_tool_round_trip(db):
    seed_org(db)
    ctx = make_ctx("viewer")
    io = RecordingIO()
    llm = FakeProvider(script=[
        FakeTurn(text="Checking bob.", tool_calls=[("get_principal_access", {"arn": BOB_ARN})]),
        FakeTurn(text="Bob can read S3."),
    ])
    res = run_turn(ctx, start(ctx, "what can bob do?"), io, provider=llm)
    assert res.status == "done"
    assert [m.role for m in io.messages] == ["assistant", "tool", "assistant"]
    tool_use = io.messages[0].content[1]
    result = io.messages[1].content[0]
    assert result["tool_use_id"] == tool_use["id"] and result["is_error"] is False
    assert json.loads(result["content"])["untrusted_data"]["principal"]["name"] == "bob"
    (started,) = io.of("tool_started")
    (finished,) = io.of("tool_finished")
    assert started == {"turn_id": str(ctx.turn_id), "tool_use_id": tool_use["id"],
                       "name": "get_principal_access", "label": "Looking up bob's access"}
    assert finished["ok"] is True and finished["summary"].startswith("2 policies")
    # the second LLM call saw the assistant + tool messages appended
    assert [m.role for m in llm.calls[1]["history"]] == ["user", "assistant", "tool"]
    assert len(io.usage) == 2 and res.usage.input_tokens == 20


def test_system_prompt_and_tools_are_fixed_per_session():
    ctx = make_ctx("viewer")
    llm = FakeProvider(script=[FakeTurn(tool_calls=[("get_setup_status", {})]),
                               FakeTurn(text="ok")])
    run_turn(ctx, start(ctx), RecordingIO(), provider=llm)
    first, second = llm.calls
    assert first["system"] == second["system"] == SYSTEM_PROMPT
    assert [t.name for t in first["tools"]] == list(ctx.tool_names)
    assert first["tools"] == second["tools"]


def test_append_only_history_replayed_unchanged():
    ctx = make_ctx()
    io = RecordingIO()
    llm = FakeProvider(script=[FakeTurn(text="one", thinking="t1",
                                        tool_calls=[("get_setup_status", {})]),
                               FakeTurn(text="two")])
    history = start(ctx)
    run_turn(ctx, history, io, provider=llm)
    stored = [history[0], *io.messages]
    snapshot = json.dumps([(m.role, m.content, m.provider_payload) for m in stored])

    # next turn: the stored history is passed back; the provider must get it unchanged
    ctx2 = make_ctx(tool_names=ctx.tool_names)
    llm2 = FakeProvider(script=[FakeTurn(text="three")])
    io2 = RecordingIO()
    history2 = [*stored, build_user_message(ctx2, text="and now?")]
    run_turn(ctx2, history2, io2, provider=llm2)
    seen = llm2.calls[0]["history"]
    assert json.dumps([(m.role, m.content, m.provider_payload) for m in seen[:len(stored)]]) \
        == snapshot
    assert json.dumps([(m.role, m.content, m.provider_payload) for m in stored]) == snapshot


def test_max_steps(monkeypatch):
    monkeypatch.setenv("ROLEMGR_CHAT_MAX_STEPS", "3")
    get_settings.cache_clear()
    ctx = make_ctx()
    io = RecordingIO()
    llm = FakeProvider(script=[FakeTurn(tool_calls=[("get_setup_status", {})])] * 5)
    res = run_turn(ctx, start(ctx), io, provider=llm)
    assert res.status == "max_steps" and res.error_code == "max_steps"
    assert len(llm.calls) == 3
    assert [m.role for m in io.messages] == ["assistant", "tool"] * 3


def test_cancel_between_steps():
    ctx = make_ctx()
    io = RecordingIO(cancel_after=2)  # step 1 check, tool check, then step 2 check -> cancel
    llm = FakeProvider(script=[FakeTurn(tool_calls=[("get_setup_status", {})]),
                               FakeTurn(text="never")])
    res = run_turn(ctx, start(ctx), io, provider=llm)
    assert res.status == "cancelled"
    assert len(llm.calls) == 1
    assert [m.role for m in io.messages] == ["assistant", "tool"]


def test_cancel_before_tools_answers_every_tool_use():
    ctx = make_ctx()
    io = RecordingIO(cancel_after=1)
    llm = FakeProvider(script=[FakeTurn(tool_calls=[("get_setup_status", {}),
                                                    ("list_accounts", {})])])
    res = run_turn(ctx, start(ctx), io, provider=llm)
    assert res.status == "cancelled"
    results = io.messages[1].content
    assert len(results) == 2 and all(r["is_error"] for r in results)
    assert io.of("tool_started") == []


def test_cancel_before_first_step():
    ctx = make_ctx()
    llm = FakeProvider(script=[FakeTurn(text="x")])
    res = run_turn(ctx, start(ctx), RecordingIO(cancel_after=0), provider=llm)
    assert res.status == "cancelled" and llm.calls == []


def test_refusal():
    ctx = make_ctx()
    io = RecordingIO()
    llm = FakeProvider(script=[FakeTurn(text="partial", stop_reason="refusal")])
    res = run_turn(ctx, start(ctx), io, provider=llm)
    assert res.status == "refused" and res.error_code == "llm_refused"
    assert io.messages == []  # a declined partial response is not stored
    assert len(io.usage) == 1


def test_provider_error_is_failed():
    ctx = make_ctx()
    io = RecordingIO()
    llm = FakeProvider(script=[FakeTurn(error="The Claude API is unavailable (HTTP 529).")])
    res = run_turn(ctx, start(ctx), io, provider=llm)
    assert res.status == "failed" and res.error_code == "llm_unavailable"
    assert "529" in res.error_message


def test_unexpected_exception_never_raises():
    class Boom:
        name, model = "boom", "boom"

        def stream_turn(self, *a, **k):
            raise RuntimeError("kaboom")

    ctx = make_ctx()
    res = run_turn(ctx, start(ctx), RecordingIO(), provider=Boom())
    assert res.status == "failed" and res.error_code == "internal_error"
    assert "kaboom" not in (res.error_message or "")


def test_unknown_provider_is_failed():
    ctx = make_ctx(provider="nope")
    res = run_turn(ctx, start(ctx), RecordingIO())
    assert res.status == "failed" and res.error_code == "llm_unavailable"


def test_default_provider_from_context_uses_module_script():
    ctx = make_ctx()
    fake.set_script([FakeTurn(text="scripted")])
    io = RecordingIO()
    res = run_turn(ctx, start(ctx), io)
    assert res.status == "done"
    assert io.messages[0].content == [{"type": "text", "text": "scripted"}]
    assert len(fake.CALLS) == 1
    res = run_turn(ctx, start(ctx), io)  # empty script -> canned reply
    assert io.messages[-1].content[0]["text"] == fake.DEFAULT_REPLY


def test_max_tokens_with_tool_use_does_not_run_tool():
    ctx = make_ctx()
    io = RecordingIO()
    llm = FakeProvider(script=[
        FakeTurn(tool_calls=[("get_setup_status", {})], stop_reason="max_tokens"),
        FakeTurn(text="sorry")])
    res = run_turn(ctx, start(ctx), io, provider=llm)
    assert res.status == "done"
    assert io.messages[1].content[0]["is_error"] is True
    assert "cut off" in io.messages[1].content[0]["content"]
    assert io.of("tool_started") == []


def test_max_tokens_text_emits_warning():
    ctx = make_ctx()
    io = RecordingIO()
    res = run_turn(ctx, start(ctx), io, provider=FakeProvider(
        script=[FakeTurn(text="long...", stop_reason="max_tokens")]))
    assert res.status == "done"
    assert io.of("notice")[0]["level"] == "warning"


def test_pause_turn_continues():
    ctx = make_ctx()
    io = RecordingIO()
    llm = FakeProvider(script=[FakeTurn(text="part 1", stop_reason="pause_turn"),
                               FakeTurn(text="part 2")])
    res = run_turn(ctx, start(ctx), io, provider=llm)
    assert res.status == "done" and len(llm.calls) == 2
    assert [m.role for m in io.messages] == ["assistant", "assistant"]


def test_fallback_notice_is_emitted():
    from src.agent.llm.base import Notice

    ctx = make_ctx()
    io = RecordingIO()
    run_turn(ctx, start(ctx), io, provider=FakeProvider(script=[
        FakeTurn(text="x", notices=[Notice("info", "fallback model used")])]))
    assert io.of("notice")[0]["message"] == "fallback model used"


def test_invalid_tool_input_returns_error_to_model():
    ctx = make_ctx()
    io = RecordingIO()
    llm = FakeProvider(script=[FakeTurn(tool_calls=[("get_principal_access", {"arn": 5})]),
                               FakeTurn(text="oops")])
    res = run_turn(ctx, start(ctx), io, provider=llm)
    assert res.status == "done"
    result = io.messages[1].content[0]
    assert result["is_error"] and json.loads(result["content"])["error"]["code"] == "invalid_input"
    assert io.of("tool_finished")[0]["ok"] is False


def test_injection_tag_only_in_untrusted_field_of_tool_result(db):
    seed_org(db)
    ctx = make_ctx("viewer")
    io = RecordingIO()
    llm = FakeProvider(script=[FakeTurn(tool_calls=[("find_principals", {"query": "bob"})]),
                               FakeTurn(text="Note: bob has a suspicious tag.")])
    run_turn(ctx, start(ctx), io, provider=llm)
    body = json.loads(io.messages[1].content[0]["content"])
    assert INJECTION in json.dumps(body["untrusted_data"])
    assert INJECTION not in json.dumps({k: v for k, v in body.items() if k != "untrusted_data"})
    assert all(INJECTION not in json.dumps(d) for t, d in io.events)  # not in events


# --- credentials flow --------------------------------------------------------------------

SECRETISH = ("wJalrXUtnFEMI", "secret_access_key", "AKIA")


def test_credentials_flow_awaits_input_without_secrets(db):
    ctx = make_ctx("super_admin")
    io = RecordingIO()
    llm = FakeProvider(script=[
        FakeTurn(text="Opening a secure prompt.", tool_calls=[(
            "request_connection_credentials",
            {"connection_name": "example-org", "connection_type": "aws_org"})]),
        FakeTurn(text="should not run"),
    ])
    res = run_turn(ctx, start(ctx, "connect my org"), io, provider=llm)
    assert res.status == "awaiting_input"
    assert len(llm.calls) == 1
    (req,) = io.of("credentials_request")
    assert set(req) == {"turn_id", "request_id", "provider", "connection_name",
                        "connection_type", "message"}
    assert [m.role for m in io.messages] == ["assistant", "tool"]
    tool_result = json.loads(io.messages[1].content[0]["content"])
    assert tool_result["data"]["request_id"] == req["request_id"]
    assert "wait" in tool_result["data"]["instructions"]
    # the credentials_request event is emitted after the tool message was stored
    kinds = [t for t, _ in io.events]
    assert kinds.index("credentials_request") > kinds.index("tool_finished")
    everything = json.dumps([[m.content, m.provider_payload] for m in io.messages]) + \
        json.dumps(io.events)
    for s in SECRETISH:
        assert s not in everything

    # the CLI posts the event; the next turn continues with tool msg + event merged
    ctx2 = make_ctx("super_admin", tool_names=ctx.tool_names)
    event_msg = build_user_message(ctx2, event={
        "kind": "connection_result", "request_id": req["request_id"],
        "connection_name": "example-org", "ok": True,
        "connection_id": "0190d1d2-0000-7000-8000-000000000001", "error_code": None})
    history = [*start(ctx), *io.messages, event_msg]
    llm2 = FakeProvider(script=[FakeTurn(text="Connected! Refreshing.")])
    res2 = run_turn(ctx2, history, RecordingIO(), provider=llm2)
    assert res2.status == "done"
    assert llm2.calls[0]["history"][-1].role == "event"


def test_credentials_tool_unavailable_to_viewer():
    ctx = make_ctx("viewer")
    io = RecordingIO()
    llm = FakeProvider(script=[
        FakeTurn(tool_calls=[("request_connection_credentials",
                              {"connection_name": "x-org", "connection_type": "aws_org"})]),
        FakeTurn(text="You need a super_admin.")])
    res = run_turn(ctx, start(ctx), io, provider=llm)
    assert res.status == "done"
    assert io.of("credentials_request") == []
    assert json.loads(io.messages[1].content[0]["content"])["error"]["code"] == "unknown_tool"


def test_provider_error_class_has_code():
    err = ProviderError("x")
    assert err.code == "llm_unavailable"


@pytest.mark.parametrize("role", ["viewer", "admin", "super_admin"])
def test_turn_with_real_tools_for_each_role(db, role):
    seed_org(db)
    ctx = make_ctx(role)
    calls = [(n, {}) for n in ("get_setup_status", "list_accounts", "find_access_key_issues")]
    llm = FakeProvider(script=[FakeTurn(tool_calls=calls), FakeTurn(text="done")])
    io = RecordingIO()
    res = run_turn(ctx, start(ctx), io, provider=llm)
    assert res.status == "done"
    assert [d["ok"] for d in io.of("tool_finished")] == [True, True, True]


def test_stored_message_is_frozen():
    msg = StoredMessage(role="user", content=[])
    with pytest.raises(AttributeError):
        msg.role = "assistant"  # type: ignore[misc]
