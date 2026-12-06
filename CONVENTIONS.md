# Conventions (read before writing code)

## Team and ownership (Phase 1)
Each agent edits **only** the paths it owns. Need a change elsewhere (shared code, the contract, a new
dependency)? **Don't make it.** List it as a *change request* in your final report.

| Owner | Paths |
|---|---|
| lead | root files, `*/pyproject.toml`, `uv.lock`, `backend/src/{__init__,config,main}.py`, `backend/src/{db,common,audit,jobs}/`, `backend/src/auth/deps.py` (interface; backend-core may implement `current_user` inside it, see below), `backend/alembic/`, `backend/tests/conftest.py`, `backend/tests/test_foundation.py`, `docs/api/`, this file |
| backend-core | `backend/src/auth/` (except the `CurrentUser`/`require` interface), `backend/src/people/`, `backend/src/admin_cli.py`, `backend/tests/test_auth_*.py`, `backend/tests/test_people_*.py`, `backend/tests/test_admin_cli*.py` |
| backend-aws | `backend/src/connections/`, `backend/src/connectors/`, `backend/src/inventory/`, `backend/src/snapshot/`, `backend/src/worker.py`, `backend/tests/test_connections*.py`, `test_inventory*.py`, `test_snapshot*.py`, `test_worker*.py`, `backend/tests/aws_fixtures.py` |
| cli | `cli/rolemgr_cli/`, `cli/tests/` |
| infra | `infra/`, `docs/setup-aws.md` |

Special rule for `backend/src/auth/deps.py`: backend-core replaces the **body** of `current_user`
(it may add parameters like `request: Request, db: Session = Depends(get_db)`). It must keep the
names and signatures of `CurrentUser`, `current_user` and `require` unchanged.

## Team and ownership (Phase 2: chat)
Phase 1 folders are **frozen** for Phase 2 agents: read them, call their services, but don't edit them (change request instead).

| Owner | Paths |
|---|---|
| lead | everything above that the lead owned, plus `backend/src/agent/interface.py`, `docs/api/phase2.md`, `infra/` |
| agent-core | `backend/src/agent/` (except `interface.py`), `backend/tests/test_agent*.py`, `backend/tests/agent_fixtures.py` |
| chat-api | `backend/src/chat/`, `backend/src/setup/`, `backend/tests/test_chat*.py`, `backend/tests/test_setup*.py`, `backend/tests/test_usage*.py` |
| cli | `cli/rolemgr_cli/`, `cli/tests/` |

Phase 2 rules:
- chat-api imports the agent only through `src.agent` / `src.agent.interface` (see the interface docstring).
- An `api.py` may define `on_startup()` / `on_shutdown()`; `main.py` runs them in the lifespan.
- **Tests never call a real LLM.** conftest forces `ROLEMGR_LLM_PROVIDER=fake`. A live test must skip unless `RUN_LIVE=1`.
- Never put AWS secrets, passwords or tokens into anything the LLM can see (messages, tool results, events).

## Backend module layout
Every feature module (`src/<module>/`) has:
- `models.py`: SQLAlchemy tables (auto-discovered via `src/db/registry.py`, already listed there)
- `schemas.py`: pydantic request/response models (`ConfigDict(from_attributes=True)` for ORM output)
- `service.py`: **all** business logic, rules, guards and audit writes. Plain functions that take `db: Session` first
- `api.py`: `router = APIRouter(prefix="/<resource>", tags=[...])`; thin routes that call `service.py`. Routers are auto-mounted under `/api/v1`. Don't edit `main.py`.

Rules:
- Imports are absolute from `src`: `from src.people.service import create_person`.
- **Services raise `src.common.errors.*`** (`NotFound`, `Conflict`, `Forbidden`, `ValidationFailed`, `Unauthorized`, `RateLimited`), always with a specific `code=` from the contract. Never raise `HTTPException`.
- Services call `db.commit()` at the end of a successful mutating operation. Audit goes in the **same transaction**: `src.audit.service.record(db, actor=user, action=..., target_type=..., target_id=..., details=...)`, then commit.
- Authorization: `Depends(require(caps.X))` from `src.auth.deps`, with capability constants from `src.common.capabilities`. Business rules (last super admin, rank) live in services.
- Pagination: `src.common.pagination.paginate(db, stmt, Model.id, limit, cursor)`.
- Time: `src.common.time.utcnow()`. Compare datetimes from the DB with `as_utc()` (SQLite returns naive ones).
- IDs: models use `UUIDPkMixin` (UUIDv7) + `TimestampMixin`.
- **Portability:** models must work on SQLite (tests) **and** Postgres. Use `sqlalchemy.Uuid`, `src.db.types.JSONType`, `DateTime(timezone=True)`, `String` + `CheckConstraint` instead of enums, and lower-case emails in code (no citext).
- Background work: register handlers with `@src.jobs.service.handler("type")`; enqueue with `src.jobs.service.enqueue(db, type, payload)`. **The module that defines handlers must be imported by `src/worker.py`** (backend-aws owns it), and by tests that run jobs.
- **Never** log, return or audit secrets (passwords, tokens, AWS secret keys). `audit.record` scrubs common key names as a safety net only.
- Migrations: **don't write Alembic migrations in Phase 1.** Tests use `Base.metadata.create_all`. The lead generates the initial migration at integration.

## Tests
- `uv run pytest backend/tests/<your files>` from the repo root. The shared fixtures in `backend/tests/conftest.py` give you `client`, `db`, `app` and `login_as(role, email=...)`, plus a fresh in-memory SQLite database per test.
- AWS: use `moto` (`from moto import mock_aws`). Never call real AWS. Fake credentials are set in conftest.
- CLI: mock HTTP with `respx`; never start a real server.
- Done means: your tests pass, `uv run ruff check <your paths>` is clean, and the full suite (`uv run pytest`) still passes.

## Contract
`docs/api/phase1.md` is the API source of truth. Implement it exactly: paths, field names, status codes and error codes.
If you believe it's wrong or incomplete, implement the closest sensible behavior **and** report it as a change request.
