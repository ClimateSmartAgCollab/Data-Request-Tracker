# Infrastructure

Compose files, Dockerfiles, host cron, and the systemd unit for DRT. Local development still runs Django and Next.js **on the host**; Docker runs Postgres, Redis, and Mailpit. How the pieces fit together: [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md). Full remote checklist: [Implementation Guide](../docs/IMPLEMENTATION_GUIDE.md) Step 9.

## Compose files

| File | Where | What runs |
| --- | --- | --- |
| `docker-compose.yml` | Laptop | Postgres 17 (host **5433**), Redis 7 (host **6380**), Mailpit (localhost **1025** / **8025**) |
| `docker-compose.prod.yml` | `drt-test` and a future prod host | gunicorn backend, Next.js, nginx, Postgres, Redis. Mailpit only with `--profile testing`. |

Ports 5433 / 6380 avoid colliding with ContextHub (5432 / 6379) on the same machine.

```bash
# Local datastores + Mailpit
docker compose -f infra/docker-compose.yml up -d

# Remote app stack (from repo root; requires .env.production)
docker compose -f infra/docker-compose.prod.yml up -d --build
# drt-test sandbox inbox:
docker compose -f infra/docker-compose.prod.yml --profile testing up -d --build
```

Remote Compose always injects `../.env.production`. Staging vs production is values inside that file (`TESTING_MODE`, `ENVIRONMENT`, real vs sandbox SMTP) — not a different Compose file.

### Upgrading from Postgres 13

Django 5.2 needs PostgreSQL 14 or later, so both compose files run `postgres:17`. A data volume created by Postgres 13 does not start under 17 (major versions do not share a data format): dump it with the old image, then restore into a fresh volume.

The site is down from `down` to the last `up`. On the remote host, from the repo root:

```bash
C="docker compose -f infra/docker-compose.prod.yml"
# 1. Before pulling this change (still postgres:13): dump. POSTGRES_* come from
#    .env.production inside the container, hence sh -c with single quotes.
$C exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > drt.dump
$C down
docker volume rm drt-prod_prod_db_data      # the old Postgres 13 data; keep drt.dump until step 3 works
# 2. Pull this change; postgres:17 initialises an empty volume from .env.production.
$C up -d postgres
# 3. Restore, then start everything.
$C exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner' < drt.dump
$C up -d --build
```

A laptop database with nothing to keep can simply be recreated: `docker compose -f infra/docker-compose.yml down -v`.

## Images

- Backend: `infra/docker/backend.Dockerfile` (context `backend/`, `python:3.12-slim` plus Debian `ca-certificates`). Pins `certifi==2026.10.19` via `backend/requirements.txt` for outbound TLS (`requests` to ContextHub, Mailgun, GitHub). Entrypoint waits for Postgres, then optionally `collectstatic` / `migrate` / `createcachetable` when `DJANGO_MANAGE_MIGRATE=on`, waits for Redis, and runs `refresh_datastore_cache` before gunicorn.
- Frontend: `frontend/frontend.Dockerfile` (`node:22.23.4-alpine`, `npm run build`, then `npm start` on port 3000). Node compiles Mozilla’s CA list into the binary; 22.23.4+ rejects the Oct 2026 eMudhra intermediates. Rebuild after CA incidents — an OS `ca-certificates` update on the VM does not patch these images.

## Cron (remote only)

`cron/run-job.sh` runs a Django management command **inside** the backend container:

| Job | Schedule (host crontab) | Command |
| --- | --- | --- |
| `abandonment` | `0 2 * * *` | `process_abandonment_policy` |
| `cache` | `0 */12 * * *` | `refresh_datastore_cache` |

Optional Healthchecks.io URLs: `CRON_HEALTHCHECK_ABANDONMENT_URL` and `CRON_HEALTHCHECK_CACHE_URL` in `.env.production` (pings `/fail` on non-zero exit). Local has no cron; email and cache refresh run in-request.

## Nginx and systemd

- `nginx/snippets/ssl-params.conf` — TLS settings used by the nginx service in `docker-compose.prod.yml`.
- `nginx/snippets/mailpit.conf` — `/mailpit` reverse proxy + HTTP basic auth. Include it on `drt-test` only. Share the UI password out of band.
- `systemd/drt-docker-compose.service` — oneshot unit that `up -d` / `stop` the prod stack. Edit `User=` and `WorkingDirectory=` for the deploy host. Use `up -d` on boot; run `--build` yourself when deploying code. On `drt-test` add `--profile testing` to `ExecStart`; omit it on a real production host.

Global install, contributing, and license: [root README](../README.md).
