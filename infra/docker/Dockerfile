# syntax=docker/dockerfile:1.7
#
# rolemgr server image (API + worker + admin CLI + alembic).
# Build context = repository root:
#   docker build -f infra/docker/Dockerfile -t rolemgr:dev .
#
# One image, several processes:
#   api     (default CMD)  uvicorn src.main:app
#   worker                 rolemgr-worker
#   migrate                alembic upgrade head
#   admin                  rolemgr-server create-superadmin --email ...

ARG PYTHON_VERSION=3.12
ARG UV_VERSION=0.13

# --- uv binary ------------------------------------------------------------------
FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

# --- builder: resolve and install dependencies into /app/.venv -----------------
FROM python:${PYTHON_VERSION}-slim AS builder

COPY --from=uv /uv /uvx /usr/local/bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# 1) Dependencies only (cached layer). The workspace root needs every member's
#    pyproject.toml to read the lock, even though only the backend is installed.
COPY pyproject.toml uv.lock ./
COPY backend/pyproject.toml backend/pyproject.toml
COPY cli/pyproject.toml cli/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package rolemgr-backend --no-install-workspace

# 2) The backend itself (installed editable: the .pth points at /app/backend,
#    which is the same path in the runtime stage).
COPY backend/ backend/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package rolemgr-backend

# --- runtime ----------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS runtime

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd --system --gid 10001 rolemgr \
 && useradd --system --uid 10001 --gid rolemgr --home-dir /app --shell /usr/sbin/nologin rolemgr

COPY --from=builder --chown=root:root /app/.venv /app/.venv
COPY --from=builder --chown=root:root /app/backend /app/backend
# CloudFormation templates, served by GET /api/v1/setup/templates/{name}
COPY --chown=root:root infra/aws/*.yaml /app/infra/aws/

# Code is root-owned and read-only for the service user.
USER rolemgr
WORKDIR /app/backend

EXPOSE 8000

# slim has no curl; use the interpreter. Only meaningful for the api process
# (compose disables it for worker/migrate).
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"]

CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
