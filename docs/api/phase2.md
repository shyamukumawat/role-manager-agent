# rolemgr API contract — Phase 2 (chat)

Extends `phase1.md`. All its conventions apply: base `/api/v1`, bearer auth, the error body, cursor lists, 422 for bad ids.
**Source of truth** for chat-api, agent-core and cli. Changed only by the lead.

Capability `chat.use` (viewer, admin, super_admin) is needed for every `/chat/*` endpoint.
**Chats are private.** Only the owner can see or use a session. Another person's session id returns `404 session_not_found`, whatever their role.

## Concepts
- **Session:** one conversation. Its LLM provider/model, system prompt and tool list are **fixed when the session is created**.
- **Message:** an append-only row with a `seq` number per session.
  `role` is one of:
  - `user`: what the operator typed
  - `assistant`: the model's reply, including its tool calls
  - `tool`: tool results
  - `event`: something that happened outside the chat, e.g. a connection was registered
- **Turn:** one run of the agent, started by a `user` or `event` message. At most **one active turn** (queued or running) per session.
  `status` is one of `queued | running | awaiting_input | done | max_steps | refused | cancelled | failed`.
- **Event:** a streaming notification (SSE) with its own `seq` per session. Events are stored, so a client that reconnects resumes with `after_seq`.

## Sessions
### `POST /chat/sessions` → 201
Request: `{"title": "optional, ≤120 chars"}`
Response `Session`:
```json
{"id":"uuid","title":"New chat","provider":"anthropic","model":"claude-opus-5-5",
 "status":"active","turn_count":0,"created_at":"…","last_message_at":null,"active_turn":null,
 "last_event_seq":0}
```
`last_event_seq` is the `seq` of the newest stored event (0 if none); a resuming client streams from it.
`active_turn` is `null` or `{"id":"uuid","status":"queued|running|awaiting_input"}`.

The title defaults to `"New chat"`. After the first message, the server sets it to the first 60 characters of that message, if the caller gave no title.

Errors:
- `503 llm_not_configured`: no API key is set for the configured provider.

### `GET /chat/sessions` → 200
The caller's sessions, newest `last_message_at` first. Cursor list of `Session`.
`?status=active|archived` (default `active`).

### `GET /chat/sessions/{id}` → 200 `Session`
### `PATCH /chat/sessions/{id}` → 200 `Session`
Request: `{"title"?: str, "status"?: "archived"|"active"}`

## Messages
### `GET /chat/sessions/{id}/messages?after_seq=0&limit=100` → 200
```json
{"items":[{"seq":1,"role":"user","turn_id":"uuid","created_at":"…",
           "content":[{"type":"text","text":"what can bob do?"}]}],
 "next_after_seq": 1}
```
- `content` uses the neutral block types (see `backend/src/agent/interface.py`): `text`, `tool_use`, `tool_result`, `event`.
- **Blocks with `hidden: true` are removed** from responses.
- **Raw provider payloads (thinking) are never returned.**
- `limit` is 1–500 (default 100). `next_after_seq` is the `seq` to pass as `after_seq` for the next page, or `null` when there are no more stored rows. A page may hold fewer than `limit` items, because fully hidden messages are skipped.

### `POST /chat/sessions/{id}/messages` → 202
The body must contain exactly one of the two forms:
```json
{"content": "what can bob do?"}
{"event": {"kind":"connection_result","request_id":"uuid","connection_name":"my-account",
           "ok":true,"connection_id":"uuid","error_code":null}}
```
Response: `{"turn_id":"uuid","message_seq":7}`. The turn runs in the background; follow it on the event stream.

If the previous turn is `awaiting_input`, a new message closes it: that turn's status becomes `done`.

Errors:
| HTTP | code | when |
|---|---|---|
| 409 | `turn_in_progress` | a turn is `queued` or `running` (`details.turn_id`) |
| 409 | `session_archived` | |
| 409 | `session_full` | 50 turns reached (`chat_max_turns_per_session`); start a new chat |
| 422 | `validation_error` | empty content, content over 8000 chars, or both/neither of `content` and `event` |
| 422 | `invalid_event` | unknown `kind`, or a key that isn't allowed. **Allowed keys for `connection_result`:** `kind`, `request_id`, `connection_name`, `ok`, `connection_id`, `error_code`. Secrets can never pass through this path. |
| 429 | `budget_exceeded` | daily token budget used up. `details: {"limit":N,"used":M,"resets_at":"…"}` |
| 429 | `rate_limited` | more than 10 turns per minute per person |
| 503 | `llm_not_configured` | |

