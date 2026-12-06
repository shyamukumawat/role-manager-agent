"""Chat sessions over the API, and the resumable event stream (docs/api/phase2.md)."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx

from rolemgr_cli.client import ApiClient
from rolemgr_cli.errors import ApiError, CliError, ConnectionLost
from rolemgr_cli.sse import SSEEvent, iter_sse

MAX_RECONNECTS = 3
# Seconds to wait before reconnect attempt 1, 2, 3 (tests set these to 0).
RECONNECT_DELAYS = (0.5, 1.0, 2.0)


@dataclass(frozen=True)
class ChatEvent:
    seq: int | None
    type: str
    data: dict[str, Any]

    @property
    def turn_id(self) -> str | None:
        value = self.data.get("turn_id")
        return str(value) if value is not None else None


def to_chat_event(sse: SSEEvent) -> ChatEvent | None:
    """Decode an SSE event; ``None`` if its data isn't a JSON object."""
    try:
        data = json.loads(sse.data)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    seq: int | None
    try:
        seq = int(sse.id) if sse.id is not None else None
    except ValueError:
        seq = None
    return ChatEvent(seq=seq, type=sse.event, data=data)


def create_session(client: ApiClient, title: str | None = None) -> dict[str, Any]:
    return client.post("/chat/sessions", json={"title": title} if title else {})


def list_sessions(client: ApiClient, limit: int = 20) -> dict[str, Any]:
    return client.get("/chat/sessions", limit=limit)


class ChatSession:
    """One chat: its metadata, the last event ``seq`` seen, and its API calls."""

    def __init__(self, client: ApiClient, info: dict[str, Any]) -> None:
        self.client = client
        self.info = info
        self.id = str(info["id"])
        self.last_seq = 0

    @property
    def path(self) -> str:
        return f"/chat/sessions/{self.id}"

    @classmethod
    def create(cls, client: ApiClient, title: str | None = None) -> ChatSession:
        return cls(client, create_session(client, title))

    @classmethod
    def load(cls, client: ApiClient, session_id: str) -> ChatSession:
        return cls(client, client.get(f"/chat/sessions/{session_id}"))

    # ------------------------------------------------------------ messages

    def post_message(self, content: str) -> dict[str, Any]:
        return self.client.post(f"{self.path}/messages", json={"content": content})

    def post_event(self, event: dict[str, Any]) -> dict[str, Any]:
        return self.client.post(f"{self.path}/messages", json={"event": event})

    def cancel(self) -> bool:
        """Ask the server to stop the active turn. False if there was none."""
        try:
            self.client.post(f"{self.path}/cancel")
        except ApiError as exc:
            if exc.code == "no_active_turn":
                return False
            raise
        return True

    def messages(self, *, page_size: int = 100) -> Iterator[dict[str, Any]]:
        """Every visible message, oldest first (follows ``next_after_seq``)."""
        after = 0
        while True:
            page = self.client.get(f"{self.path}/messages", after_seq=after, limit=page_size)
            items = page.get("items") or []
            yield from items
            nxt = page.get("next_after_seq")
            if nxt is None or not items or nxt <= after:
                return
            after = nxt

    # ------------------------------------------------------------ events

    def events(self, *, until_turn: str | None = None, resume: bool = False) -> Iterator[ChatEvent]:
        """Yield the events after :attr:`last_seq`, advancing it as they arrive.

        Ends when the server closes the stream or, with ``until_turn``, as soon as that turn's
        ``turn_finished`` arrives. A dropped connection (a read error, a failed reconnect, or a
        close before ``until_turn`` finished) is retried with ``Last-Event-ID: <last seq>`` up to
        :data:`MAX_RECONNECTS` times in a row; the counter resets whenever events get through.
        ``resume=True`` sends ``Last-Event-ID`` on the first connection too.
        """
        failures = 0
        while True:
            headers = {"Last-Event-ID": str(self.last_seq)} if resume else {}
            progressed = False
            try:
                with self.client.stream(
                    f"{self.path}/events", params={"after_seq": self.last_seq}, headers=headers
                ) as resp:
                    for sse in iter_sse(resp.iter_lines()):
                        ev = to_chat_event(sse)
                        if ev is None:
                            continue
                        if ev.seq is not None:
                            if ev.seq <= self.last_seq:
                                continue  # already seen (replayed after a reconnect)
                            self.last_seq = ev.seq
                        progressed = True
                        yield ev
                        if until_turn and ev.type == "turn_finished" and ev.turn_id == until_turn:
                            return
                if until_turn is None:
                    return
                # Closed before our turn finished: treat it like a dropped connection.
            except (httpx.TransportError, ConnectionLost):
                pass
            if progressed:
                failures = 0
            failures += 1
            if failures > MAX_RECONNECTS:
                raise CliError(
                    "Lost the connection to the chat stream.",
                    hint=f"The assistant may still be working. Resume with "
                    f"`rolemgr chat --session {self.id}`.",
                )
            time.sleep(RECONNECT_DELAYS[min(failures, len(RECONNECT_DELAYS)) - 1])
            resume = True
