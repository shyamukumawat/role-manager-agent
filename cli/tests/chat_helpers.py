"""Helpers for the chat tests: contract-shaped sessions and SSE bodies."""

from __future__ import annotations

import json
from typing import Any

import httpx

SID = "0193a5b0-0000-7000-8000-00000000c001"
SID2 = "0193a5b0-0000-7000-8000-00000000c002"
TID = "0193a5b0-0000-7000-8000-00000000d001"
TID2 = "0193a5b0-0000-7000-8000-00000000d002"
REQ_ID = "0193a5b0-0000-7000-8000-00000000e001"
CONN_ID = "0193a5b0-0000-7000-8000-0000000000c1"
NOW = "2026-12-06T10:30:00Z"


def session(**over: Any) -> dict[str, Any]:
    s = {
        "id": SID,
        "title": "New chat",
        "provider": "anthropic",
        "model": "claude-opus-5-5",
        "status": "active",
        "turn_count": 0,
        "created_at": NOW,
        "last_message_at": None,
        "active_turn": None,
        "last_event_seq": 0,
    }
    s.update(over)
    return s


def ev(seq: int, type_: str, turn: str = TID, **data: Any) -> tuple[int, str, dict[str, Any]]:
    return seq, type_, {"turn_id": turn, **data}


def sse(*events: tuple[int, str, dict[str, Any]], ping: bool = True) -> str:
    parts = [": ping\n\n"] if ping else []
    for seq, type_, data in events:
        parts.append(f"id: {seq}\nevent: {type_}\ndata: {json.dumps(data)}\n\n")
    return "".join(parts)


def stream(*events: tuple[int, str, dict[str, Any]]) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=sse(*events).encode()
    )


class _Broken(httpx.SyncByteStream):
    """Sends ``text`` then fails with ``exc`` (a dropped connection, or a simulated Ctrl-C)."""

    def __init__(self, text: str, exc: BaseException) -> None:
        self.text, self.exc = text, exc

    def __iter__(self):
        yield self.text.encode()
        raise self.exc


def broken_stream(*events: tuple[int, str, dict[str, Any]], exc: BaseException) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=_Broken(sse(*events), exc)
    )


def simple_turn(turn: str = TID, start: int = 1, text: str = "Bob has **ReadOnlyAccess**."):
    return [
        ev(start, "turn_started", turn),
        ev(start + 1, "text_delta", turn, text=text),
        ev(
            start + 2,
            "turn_finished",
            turn,
            status="done",
            usage={"input_tokens": 1200, "output_tokens": 34},
        ),
    ]
