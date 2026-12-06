"""Claude (Anthropic Messages API) provider.

Request shape (verified against anthropic 2.17.0: resources/messages/messages.py `stream()` and
resources/beta/messages/messages.py `stream()`; types BetaThinkingConfigAdaptiveParam,
BetaOutputConfigParam, BetaFallbacksParam, BetaToolParam.eager_input_streaming):

    model, max_tokens, system (static per session), messages (append-only replay),
    thinking={"type": "adaptive", "display": <settings>}   # never budget_tokens / disabled
    output_config={"effort": <settings>}
    cache_control={"type": "ephemeral"}                    # top-level automatic caching
    tools=[{name, description, input_schema, eager_input_streaming: True}], tool_choice auto
    + with llm_server_fallbacks: client.beta.messages, betas=["server-side-fallback-2026-07-01"],
      fallbacks="default"
"""

from __future__ import annotations

import logging
from typing import Any

from src.agent.interface import (
    EVENT_TEXT_DELTA,
    EVENT_THINKING_DELTA,
    StoredMessage,
    Usage,
)
from src.agent.llm.base import (
    STOP_END_TURN,
    AssistantTurn,
    Notice,
    OnEvent,
    ProviderError,
    ToolSpec,
    event_text,
)
from src.config import Settings, get_settings

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
SDK_MAX_RETRIES = 3  # the SDK retries 408/409/429/5xx and connection errors with backoff
JSON_RETRIES = 2  # re-issue a step whose tool-input JSON could not be parsed at all

# Block types that may be echoed from BEFORE the last `fallback` block of a message. The API
# requires dropping thinking / redacted_thinking / tool_use / unknown model-internal blocks that
# precede the final fallback boundary (see the server-side fallback docs). We use no server
# tools, so text is the only other type that survives.
_KEEP_BEFORE_FALLBACK = frozenset({"text", "fallback"})


# --- history conversion ------------------------------------------------------------------

def _neutral_to_api(block: dict[str, Any]) -> dict[str, Any] | None:
    kind = block.get("type")
    if kind == "text":
        return {"type": "text", "text": block.get("text", "")}
    if kind == "tool_use":
        return {"type": "tool_use", "id": block["id"], "name": block["name"],
                "input": block.get("input") or {}}
    if kind == "tool_result":
        return {"type": "tool_result", "tool_use_id": block["tool_use_id"],
                "content": str(block.get("content", "")),
                "is_error": bool(block.get("is_error", False))}
    if kind == "event":
        return {"type": "text", "text": event_text(block)}
    return None


