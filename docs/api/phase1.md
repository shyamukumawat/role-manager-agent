# rolemgr API contract — Phase 1

**Source of truth** for backend and CLI. Change only through the lead.

- Base URL: `{server}/api/v1` (health endpoints are at the root, without the prefix)
- JSON in/out, UTF-8. Timestamps are ISO-8601 with timezone (`2026-12-06T10:30:00Z`).
- IDs are UUID strings.
- Auth: `Authorization: Bearer <access_token>` on every endpoint except health, `POST /auth/login` and `POST /auth/refresh`.
- **Every error** has this body (CLI must display `message`, and may branch on `code`):
  ```json
  {"error": {"code": "snake_case_code", "message": "Human readable", "details": {}}}
  ```
- Common errors on every authenticated endpoint:
  | HTTP | code | when |
  |---|---|---|
  | 401 | `invalid_token` | missing / invalid / expired access token, or login disabled |
  | 403 | `password_change_required` | `must_change_password` is true and the endpoint isn't `/auth/change-password`, `/auth/logout` or `/me` |
  | 403 | `insufficient_permissions` | role lacks the capability; `details.required` names it |
  | 422 | `validation_error` | bad body/query; `details.errors[] = {loc, msg, type}` |
  | 404 | `not_found` / specific `*_not_found` | |

Notes:
- A malformed (non-UUID) id in a path returns `422 validation_error`, not 404.
- A **locked** login (too many failed passwords) keeps its existing sessions. Only *new* logins are blocked, so an attacker guessing passwords can't log the real user out. **Disabled** logins lose every session.
- Lists return `{"items": [...], "next_cursor": "opaque-or-null"}` and accept `?limit=` (1–200, default 50) and `?cursor=`. Pass `next_cursor` back as `cursor` until it's `null`.

## Roles and capabilities (see `backend/src/common/capabilities.py`)
| capability | viewer | admin | super_admin |
|---|:-:|:-:|:-:|
| `people.read`, `inventory.read`, `jobs.read`, `access.read` | ✅ | ✅ | ✅ |
| `inventory.refresh`, `audit.read` (own events) | | ✅ | ✅ |
| `app.user.manage`, `connection.manage`, `inventory.manage`, `audit.read_all` | | | ✅ |

---

## Health (no auth, no prefix)
- `GET /healthz` → `200 {"status":"ok"}`
- `GET /readyz` → `200 {"status":"ok","database":"ok"}` or `503 {"status":"unavailable","database":"error"}`

---

## Auth

### Objects
**PersonOut**
```json
{
  "id": "uuid", "email": "alice@example.com", "display_name": "Alice",
  "kind": "human", "role": "admin", "status": "active",
  "has_login": true, "login_status": "active",
  "must_change_password": false,
  "last_login_at": "2026-12-06T10:00:00Z",
  "created_at": "...", "created_by": "uuid-or-null"
}
```
- `kind`: `human` | `service` (Phase 1 creates only `human`)
- `role`: `viewer` | `admin` | `super_admin` | `null` (null only for services)
- `status`: `active` | `offboarded`
- `login_status`: `active` | `disabled` | `locked` | `null` (null when `has_login` is false). `locked` is reported while `locked_until` is in the future.

**TokenResponse**
```json
{
  "access_token": "jwt", "refresh_token": "opaque", "token_type": "bearer",
  "expires_in": 900, "must_change_password": true, "person": { PersonOut }
}
```

