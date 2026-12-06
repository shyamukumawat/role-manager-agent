"""A small Server-Sent Events parser (WHATWG "event stream interpretation").

Feed it decoded lines (without their line endings, e.g. from ``httpx.Response.iter_lines``):

- a blank line dispatches the pending event;
- lines starting with ``:`` are comments (the server's ``: ping`` keep-alives) and are ignored;
- ``field: value`` (one optional space after the colon is removed); a line without a colon is a
  field with an empty value;
- several ``data`` lines are joined with ``\\n``;
- ``id`` sets the last event id, which sticks for the following events (as in browsers);
- ``event`` sets the type (default ``message``); ``retry`` and unknown fields are ignored;
- an event without any ``data`` line is not dispatched;
- an incomplete event at the end of the stream is discarded.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass


@dataclass(frozen=True)
class SSEEvent:
    event: str
    data: str
    id: str | None = None


class SSEParser:
    def __init__(self) -> None:
        self.last_event_id: str | None = None
        self._event = ""
        self._data: list[str] = []
        self._has_data = False

    def feed(self, line: str) -> SSEEvent | None:
        """Process one line; return an event when this line completes one."""
        line = line.rstrip("\r\n")
        if line == "":
            return self._dispatch()
        if line.startswith(":"):
            return None
        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data.append(value)
            self._has_data = True
        elif field == "event":
            self._event = value
        elif field == "id":
            if "\0" not in value:
                self.last_event_id = value
        return None

    def _dispatch(self) -> SSEEvent | None:
        has_data, data, event = self._has_data, "\n".join(self._data), self._event
        self._event, self._data, self._has_data = "", [], False
        if not has_data:
            return None
        return SSEEvent(event=event or "message", data=data, id=self.last_event_id)


def iter_sse(lines: Iterable[str]) -> Iterator[SSEEvent]:
    """Yield the events in ``lines``."""
    parser = SSEParser()
    for line in lines:
        ev = parser.feed(line)
        if ev is not None:
            yield ev