### `POST /chat/sessions/{id}/cancel` → 202
Response: `{"turn_id":"uuid"}`. The agent stops at its next step, and the turn ends with status `cancelled`. An `awaiting_input` turn becomes `cancelled` at once.

Errors:
- `409 no_active_turn`

## Event stream (SSE)
### `GET /chat/sessions/{id}/events?after_seq=0`
`Content-Type: text/event-stream`. The `Last-Event-ID` header, if sent, takes precedence over `after_seq`.

Each event looks like this:
```
id: 42
event: text_delta
data: {"turn_id":"uuid","text":"Bob has "}

```
- Every `data` includes `turn_id`.
- The server sends `: ping` comments every 15 s.
- **The stream closes** once it has sent everything after `after_seq` **and** the session has no `queued`/`running` turn. In practice, a client that posts a message and then opens the stream receives the whole turn, and the stream ends after `turn_finished`.

| event | data (besides `turn_id`) | CLI shows |
|---|---|---|
| `turn_started` | `{}` | spinner |
| `thinking_delta` | `{"text"}`: a **summary** of the model's reasoning | dim/italic "thinking" text |
| `text_delta` | `{"text"}`: reply text, in chunks of ~100 ms | streamed answer |
| `tool_started` | `{"tool_use_id","name","label"}`; `label` is human-friendly, e.g. "Looking up bob's access" | `🔎 label…` |
| `tool_finished` | `{"tool_use_id","name","ok":bool,"summary"}`; `summary` is short, e.g. "3 policies, 1 group" | `✓ summary` / `✗ summary` |
| `credentials_request` | `{"request_id","provider":"aws","connection_name","connection_type":"aws_account"\|"aws_org","message"}` | runs the secure credentials flow (below) |
| `notice` | `{"level":"info"\|"warning","message"}` | a dim line |
| `turn_finished` | `{"status", "error_code"?, "error_message"?, "usage":{"input_tokens","output_tokens"}}` | ends the reply |

`error_code` values in `turn_finished`:
- `llm_unavailable`: provider error after retries
- `llm_refused`: the model declined, even after fallback
- `max_steps`: the step limit was reached
- `internal_error`

## Secure credentials flow (guided setup)
The model **never** sees AWS secrets.
1. A super_admin asks for help connecting AWS. The agent calls its `request_connection_credentials` tool. Only super_admins get this tool (`connection.manage`).
2. The server emits `credentials_request`, and the turn ends with status `awaiting_input`.
3. The CLI asks for the access key id, then the secret access key **with hidden input**, in the user's own terminal. It calls `POST /connections` (Phase 1) directly with them.
4. The CLI posts an event message:
   - on success: `{"event":{"kind":"connection_result","request_id",...,"ok":true,"connection_id":"…"}}`
   - on failure: `ok:false`, `"error_code":"<code from /connections>"`
   - if the user aborts (Ctrl-C): `ok:false`, `"error_code":"user_cancelled"`
   - if the server can't be reached: `ok:false`, `"error_code":"network_error"`
5. A new turn starts, and the agent continues the guide (e.g. it runs `refresh_account`).

## Setup templates
Capability: `inventory.read`.
- `GET /setup/templates` → `200 {"items":[{"name":"rolemgr-broker.yaml","size":1234,"description":"…"}]}`
- `GET /setup/templates/{name}` → `200`, `Content-Type: application/yaml`, file body.
  - `name` must match `^[a-z0-9-]+\.yaml$` and be a file in `setup_templates_dir`; otherwise `404 template_not_found`.

## Usage
### `GET /usage?days=7` → 200
```json
{"person_id":"uuid",
 "budget":{"daily_tokens":2000000,"used_today":12345,"resets_at":"2026-12-07T00:00:00Z"},
 "days":[{"date":"2026-12-06","input_tokens":1000,"output_tokens":200,"cache_read_tokens":5000,"llm_calls":4}]}
```
- `?days=` is 1–90. The `days` list covers every day in the window, oldest first; days without usage are zero-filled.
- `?person_id=` lets you see someone else's usage. It needs `audit.read_all` (super_admin); otherwise `403 insufficient_permissions`.
- `daily_tokens: 0` means no budget.
- **Budget arithmetic:**
  - used = `input_tokens + output_tokens` since 00:00 UTC
  - `cache_read_tokens` do not count
  - `input_tokens` here means **uncached** input only

## Audit (new actions)
- `chat.session_created`
- `chat.turn_failed`: `details.error_code`
- `chat.credentials_requested`: `details.connection_name`; never secret values

Tools with side effects (e.g. `refresh_account`) call the existing services, which already write the audit log (actor = the operator).
