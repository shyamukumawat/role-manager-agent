"""The SSE parser."""

from __future__ import annotations

from rolemgr_cli.chat.api import to_chat_event
from rolemgr_cli.sse import SSEEvent, SSEParser, iter_sse


def lines(text: str) -> list[str]:
    return text.split("\n")


def test_basic_event_with_id_and_type():
    events = list(iter_sse(lines('id: 42\nevent: text_delta\ndata: {"text":"hi"}\n\n')))
    assert events == [SSEEvent(event="text_delta", data='{"text":"hi"}', id="42")]


def test_multiline_data_is_joined_with_newlines():
    text = "event: notice\ndata: first\ndata: second\ndata:third\n\n"
    (event,) = iter_sse(lines(text))
    assert event.data == "first\nsecond\nthird"
    assert event.event == "notice"


def test_ping_comments_are_ignored():
    text = ": ping\n\n: ping\n\nid: 1\nevent: turn_started\n: comment inside\ndata: {}\n\n"
    events = list(iter_sse(lines(text)))
    assert [(e.id, e.event, e.data) for e in events] == [("1", "turn_started", "{}")]


def test_defaults_sticky_id_and_crlf():
    text = "data: a\r\n\r\nid: 7\r\ndata: b\r\n\r\ndata: c\r\n\r\n"
    events = list(iter_sse(text.splitlines()))
    assert [(e.event, e.data, e.id) for e in events] == [
        ("message", "a", None),
        ("message", "b", "7"),
        ("message", "c", "7"),  # the last event id sticks, as in browsers
    ]


def test_field_without_space_without_colon_and_unknown_fields():
    parser = SSEParser()
    for line in ["retry: 3000", "foo: bar", "event:x", "data", ""]:
        result = parser.feed(line)
    assert result == SSEEvent(event="x", data="", id=None)


def test_event_without_data_is_not_dispatched_and_incomplete_tail_dropped():
    text = "event: turn_started\n\nid: 3\nevent: text_delta\ndata: {}"
    assert list(iter_sse(lines(text))) == []


def test_only_one_leading_space_is_stripped():
    (event,) = iter_sse(lines("data:   indented\n\n"))
    assert event.data == "  indented"


def test_to_chat_event_decodes_json_and_seq():
    ev = to_chat_event(SSEEvent("text_delta", '{"turn_id":"t","text":"x"}', "12"))
    assert ev is not None and ev.seq == 12 and ev.turn_id == "t" and ev.data["text"] == "x"
    assert to_chat_event(SSEEvent("text_delta", "not json", "1")) is None
    assert to_chat_event(SSEEvent("text_delta", "[1]", "1")) is None
