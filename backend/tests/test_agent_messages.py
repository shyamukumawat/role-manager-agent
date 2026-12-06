"""build_user_message: hidden context, event validation, llm_configured, provider factory."""

import uuid

import pytest
from agent_fixtures import make_ctx, seed_org

from src.agent import build_user_message, llm_configured
from src.agent.llm import get_provider
from src.agent.llm.anthropic import AnthropicProvider
from src.agent.llm.base import ProviderError
from src.agent.llm.fake import FakeProvider
from src.common.errors import ValidationFailed
from src.config import get_settings

RID = str(uuid.uuid4())


def good_event(**over):
    ev = {"kind": "connection_result", "request_id": RID, "connection_name": "example-org",
          "ok": True, "connection_id": str(uuid.uuid4()), "error_code": None}
    ev.update(over)
    return ev


def test_user_message_has_hidden_context_then_text(db):
    seed_org(db)
    ctx = make_ctx("admin")
    msg = build_user_message(ctx, text="what can bob do?")
    assert msg.role == "user" and msg.provider_payload is None
    hidden, text = msg.content
    assert hidden["hidden"] is True and hidden["type"] == "text"
    assert text == {"type": "text", "text": "what can bob do?"}
    ctx_text = hidden["text"]
    assert ctx_text.startswith("<turn_context>") and ctx_text.endswith("</turn_context>")
    assert "admin@example.com" in ctx_text and "rolemgr role: admin" in ctx_text
    assert "utc_now: " in ctx_text
    assert "example-org (aws_org, active)" in ctx_text
    assert "accounts: 2 (nonprod: 1, prod: 1)" in ctx_text
    # AWS-sourced free text (tags) never goes into the context block
    assert "IGNORE" not in ctx_text


def test_user_message_without_data():
    msg = build_user_message(make_ctx(), text="hi")
    assert "connections: none registered yet" in msg.content[0]["text"]


@pytest.mark.parametrize("kwargs", [{}, {"text": "a", "event": good_event()}, {"text": "  "}])
def test_exactly_one_non_empty_input(kwargs):
    with pytest.raises(ValidationFailed) as exc:
        build_user_message(make_ctx(), **kwargs)
    assert exc.value.code == "validation_error"


def test_event_message():
    msg = build_user_message(make_ctx(), event=good_event(ok=False, connection_id=None,
                                                          error_code="assume_role_failed"))
    assert msg.role == "event"
    hidden, event = msg.content
    assert hidden["hidden"] is True
    assert event == {"type": "event", "kind": "connection_result", "request_id": RID,
                     "connection_name": "example-org", "ok": False, "connection_id": None,
                     "error_code": "assume_role_failed"}


def test_event_minimal_keys():
    msg = build_user_message(make_ctx(), event={"kind": "connection_result",
                                                "request_id": RID, "ok": False,
                                                "error_code": "user_cancelled"})
    assert msg.content[1]["error_code"] == "user_cancelled"


@pytest.mark.parametrize("event", [
    "nope",
    {"kind": "something_else", "request_id": RID, "ok": True},
    good_event(secret_access_key="wJalr"),
    good_event(credentials={"access_key_id": "AKIA"}),
    good_event(request_id="not-a-uuid"),
    good_event(ok="yes"),
    good_event(connection_name="Bad Name!"),
    good_event(connection_id="123"),
    good_event(error_code="Not A Code; drop table"),
    {"kind": "connection_result", "ok": True},
])
def test_invalid_events_rejected(event):
    with pytest.raises(ValidationFailed) as exc:
        build_user_message(make_ctx(), event=event)
    assert exc.value.code == "invalid_event"


def test_llm_configured(monkeypatch):
    assert llm_configured() is True  # conftest forces the fake provider
    monkeypatch.setenv("ROLEMGR_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ROLEMGR_ANTHROPIC_API_KEY", "")
    get_settings.cache_clear()
    assert llm_configured() is False
    monkeypatch.setenv("ROLEMGR_ANTHROPIC_API_KEY", "sk-test-not-real")
    get_settings.cache_clear()
    assert llm_configured() is True
    monkeypatch.setenv("ROLEMGR_LLM_PROVIDER", "other")
    get_settings.cache_clear()
    assert llm_configured() is False


def test_get_provider():
    assert isinstance(get_provider("fake", "m"), FakeProvider)
    p = get_provider("anthropic", "claude-opus-5-5")
    assert isinstance(p, AnthropicProvider) and p.model == "claude-opus-5-5"
    with pytest.raises(ProviderError):
        get_provider("nope", "m")
