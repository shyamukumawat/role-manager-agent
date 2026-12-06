"""FakeProvider: replays scripted assistant turns. Used by tests (`ROLEMGR_LLM_PROVIDER=fake`).

    from src.agent.llm import fake
    fake.set_script([
        fake.FakeTurn(text="Let me look.", tool_calls=[("list_accounts", {})]),
        fake.FakeTurn(text="You have 3 accounts."),
    ])

Each `stream_turn` call pops the next scripted turn (from the provider's own script if one was
given, else from the module-level script). With nothing scripted it answers with a short canned
text, so chat-api tests work without setup. Every call is recorded in `calls` / `CALLS`.
"""

from __future__ import annotations

import copy
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any

from src.agent.interface import EVENT_TEXT_DELTA, EVENT_THINKING_DELTA, StoredMessage, Usage
from src.agent.llm.base import (
    STOP_END_TURN,
    STOP_TOOL_USE,
    AssistantTurn,
    Notice,
    OnEvent,
    ProviderError,
    ToolSpec,
)

DEFAULT_REPLY = "(fake) Hello! I'm the rolemgr assistant."


@dataclass
class FakeTurn:
    text: str | None = None
    thinking: str | None = None
    tool_calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    stop_reason: str | None = None  # default: tool_use if tool_calls else end_turn
    error: str | None = None  # raise ProviderError(error) instead of answering
    usage: Usage = field(default_factory=lambda: Usage(input_tokens=10, output_tokens=5))
    notices: list[Notice] = field(default_factory=list)


_lock = threading.Lock()
_SCRIPT: list[FakeTurn] = []
CALLS: list[dict[str, Any]] = []


def set_script(turns: list[FakeTurn]) -> None:
    with _lock:
        _SCRIPT[:] = list(turns)
        CALLS.clear()


def remaining() -> int:
    with _lock:
        return len(_SCRIPT)


class FakeProvider:
    name = "fake"

    def __init__(self, model: str = "fake-model", script: list[FakeTurn] | None = None) -> None:
        self.model = model
        self._script = list(script) if script is not None else None
        self.calls: list[dict[str, Any]] = []

    def _next(self) -> FakeTurn:
        if self._script is not None:
            return self._script.pop(0) if self._script else FakeTurn(text=DEFAULT_REPLY)
        with _lock:
            return _SCRIPT.pop(0) if _SCRIPT else FakeTurn(text=DEFAULT_REPLY)

    def stream_turn(self, system: str, history: list[StoredMessage], tools: list[ToolSpec],
                    on_event: OnEvent) -> AssistantTurn:
        call = {"system": system, "history": copy.deepcopy(list(history)),
                "tools": list(tools)}
        self.calls.append(call)
        with _lock:
            CALLS.append(call)
        turn = self._next()
        if turn.error:
            raise ProviderError(turn.error)

        raw: list[dict[str, Any]] = []
        neutral: list[dict[str, Any]] = []
        if turn.thinking:
            on_event(EVENT_THINKING_DELTA, {"text": turn.thinking})
            raw.append({"type": "thinking", "thinking": turn.thinking, "signature": "fake-sig"})
        if turn.text:
            for i in range(0, len(turn.text), 20):
                on_event(EVENT_TEXT_DELTA, {"text": turn.text[i:i + 20]})
            raw.append({"type": "text", "text": turn.text})
            neutral.append({"type": "text", "text": turn.text})
        for name, args in turn.tool_calls:
            block = {"type": "tool_use", "id": f"toolu_{uuid.uuid4().hex[:16]}", "name": name,
                     "input": args}
            raw.append(block)
            neutral.append(dict(block))
        stop = turn.stop_reason or (STOP_TOOL_USE if turn.tool_calls else STOP_END_TURN)
        return AssistantTurn(
            content=neutral,
            payload={"provider": "fake", "model": self.model, "content": raw},
            stop_reason=stop,
            model=self.model,
            usage=Usage(**vars(turn.usage)),
            notices=list(turn.notices),
            refusal_category="test" if stop == "refusal" else None,
        )
