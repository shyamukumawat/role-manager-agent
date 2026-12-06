# rolemgr in Docker

A single image (`infra/docker/Dockerfile`, built from the repo root) runs every process:

| Service | Command | Notes |
|---|---|---|
| `postgres` | `postgres:16-alpine` | data in the `pgdata` volume, not published on the host |
| `migrate` | `alembic upgrade head` | one-shot; runs before `api` and `worker` start |
| `api` | `uvicorn src.main:app --host 0.0.0.0 --port 8000` (image default) | <http://localhost:8000>, `/healthz`, `/readyz`, `/docs` |
| `worker` | `rolemgr-worker` | background jobs: discovery and snapshots |

Every service reads `../../.env` (the repo-root `.env`). Compose sets `ROLEMGR_DATABASE_URL` itself,
so the containers always reach the compose Postgres.

## Run

Run all commands from the repo root.

```bash
cp .env.example .env
# Fill in ROLEMGR_JWT_SECRET (long random string) and ROLEMGR_MASTER_KEY:
python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"

docker compose -f infra/docker/docker-compose.yml up --build -d
docker compose -f infra/docker/docker-compose.yml ps
curl -s localhost:8000/healthz; curl -s localhost:8000/readyz
```

Optionally set `POSTGRES_PASSWORD` in your shell to use a non-default database password. Compose
uses it for both Postgres and the URL. The `pgdata` volume keeps the password it was first
created with.

## Bootstrap the first super admin

```bash
docker compose -f infra/docker/docker-compose.yml run --rm api \
  rolemgr-server create-superadmin --email you@example.com
```

This only works while there are no users. Then log in from your laptop with
`rolemgr login` (CLI).

## Local testing against moto (no real AWS)

The overlay adds a `moto` server on port 5000. It points the API and worker at it
(`ROLEMGR_AWS_ENDPOINT_URL=http://moto:5000`) and sets fake `AWS_*` credentials:

```bash
docker compose -f infra/docker/docker-compose.yml -f infra/docker/docker-compose.test.yml up --build -d
```

Register a connection with any fake key pair. Moto accepts it. To seed an organization or IAM
users, call moto's APIs with `--endpoint-url http://localhost:5000`.

## Operations

```bash
# Logs
docker compose -f infra/docker/docker-compose.yml logs -f api worker
# Re-run migrations after an upgrade
docker compose -f infra/docker/docker-compose.yml run --rm migrate
# Backup
docker compose -f infra/docker/docker-compose.yml exec postgres pg_dump -U rolemgr rolemgr > rolemgr.sql
# Stop (add -v to also delete the database volume)
docker compose -f infra/docker/docker-compose.yml down
```

Production notes:
- Put the API behind a TLS reverse proxy, on a private network or VPN only.
- Back up Postgres daily, and back up `ROLEMGR_MASTER_KEY` separately from the database.
- The containers run as the non-root user `rolemgr` (uid 10001), and the application code is
  read-only for that user.
- `migrate` needs Alembic revisions in `backend/alembic/versions/`. Until they exist,
  `alembic upgrade head` is a no-op and the tables won't be created.

AWS setup (broker user and roles): see `docs/setup-aws.md`.

## Host port
The API is published on host port `${ROLEMGR_API_PORT:-8000}`. If 8000 is taken:
`ROLEMGR_API_PORT=8080 docker compose -f infra/docker/docker-compose.yml up -d`
