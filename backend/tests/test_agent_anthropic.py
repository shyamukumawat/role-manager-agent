"""AnthropicProvider with a mocked SDK client: request shape, response mapping, replay, errors.

Never touches the network: the client is a stub whose `.stream(**kw)` records the request and
returns scripted events plus a real SDK `BetaMessage` as the final message.
"""

import copy
import json
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from agent_fixtures import RecordingIO, make_ctx
from anthropic.types.beta import BetaMessage

from src.agent import build_user_message, run_turn
from src.agent.interface import StoredMessage
from src.agent.llm.anthropic import (
    FALLBACK_BETA,
    AnthropicProvider,
    replay_content,
    to_api_messages,
)
from src.agent.llm.base import ProviderError, ToolSpec
from src.agent.prompts import SYSTEM_PROMPT
from src.config import get_settings

THINK = {"type": "thinking", "thinking": "User wants bob.", "signature": "sig-abc123=="}


def message(content, stop_reason="end_turn", *, usage=None, model="claude-opus-5-5",
            stop_details=None):
    data = {"id": "msg_1", "type": "message", "role": "assistant", "model": model,
            "content": content, "stop_reason": stop_reason, "stop_sequence": None,
            "usage": usage or {"input_tokens": 100, "output_tokens": 20,
                               "cache_read_input_tokens": 50,
                               "cache_creation_input_tokens": 10}}
    if stop_details is not None:
        data["stop_details"] = stop_details
    return BetaMessage.model_validate(data)


def delta(kind, text):
    field = "thinking" if kind == "thinking_delta" else "text"
    return SimpleNamespace(type="content_block_delta", index=0,
                           delta=SimpleNamespace(type=kind, **{field: text}))


class FakeStream:
    def __init__(self, events, final, raise_in_iter=None):
        self.events, self.final, self.raise_in_iter = events, final, raise_in_iter

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        yield from self.events
        if self.raise_in_iter is not None:
            raise self.raise_in_iter

    def get_final_message(self):
        return self.final


class FakeMessages:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def stream(self, **kw):
        self.calls.append(copy.deepcopy(kw))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def make_client(responses, *, beta=True):
    msgs = FakeMessages(responses)
    other = FakeMessages([])
    if beta:
        return SimpleNamespace(beta=SimpleNamespace(messages=msgs), messages=other), msgs
    return SimpleNamespace(beta=SimpleNamespace(messages=other), messages=msgs), msgs


def provider(client):
    return AnthropicProvider("claude-opus-5-5", settings=get_settings(), client=client)


TOOLS = [ToolSpec("list_accounts", "List accounts.",
                  {"type": "object", "properties": {}, "additionalProperties": False})]


def user(text="hi"):
    return StoredMessage(role="user", content=[
        {"type": "text", "text": "<turn_context>x</turn_context>", "hidden": True},
        {"type": "text", "text": text}])


# --- request shape -----------------------------------------------------------------------

def test_request_shape_with_fallbacks():
    client, msgs = make_client([FakeStream([], message([{"type": "text", "text": "ok"}]))])
    provider(client).stream_turn("SYS", [user()], TOOLS, lambda *a: None)
    (kw,) = msgs.calls
    assert kw["model"] == "claude-opus-5-5"
    assert kw["max_tokens"] == get_settings().llm_max_tokens
    assert kw["system"] == "SYS"
    assert kw["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert kw["output_config"] == {"effort": "medium"}
    assert kw["cache_control"] == {"type": "ephemeral"}
    assert kw["tool_choice"] == {"type": "auto"}
    assert kw["tools"] == [{"name": "list_accounts", "description": "List accounts.",
                            "input_schema": TOOLS[0].input_schema,
                            "eager_input_streaming": True}]
    assert kw["betas"] == [FALLBACK_BETA] and kw["fallbacks"] == "default"
    assert "budget_tokens" not in json.dumps(kw) and "disabled" not in json.dumps(kw)
    assert kw["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "<turn_context>x</turn_context>"},
        {"type": "text", "text": "hi"}]}]


def test_request_without_fallbacks_uses_ga_namespace(monkeypatch):
    monkeypatch.setenv("ROLEMGR_LLM_SERVER_FALLBACKS", "false")
    monkeypatch.setenv("ROLEMGR_LLM_EFFORT", "high")
    monkeypatch.setenv("ROLEMGR_LLM_THINKING_DISPLAY", "omitted")
    get_settings.cache_clear()
    client, msgs = make_client([FakeStream([], message([{"type": "text", "text": "ok"}]))],
                               beta=False)
    provider(client).stream_turn("SYS", [user()], [], lambda *a: None)
    (kw,) = msgs.calls
    assert "betas" not in kw and "fallbacks" not in kw
    assert "tools" not in kw and "tool_choice" not in kw
    assert kw["output_config"] == {"effort": "high"}
    assert kw["thinking"] == {"type": "adaptive", "display": "omitted"}