def replay_content(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The raw assistant content to send back. Unchanged, except for the documented fallback
    echo rule (a deterministic function of the stored blocks, so the prefix stays stable)."""
    last_fallback = max((i for i, b in enumerate(raw) if b.get("type") == "fallback"),
                        default=-1)
    if last_fallback < 0:
        return list(raw)
    return [b for i, b in enumerate(raw)
            if i >= last_fallback or b.get("type") in _KEEP_BEFORE_FALLBACK]


def _usable_payload(msg: StoredMessage) -> list[dict[str, Any]] | None:
    p = msg.provider_payload
    if isinstance(p, dict) and p.get("provider") == "anthropic" and isinstance(
        p.get("content"), list
    ):
        return p["content"]
    return None


def to_api_messages(history: list[StoredMessage]) -> list[dict[str, Any]]:
    """StoredMessage list -> Messages API `messages`.

    - assistant: raw provider payload replayed as stored (neutral blocks only if there is none)
    - user / tool / event: user-role messages; consecutive user-role messages are merged in
      order (deterministic), so a tool result followed by an event message is one user turn.
    - messages that end up empty are skipped (deterministic as well).
    """
    out: list[dict[str, Any]] = []
    for msg in history:
        if msg.role == "assistant":
            raw = _usable_payload(msg)
            if raw is not None:
                content = replay_content(raw)
            else:
                content = [c for b in msg.content
                           if b.get("type") in ("text", "tool_use")
                           and (c := _neutral_to_api(b)) is not None]
            if content:
                out.append({"role": "assistant", "content": content})
            continue
        blocks = [c for b in msg.content if (c := _neutral_to_api(b)) is not None]
        if not blocks:
            continue
        if out and out[-1]["role"] == "user":
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": "user", "content": blocks})
    return out


def tool_definitions(tools: list[ToolSpec]) -> list[dict[str, Any]]:
    return [{"name": t.name, "description": t.description, "input_schema": t.input_schema,
             "eager_input_streaming": True} for t in tools]


# --- response mapping --------------------------------------------------------------------

def block_to_raw(block: Any) -> dict[str, Any]:
    """Serialize a response content block exactly the way the SDK would send it back
    (anthropic/_utils/_json.py: exclude_unset, mode=json, by_alias, __api_exclude__)."""
    if isinstance(block, dict):
        return dict(block)
    return block.model_dump(mode="json", by_alias=True, exclude_unset=True,
                            exclude=getattr(block, "__api_exclude__", None))


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _usage(message: Any) -> Usage:
    u = _attr(message, "usage")
    if u is None:
        return Usage()
    iterations = _attr(u, "iterations") or []
    rows = list(iterations) if iterations else [u]
    total = Usage()
    for row in rows:
        total.input_tokens += int(_attr(row, "input_tokens", 0) or 0)
        total.output_tokens += int(_attr(row, "output_tokens", 0) or 0)
        total.cache_read_tokens += int(_attr(row, "cache_read_input_tokens", 0) or 0)
        total.cache_write_tokens += int(_attr(row, "cache_creation_input_tokens", 0) or 0)
    return total


def map_message(message: Any) -> AssistantTurn:
    raw = [block_to_raw(b) for b in (_attr(message, "content") or [])]
    model = str(_attr(message, "model", "") or "")
    stop_reason = _attr(message, "stop_reason") or STOP_END_TURN

    last_fallback = max((i for i, b in enumerate(raw) if b.get("type") == "fallback"),
                        default=-1)
    neutral: list[dict[str, Any]] = []
    for i, b in enumerate(raw):
        if b.get("type") == "text" and b.get("text"):
            neutral.append({"type": "text", "text": b["text"]})
        elif b.get("type") == "tool_use" and i > last_fallback:
            neutral.append({"type": "tool_use", "id": b["id"], "name": b["name"],
                            "input": b.get("input") if isinstance(b.get("input"), dict)
                            else {"__invalid_input__": b.get("input")}})

    notices: list[Notice] = []
    usage_obj = _attr(message, "usage")
    iterations = (_attr(usage_obj, "iterations") or []) if usage_obj is not None else []
    fallback_ran = any(_attr(it, "type") == "fallback_message" for it in iterations)
    if last_fallback >= 0 or fallback_ran:
        served = model or "a fallback model"
        notices.append(Notice("info", f"The primary model declined part of this request; "
                                      f"the reply was produced by fallback model {served}."))

    refusal_category = None
    if stop_reason == "refusal":
        details = _attr(message, "stop_details")
        refusal_category = _attr(details, "category") if details is not None else None

    return AssistantTurn(
        content=neutral,
        payload={"provider": "anthropic", "model": model, "content": raw},
        stop_reason=str(stop_reason),
        model=model,
        usage=_usage(message),
        notices=notices,
        refusal_category=refusal_category,
    )


# --- provider ----------------------------------------------------------------------------

class AnthropicProvider:
    name = "anthropic"

    def __init__(self, model: str, *, settings: Settings | None = None,
                 client: Any = None) -> None:
        self.model = model
        self.settings = settings or get_settings()
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic(api_key=self.settings.anthropic_api_key or None,
                                               max_retries=SDK_MAX_RETRIES)
        return self._client

    def build_request(self, system: str, history: list[StoredMessage],
                      tools: list[ToolSpec]) -> dict[str, Any]:
        s = self.settings
        kw: dict[str, Any] = {
            "model": self.model,
            "max_tokens": s.llm_max_tokens,
            "system": system,
            "messages": to_api_messages(history),
            "thinking": {"type": "adaptive", "display": s.llm_thinking_display},
            "output_config": {"effort": s.llm_effort},
            "cache_control": {"type": "ephemeral"},
        }
        if tools:
            kw["tools"] = tool_definitions(tools)
            kw["tool_choice"] = {"type": "auto"}
        if s.llm_server_fallbacks:
            kw["betas"] = [FALLBACK_BETA]
            kw["fallbacks"] = "default"
        return kw

    def stream_turn(self, system: str, history: list[StoredMessage], tools: list[ToolSpec],
                    on_event: OnEvent) -> AssistantTurn:
        import anthropic

        kw = self.build_request(system, history, tools)
        api = self.client.beta.messages if self.settings.llm_server_fallbacks \
            else self.client.messages
        for attempt in range(JSON_RETRIES + 1):
            try:
                with api.stream(**kw) as stream:
                    for event in stream:
                        _forward(event, on_event)
                    message = stream.get_final_message()
                return map_message(message)
            except anthropic.APIStatusError as exc:
                log.warning("Claude API error %s (request id %s)", exc.status_code,
                            getattr(exc, "request_id", None))
                raise ProviderError(_status_message(exc)) from exc
            except anthropic.APIConnectionError as exc:
                log.warning("Claude API connection error: %s", type(exc).__name__)
                raise ProviderError("Could not reach the Claude API.") from exc
            except anthropic.AnthropicError as exc:
                log.warning("Claude SDK error: %s", type(exc).__name__)
                raise ProviderError("The Claude API request failed.") from exc
            except ValueError as exc:
                # tool-input JSON the SDK could not parse at all (eager input streaming)
                log.warning("unparseable tool input from model (attempt %d)", attempt + 1)
                if attempt >= JSON_RETRIES:
                    raise ProviderError("The model produced an unreadable tool call.") from exc
        raise ProviderError("The Claude API request failed.")  # pragma: no cover


def _forward(event: Any, on_event: OnEvent) -> None:
    if _attr(event, "type") != "content_block_delta":
        return
    delta = _attr(event, "delta")
    dtype = _attr(delta, "type")
    if dtype == "thinking_delta":
        text = _attr(delta, "thinking")
        if text:
            on_event(EVENT_THINKING_DELTA, {"text": text})
    elif dtype == "text_delta":
        text = _attr(delta, "text")
        if text:
            on_event(EVENT_TEXT_DELTA, {"text": text})


def _status_message(exc: Any) -> str:
    status = getattr(exc, "status_code", None)
    if status == 401:
        return "The Claude API rejected the API key."
    if status == 429:
        return "The Claude API is rate limiting requests; try again shortly."
    if status is not None and status >= 500:
        return f"The Claude API is unavailable (HTTP {status})."
    return f"The Claude API rejected the request (HTTP {status})."
