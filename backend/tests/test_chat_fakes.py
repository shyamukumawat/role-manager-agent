"""Fakes for the agent interface (src.agent) used by the chat/usage tests.

chat-api only talks to the agent through `src.agent.{llm_configured, tools_for,
build_user_message, run_turn}`, so the tests replace exactly those four functions. Turns run
inline (runner.submit -> runner.run_turn_job) so a POST returns after its turn has finished.
"""

import json
from collections.abc import Callable
from typing import Any

import src.agent as agent_pkg
from src.agent.interface import (
    EVENT_CREDENTIALS_REQUEST,
    EVENT_TEXT_DELTA,
    EVENT_THINKING_DELTA,
    EVENT_TOOL_FINISHED,
    EVENT_TOOL_STARTED,
    StoredMessage,
    TurnContext,
    TurnIO,
    TurnResult,
    Usage,
)
from src.chat import runner
from src.common.errors import ValidationFailed

API = "/api/v1"
HIDDEN_CONTEXT = "operator context: SECRET-CONTEXT-MARKER"
THINKING_MARKER = "RAW-THINKING-MARKER"
ALLOWED_EVENT_KEYS = {"kind", "request_id", "connection_name", "ok", "connection_id",
                      "error_code"}

Script = Callable[[TurnContext, list[StoredMessage], TurnIO], TurnResult]


def default_script(ctx: TurnContext, history: list[StoredMessage], io: TurnIO) -> TurnResult:
    io.emit(EVENT_THINKING_DELTA, {"text": "Let me look."})
    io.emit(EVENT_TOOL_STARTED, {"tool_use_id": "t1", "name": "list_accounts",
                                 "label": "Listing accounts"})
    io.emit(EVENT_TOOL_FINISHED, {"tool_use_id": "t1", "name": "list_accounts", "ok": True,
                                  "summary": "2 accounts"})
    io.emit(EVENT_TEXT_DELTA, {"text": "Hello "})
    io.emit(EVENT_TEXT_DELTA, {"text": "world"})
    io.append_message(StoredMessage(
        role="assistant",
        content=[{"type": "text", "text": "Hello world"}],
        provider_payload={"provider": "fake", "model": ctx.model,
                          "content": [{"type": "thinking", "thinking": THINKING_MARKER}]},
    ))
    usage = Usage(input_tokens=100, output_tokens=20, cache_read_tokens=50)
    io.record_usage(ctx.provider, ctx.model, usage)
    return TurnResult(status="done", usage=usage)


def credentials_script(ctx: TurnContext, history: list[StoredMessage], io: TurnIO) -> TurnResult:
    io.emit(EVENT_CREDENTIALS_REQUEST, {
        "request_id": "req-1", "provider": "aws", "connection_name": "my-account",
        "connection_type": "aws_account", "message": "Enter the broker's access key",
    })
    io.append_message(StoredMessage(role="assistant",
                                    content=[{"type": "text", "text": "Waiting for keys"}]))
    return TurnResult(status="awaiting_input")


class FakeAgent:
    def __init__(self) -> None:
        self.configured = True
        self.tools: tuple[str, ...] = ("list_accounts", "get_principal_access")
        self.script: Script = default_script
        self.run_calls: list[tuple[TurnContext, list[StoredMessage]]] = []
        self.build_calls: list[dict[str, Any]] = []

    def llm_configured(self) -> bool:
        return self.configured

    def tools_for(self, user) -> tuple[str, ...]:
        return self.tools

    def build_user_message(self, ctx: TurnContext, *, text: str | None = None,
                           event: dict[str, Any] | None = None) -> StoredMessage:
        """Mimics the contract's validation; the real one belongs to agent-core."""
        self.build_calls.append({"ctx": ctx, "text": text, "event": event})
        hidden = {"type": "text", "text": HIDDEN_CONTEXT, "hidden": True}
        if event is not None:
            if event.get("kind") != "connection_result" or set(event) - ALLOWED_EVENT_KEYS:
                raise ValidationFailed("Invalid event", code="invalid_event")
            return StoredMessage(role="event", content=[hidden, {"type": "event", **event}])
        return StoredMessage(role="user", content=[hidden, {"type": "text", "text": text}])

    def run_turn(self, ctx: TurnContext, history: list[StoredMessage], io: TurnIO) -> TurnResult:
        self.run_calls.append((ctx, history))
        return self.script(ctx, history, io)


def install_fake_agent(monkeypatch) -> FakeAgent:
    fake = FakeAgent()
    for name in ("llm_configured", "tools_for", "build_user_message", "run_turn"):
        monkeypatch.setattr(agent_pkg, name, getattr(fake, name), raising=False)
    monkeypatch.setattr(runner, "submit", runner.run_turn_job)  # run turns inline
    return fake


def install_no_run(monkeypatch) -> list:
    """Leave posted turns `queued` (nothing picks them up)."""
    submitted: list = []
    monkeypatch.setattr(runner, "submit", lambda turn_id, user: submitted.append((turn_id, user)))
    return submitted


def new_session(client, **body) -> dict:
    r = client.post(f"{API}/chat/sessions", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def post(client, sid: str, **body):
    return client.post(f"{API}/chat/sessions/{sid}/messages", json=body)


def parse_sse(body: str) -> list[dict[str, Any]]:
    events = []
    for block in body.split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        item: dict[str, Any] = {}
        for line in block.splitlines():
            key, _, value = line.partition(": ")
            item[key] = value
        events.append({"id": int(item["id"]), "event": item["event"],
                       "data": json.loads(item["data"])})
    return events


def read_stream(client, sid: str, *, params=None, headers=None) -> tuple[str, Any]:
    with client.stream("GET", f"{API}/chat/sessions/{sid}/events", params=params,
                       headers=headers) as r:
        body = r.read().decode()
        return body, r