# --- response mapping --------------------------------------------------------------------

def test_streaming_deltas_and_mapping():
    content = [THINK, {"type": "text", "text": "Checking."},
               {"type": "tool_use", "id": "toolu_1", "name": "list_accounts", "input": {}}]
    stream = FakeStream([delta("thinking_delta", "User wants"), delta("text_delta", "Check"),
                         SimpleNamespace(type="message_stop")],
                        message(content, "tool_use"))
    client, _ = make_client([stream])
    events = []
    turn = provider(client).stream_turn("SYS", [user()], TOOLS,
                                        lambda k, d: events.append((k, d)))
    assert events == [("thinking_delta", {"text": "User wants"}),
                      ("text_delta", {"text": "Check"})]
    assert turn.stop_reason == "tool_use"
    assert turn.content == [{"type": "text", "text": "Checking."},
                            {"type": "tool_use", "id": "toolu_1", "name": "list_accounts",
                             "input": {}}]
    assert turn.payload == {"provider": "anthropic", "model": "claude-opus-5-5",
                            "content": content}
    u = turn.usage
    assert (u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens) == \
        (100, 20, 50, 10)
    assert turn.notices == []


def test_refusal_mapping_through_loop():
    final = message([], "refusal", stop_details={"type": "refusal", "category": "cyber"})
    client, _ = make_client([FakeStream([], final)])
    ctx = make_ctx(provider="anthropic", model="claude-opus-5-5")
    io = RecordingIO()
    res = run_turn(ctx, [build_user_message(ctx, text="x")], io, provider=provider(client))
    assert res.status == "refused" and res.error_code == "llm_refused"
    assert io.messages == [] and len(io.usage) == 1


def test_fallback_block_and_iterations_emit_notice_and_echo_rule():
    content = [THINK, {"type": "text", "text": "Part one. "},
               {"type": "tool_use", "id": "toolu_old", "name": "list_accounts", "input": {}},
               {"type": "fallback", "from": {"model": "claude-opus-5-5"},
                "to": {"model": "claude-opus-5"},
                "trigger": {"type": "refusal", "category": "cyber"}},
               {"type": "thinking", "thinking": "", "signature": "sig2"},
               {"type": "text", "text": "Part two."}]
    usage = {"input_tokens": 5, "output_tokens": 5, "iterations": [
        {"type": "message", "input_tokens": 100, "output_tokens": 3,
         "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        {"type": "fallback_message", "model": "claude-opus-5", "input_tokens": 100,
         "output_tokens": 30, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 0}]}
    client, _ = make_client([FakeStream([], message(content, usage=usage,
                                                    model="claude-opus-5"))])
    turn = provider(client).stream_turn("SYS", [user()], TOOLS, lambda *a: None)
    assert turn.notices and "claude-opus-5" in turn.notices[0].message
    assert turn.model == "claude-opus-5"
    assert (turn.usage.input_tokens, turn.usage.output_tokens,
            turn.usage.cache_read_tokens) == (200, 33, 7)
    # the declined model's tool_use (before the boundary) is never executed
    assert [b["type"] for b in turn.content] == ["text", "text"]
    # payload is stored raw; the replay drops thinking/tool_use before the last fallback block
    assert turn.payload["content"][3]["from"] == {"model": "claude-opus-5-5"}
    replayed = replay_content(turn.payload["content"])
    assert [b["type"] for b in replayed] == ["text", "fallback", "thinking", "text"]


# --- replay / append-only ----------------------------------------------------------------

def test_two_turns_replay_payload_unchanged_and_prefix_stable():
    first = [THINK, {"type": "text", "text": "Let me check."},
             {"type": "tool_use", "id": "toolu_A", "name": "get_setup_status", "input": {}}]
    second = [{"type": "thinking", "thinking": "Done.", "signature": "sig-2"},
              {"type": "text", "text": "Nothing is set up yet."}]
    third = [{"type": "text", "text": "Sure."}]
    client, msgs = make_client([FakeStream([], message(first, "tool_use")),
                                FakeStream([], message(second)),
                                FakeStream([], message(third))])
    llm = provider(client)
    ctx = make_ctx(provider="anthropic", model="claude-opus-5-5")
    io = RecordingIO()
    history = [build_user_message(ctx, text="status?")]
    assert run_turn(ctx, history, io, provider=llm).status == "done"
    stored = [history[0], *io.messages]
    assert stored[1].provider_payload["content"] == first
    assert stored[3].provider_payload["content"] == second

    ctx2 = make_ctx(provider="anthropic", model="claude-opus-5-5", tool_names=ctx.tool_names)
    history2 = [*stored, build_user_message(ctx2, text="thanks")]
    assert run_turn(ctx2, history2, RecordingIO(), provider=llm).status == "done"

    c1, c2, c3 = msgs.calls
    # system prompt and tools identical on every request
    assert c1["system"] == c2["system"] == c3["system"] == SYSTEM_PROMPT
    assert c1["tools"] == c2["tools"] == c3["tools"]
    assert [t["name"] for t in c3["tools"]] == list(ctx.tool_names)
    # every earlier request's messages are a byte-identical prefix of the later ones
    dump = lambda m: json.dumps(m, sort_keys=True)  # noqa: E731
    assert dump(c3["messages"][:len(c2["messages"])]) == dump(c2["messages"])
    assert dump(c2["messages"][:len(c1["messages"])]) == dump(c1["messages"])
    # the raw assistant content is replayed exactly (thinking + signature included)
    assert c3["messages"][1] == {"role": "assistant", "content": first}
    assert c3["messages"][3] == {"role": "assistant", "content": second}
    assert c3["messages"][2]["content"][0]["type"] == "tool_result"
    assert c3["messages"][2]["content"][0]["tool_use_id"] == "toolu_A"