### `POST /auth/login` (public)
Body: `{"email": "carol@example.com", "password": "...", "client": "cli"}` (`client`: `cli` | `web` | `mobile`, default `cli`)
- `200` TokenResponse
- `401 invalid_credentials`: unknown email, wrong password, no login, disabled login or offboarded person (always the same message, so emails can't be enumerated)
- `403 account_locked`: `details.locked_until`. Returned by the very attempt that triggers the lock and every attempt during it. Triggered after `login_max_failures` (5) consecutive failures, for `login_lockout_minutes` (15)
- `429 rate_limited`: more than 5 attempts per minute for the same email or the same client IP

### `POST /auth/refresh` (public)
Body: `{"refresh_token": "..."}`
- `200` TokenResponse with a **new** refresh token. The old one is revoked (rotation).
- `401 invalid_refresh_token`: unknown, expired or revoked token
- `401 refresh_token_reused`: an already-rotated token was presented again. The server revokes **every** session of that person. The CLI must clear stored tokens and ask the user to log in again.

### `POST /auth/logout`
Body: `{"refresh_token": "..."}` → `204`. Revokes that session (idempotent; an unknown token, or a token belonging to someone else, is still `204` and changes nothing).

### `POST /auth/change-password`
Body: `{"current_password": "...", "new_password": "..."}`
- `204`. Clears `must_change_password` and revokes all **other** sessions of the person.
- `401 invalid_credentials`: wrong current password
- `422 weak_password`: shorter than `min_password_length` (12), or equal to the current password

### `GET /me`
`200` → PersonOut + `"capabilities": ["people.read", ...]` (sorted list)

---

## People (rolemgr users)

### `GET /people?status=&role=&q=&limit=&cursor=` (`people.read`)
`q` matches email or display_name (case-insensitive substring). → `{"items":[PersonOut], "next_cursor"}`

### `GET /people/{id}` (`people.read`) → PersonOut | `404 person_not_found`

### `POST /people` (`app.user.manage`)
Body: `{"email": "alice@example.com", "display_name": "Alice", "role": "admin", "create_login": true}`. `email`, `display_name` and `role` are required; `create_login` defaults to true.
- `201` → `{"person": PersonOut, "temporary_password": "string-or-null"}`
  - `temporary_password` is non-null only when `create_login` is true. **Shown once, never stored in plaintext.** The login gets `must_change_password = true`.
- `409 email_taken`
- `403 role_not_assignable`: the caller may only assign roles **below** their own rank, except a super_admin, who may assign any role

### `PATCH /people/{id}` (`app.user.manage`)
Body (all optional): `{"display_name": "...", "role": "viewer|admin|super_admin", "login_status": "active|disabled"}`
- `200` → PersonOut
- `409 last_super_admin`: the change would leave zero active super_admins with an active login (demoting or disabling the last one)
- `403 role_not_assignable`: same rule as create
- `login_status: "active"` also clears a lockout (failed_attempts = 0, locked_until = null)
- `login_status: "disabled"` revokes all of that person's sessions
- `422 no_login`: `login_status` was sent for a person without a login

### `POST /people/{id}/reset-password` (`app.user.manage`)
→ `200 {"temporary_password": "..."}`. Sets `must_change_password`, clears the lockout, revokes all sessions. `422 no_login` if the person has no login.

### `POST /people/{id}/revoke-sessions` (`app.user.manage`) → `204`

---

## Connections (3P registrations, `connection.manage` unless noted)

**ConnectionOut**
```json
{
  "id": "uuid", "provider": "aws", "name": "example-org",
  "type": "aws_org", "auth_method": "access_key",
  "management_account_id": "111111111111",
  "read_role_name": "RoleManagerRead", "write_role_name": "RoleManagerWrite",
  "region": "us-east-1",
  "status": "active", "last_verified_at": "...", "last_error": null,
  "key_hint": "AKIA…7XQZ",
  "account_count": 3,
  "created_at": "...", "created_by": "uuid"
}
```
- `type`: `aws_org` | `aws_account`
- `auth_method`: `access_key` (Phase 1 only; `assume_role` and `default_chain` come later and return `422 auth_method_not_supported`)
- `status`: `pending` | `active` | `error` | `disabled`
- **The secret is never returned by any endpoint.**

### `GET /connections` (`inventory.read`) → `{"items":[ConnectionOut], "next_cursor"}`
### `GET /connections/{id}` (`inventory.read`) → ConnectionOut | `404 connection_not_found`

### `POST /connections`
Body:
```json
{
  "provider": "aws", "name": "example-org", "type": "aws_org",
  "auth_method": "access_key",
  "credentials": {"access_key_id": "AKIA...", "secret_access_key": "..."},
  "read_role_name": "RoleManagerRead", "write_role_name": "RoleManagerWrite",
  "region": "us-east-1"
}
```
`name` must match `^[a-z0-9][a-z0-9-]{1,62}$`. The role names and region are optional and default to the values shown.

Validation, done **before** saving:
1. `sts:GetCallerIdentity` with the credentials gives `management_account_id` (the caller's account).
2. AssumeRole into `arn:aws:iam::<management_account_id>:role/<read_role_name>` with `SourceIdentity = <caller email>`.
3. For `aws_org`: using the assumed role, `organizations:DescribeOrganization` must succeed.

- `201` → `{"connection": ConnectionOut, "discovery_job_id": "uuid"}` (discovery is queued automatically)
- `409 connection_name_taken`
- `422 credentials_invalid`: step 1 failed; `details.aws_error_code`
- `422 assume_role_failed`: step 2 failed; `details.role_arn`, `details.aws_error_code`
- `422 not_an_organization`: step 3 failed

### `PATCH /connections/{id}`
Body (optional fields): `{"status": "active|disabled", "read_role_name": "...", "write_role_name": "..."}` → ConnectionOut. Disabled connections are skipped by discovery and snapshots.

### `POST /connections/{id}/verify` → ConnectionOut
Runs the validation steps again. On failure, it returns `200` with `status: "error"` and `last_error` set; it doesn't return an error status.

### `POST /connections/{id}/rotate-credentials`
Body: `{"access_key_id": "...", "secret_access_key": "..."}` → ConnectionOut. The new key is validated first, and must belong to the same `management_account_id`, otherwise `422 account_mismatch`.

### `POST /connections/{id}/discover` → `202 {"job_id": "uuid"}`

---

## Environments and rules

**EnvironmentOut**: `{"id","name","risk_level","description","account_count","created_at"}`
- `risk_level`: `low` | `medium` | `high` | `critical`
- `name` matches `^[a-z0-9][a-z0-9-]{0,31}$`

- `GET /environments` (`inventory.read`) → `{"items":[EnvironmentOut], "next_cursor": null}` (all of them, ordered by name)
- `POST /environments` (`inventory.manage`) body `{"name","risk_level","description"?}` → `201` EnvironmentOut | `409 environment_name_taken`
- `PATCH /environments/{id}` (`inventory.manage`) body `{"name"?, "risk_level"?, "description"?}` → EnvironmentOut
- `DELETE /environments/{id}` (`inventory.manage`) → `204` | `409 environment_in_use` (referenced by an account or a rule)

**RuleOut**: `{"id","priority","match_type","match_key","match_value","environment_id","environment_name"}`
- `match_type`:
  - `tag`: account tag `match_key` == `match_value`
  - `ou_path`: glob match on the account's OU path, e.g. `/Workloads/Prod/*`
  - `name_regex`: Python regex `fullmatch` on the account name
  - `account_id`: exact 12-digit id
- `GET /environment-rules` (`inventory.read`) → `{"items":[RuleOut], "next_cursor": null}`, ordered by priority (0 = checked first)
- `PUT /environment-rules` (`inventory.manage`) body:
  ```json
  {"rules": [{"match_type":"name_regex","match_key":null,"match_value":".*-ops$","environment":"prod"}]}
  ```
  - Replaces the **whole** list; priority = position in the array.
  - `environment` is an environment **name**; unknown name → `422 unknown_environment`. An invalid regex → `422 invalid_rule`.
  - After saving, every account whose `environment_source` isn't `manual` is reclassified synchronously.
  - Response: `200 {"items":[RuleOut], "next_cursor": null, "reclassified": 3}`

**Classification:** the first matching rule wins → `environment_source: "rule"`. No match → `environment_id: null`, `environment_source: "unclassified"`.

---

## Accounts

**AccountOut**
```json
{
  "id": "uuid", "connection_id": "uuid", "connection_name": "example-org",
  "external_id": "222222222222", "name": "nonprod-account", "email": "aws-engg@example.com",
  "ou_path": "/Workloads/Engg", "tags": {"env": "nonprod"},
  "environment_id": "uuid-or-null", "environment_name": "nonprod", "risk_level": "medium",
  "environment_source": "rule", "is_management": false,
  "status": "active", "last_discovered_at": "...", "last_snapshot_at": "...-or-null"
}
```
- `environment_source`: `rule` | `manual` | `unclassified`
- `status`: `active` | `suspended` | `closed` | `unreachable`

### `GET /accounts?connection_id=&environment=&limit=&cursor=` (`inventory.read`)
`environment` is an environment name, or the literal `unclassified`.
### `GET /accounts/{id}` (`inventory.read`) → AccountOut | `404 account_not_found`
### `PATCH /accounts/{id}` (`inventory.manage`)
Body: `{"environment": "prod"}` sets it manually (`environment_source: "manual"`). `{"environment": null}` hands the account back to the rules (it's reclassified immediately). → AccountOut | `422 unknown_environment`
### `POST /accounts/{id}/refresh` (`inventory.refresh`) → `202 {"job_id": "uuid"}` (snapshot job)

### `GET /accounts/{id}/principals?type=&q=&limit=&cursor=` (`inventory.read`)
`type`: `user` | `role` | `group`; `q` is a substring of the name. → `{"items":[PrincipalOut], "next_cursor"}`

**PrincipalOut**
```json
{
  "id": "uuid", "arn": "arn:aws:iam::222222222222:user/bob", "name": "bob",
  "principal_type": "user", "path": "/", "tags": {"team": "data"},
  "permission_boundary_arn": null, "is_service_linked": false,
  "aws_created_at": "...", "last_used_at": "...-or-null",
  "attached_policies": ["ReadOnlyAccess"], "groups": ["analysts"],
  "access_keys": [{"access_key_id": "AKIA...12", "status": "Active", "aws_created_at": "...", "last_used_at": "..."}]
}
```
`groups` and `access_keys` are only filled for users (otherwise empty lists).

---

## Jobs
### `GET /jobs/{id}` (`jobs.read`)
```json
{"id","type","status","attempts","max_attempts","last_error","result","created_at","finished_at"}
```
- `status`: `queued` | `running` | `done` | `failed`
- Job types in Phase 1:
  - `inventory.discover`: payload `{"connection_id"}`; result `{"accounts_found","accounts_new","snapshots_queued"}`
  - `snapshot.account`: payload `{"account_id"}`; result `{"principals","policies","access_keys"}`

---

## Audit
### `GET /audit?action=&actor_id=&limit=&cursor=` (`audit.read`)
Newest first. Admins see only their own events; `audit.read_all` sees everything.
→ `{"items":[{"id": 12, "occurred_at","actor_type","actor_person_id","actor_email","action","target_type","target_id","details"}], "next_cursor"}`
### `GET /audit/verify` (`audit.read_all`) → `{"ok": true, "checked": 120, "broken_at_id": null}`

### Audit action names (Phase 1)
- `bootstrap.superadmin_created`
- `auth.login_succeeded`, `auth.login_failed`, `auth.account_locked`, `auth.logout`, `auth.password_changed`, `auth.refresh_reuse_detected`
- `person.created`, `person.updated`, `person.password_reset`, `person.sessions_revoked`
- `connection.created`, `connection.updated`, `connection.verified`, `connection.credentials_rotated`
- `environment.created`, `environment.updated`, `environment.deleted`, `environment_rules.replaced`
- `account.discovered`, `account.environment_set`, `account.refresh_requested`
- `snapshot.completed`, `snapshot.failed`


## Planned additions (next iteration)
- `GET /connections?name=`, `GET /accounts?name=`, and an exact `GET /people?email=` filter, so clients can resolve names without listing everything.