def test_tool_message_and_event_merge_into_one_user_message():
    history = [
        user("connect"),
        StoredMessage(role="assistant", content=[], provider_payload={
            "provider": "anthropic", "model": "m", "content": [
                {"type": "tool_use", "id": "toolu_C", "name": "request_connection_credentials",
                 "input": {"connection_name": "a-org", "connection_type": "aws_org"}}]}),
        StoredMessage(role="tool", content=[{"type": "tool_result", "tool_use_id": "toolu_C",
                                             "content": "{}", "is_error": False}]),
        StoredMessage(role="event", content=[
            {"type": "text", "text": "<turn_context>y</turn_context>", "hidden": True},
            {"type": "event", "kind": "connection_result", "request_id": "r", "ok": True}]),
    ]
    msgs = to_api_messages(history)
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    blocks = msgs[2]["content"]
    assert blocks[0]["type"] == "tool_result"
    assert blocks[1]["text"] == "<turn_context>y</turn_context>"
    assert blocks[2]["text"].startswith('<system_event>{"kind":"connection_result"')
    assert to_api_messages(history) == msgs  # deterministic


def test_assistant_without_payload_uses_neutral_blocks():
    history = [user(), StoredMessage(role="assistant", content=[
        {"type": "text", "text": "hello"},
        {"type": "tool_use", "id": "t", "name": "list_accounts", "input": {}}])]
    assert to_api_messages(history)[1] == {"role": "assistant", "content": [
        {"type": "text", "text": "hello"},
        {"type": "tool_use", "id": "t", "name": "list_accounts", "input": {}}]}


# --- errors ------------------------------------------------------------------------------

def _status_error(code):
    req = httpx2.Request("POST", "https://api.anthropic.invalid/v1/messages")
    resp = httpx2.Response(code, request=req)
    return anthropic.APIStatusError("boom", response=resp, body=None)


@pytest.mark.parametrize("code", [429, 500, 529, 400, 401])
def test_api_errors_become_provider_errors(code):
    client, _ = make_client([_status_error(code)])
    with pytest.raises(ProviderError) as exc:
        provider(client).stream_turn("SYS", [user()], TOOLS, lambda *a: None)
    assert exc.value.code == "llm_unavailable"
    assert str(code) in exc.value.message or code in (401, 429)


def test_api_error_through_loop_is_failed():
    client, _ = make_client([_status_error(529)])
    ctx = make_ctx(provider="anthropic", model="claude-opus-5-5")
    res = run_turn(ctx, [build_user_message(ctx, text="x")], RecordingIO(),
                   provider=provider(client))
    assert res.status == "failed" and res.error_code == "llm_unavailable"


def test_connection_error():
    req = httpx2.Request("POST", "https://api.anthropic.invalid/v1/messages")
    client, _ = make_client([anthropic.APIConnectionError(request=req)])
    with pytest.raises(ProviderError):
        provider(client).stream_turn("SYS", [user()], TOOLS, lambda *a: None)


def test_unparseable_tool_json_is_retried():
    ok = FakeStream([], message([{"type": "text", "text": "fine"}]))
    bad = FakeStream([], None, raise_in_iter=ValueError("Unable to parse tool parameter JSON"))
    client, msgs = make_client([bad, ok])
    turn = provider(client).stream_turn("SYS", [user()], TOOLS, lambda *a: None)
    assert turn.content == [{"type": "text", "text": "fine"}] and len(msgs.calls) == 2
    client, _ = make_client([bad, bad, bad])
    with pytest.raises(ProviderError):
        provider(client).stream_turn("SYS", [user()], TOOLS, lambda *a: None)


def test_sdk_client_built_with_settings_key(monkeypatch):
    monkeypatch.setenv("ROLEMGR_ANTHROPIC_API_KEY", "sk-test-not-real")
    get_settings.cache_clear()
    p = AnthropicProvider("claude-opus-5-5")
    assert isinstance(p.client, anthropic.Anthropic)
    assert p.client.max_retries == 3
