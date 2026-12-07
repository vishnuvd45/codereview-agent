# Deployment

Three ways to run it, from lightest to heaviest. The first one is the recommended setup on the 4 GB GPU laptop.

| Setup | What runs | Memory (limits) | Command |
| --- | --- | --- | --- |
| **Native** (recommended on the laptop) | Python app in `.venv` + native Ollama on Windows (GPU) + Docker only for sandbox containers (512 MB each, one at a time) | no container for the app | `scripts\setup.ps1`, then `scripts\run.ps1` |
| **Compose, default** | `app` container (SQLite in `./data`, in-process queue, tests run inside the container) + native Ollama on the host | app ≤ 1 GB | `scripts\compose.ps1` or `docker compose up -d --build` |
| **Compose + profiles** | add any of: `full` (Postgres, Redis, worker), `monitoring` (Prometheus, Grafana), `ollama-cpu` / `ollama-gpu` | see table below | `scripts\compose.ps1 -Full -Monitoring` |

Nothing in this file is needed for local use; the cloud section at the end is optional.

## Memory budget (Compose limits)

Every service has a `mem_limit`. These are **caps**, not measurements (the containers have not been run in the build
environment: no Docker daemon there). Measure your own with `docker stats --no-stream`.

| Service | Profile | mem_limit | CPU limit | Notes |
| --- | --- | ---: | ---: | --- |
| app | default | 1 GB | 2 | API + in-process queue + local test runs; models are in Ollama |
| worker | full | 1 GB | 2 | `python -m app.worker`; metrics on :9101 |
| postgres | full | 256 MB | 1 | `postgres:16-alpine`, shared_buffers 64 MB, 30 connections |
| redis | full | 128 MB | 0.5 | `redis:7-alpine`, AOF on, maxmemory 64 MB, noeviction (jobs are never dropped) |
| prometheus | monitoring | 256 MB | 0.5 | 7 days / 512 MB retention |
| grafana | monitoring | 256 MB | 0.5 | provisioned datasource + "CodeReview Agent" dashboard |
| ollama-cpu / ollama-gpu | ollama-* | 3 GB (`OLLAMA_MEM_LIMIT`) | 4 (cpu) | one model loaded, one request at a time, q8_0 KV cache |

Totals against the 4 GB WSL2 budget (`scripts\wsl-config.ps1`): default **1 GB**; default + monitoring **1.5 GB**;
default + full **2.4 GB**; default + full + monitoring **2.9 GB**. A containerised Ollama does not fit next to the
full stack in 4 GB, and the 7B model (about 4.7 GB of weights) does not fit in 4 GB at all: on the laptop keep Ollama
native on Windows (it uses the GPU directly and lives outside the WSL2 budget).

## Compose details

```powershell
# default (app only)
powershell -ExecutionPolicy Bypass -File scripts\compose.ps1
# + Prometheus (http://127.0.0.1:9090) + Grafana (http://127.0.0.1:3000, admin / GRAFANA_ADMIN_PASSWORD)
powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 -Monitoring
# + Postgres + Redis + separate worker (creates deploy\full.env with a random password, git-ignored)
powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 -Full
# containerised Ollama instead of native (GPU needs Docker Desktop GPU support / NVIDIA container toolkit)
powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 -Ollama gpu
docker compose exec ollama-gpu ollama pull qwen2.5-coder:3b
# validate only / stop everything
powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 -Config
powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 -Down
```
Linux / macOS: `scripts/compose.sh [--full] [--monitoring] [--ollama gpu|cpu] [--down|--config]`.
Without the scripts: `docker compose --env-file deploy/full.env --profile full --profile monitoring up -d --build`.

- The `full` profile switches the app to Postgres + Redis through `deploy/full.env` (`DATABASE_URL`,
  `JOB_BACKEND=redis`, `REDIS_WORKERS_IN_API=false`); the worker runs the reviews. The app's dependency on Postgres
  and Redis is `required: false`, so the default start never waits for them.
- Health checks: app → `/readyz` (database + queue), worker → its metrics port, Postgres → `pg_isready`,
  Redis → `PING`, Prometheus → `/-/healthy`, Grafana → `/api/health`, Ollama → `ollama list`.
- All published ports are bound to `127.0.0.1`. Images are pinned (`postgres:16-alpine`, `redis:7-alpine`,
  `prom/prometheus:v2.55.1`, `grafana/grafana:11.3.0`, `ollama/ollama:0.5.7`).
- Image: `Dockerfile` (Python 3.11 slim, non-root user, `HEALTHCHECK`, dependencies from `requirements.lock`).

## Pinned dependencies

`requirements.lock` pins every package (direct and transitive) for Linux, Windows and macOS, Python 3.11+:
```bash
uv pip compile requirements.txt requirements-deploy.txt --universal --python-version 3.11 \
    --no-header --annotation-style line -o requirements.lock
```
The Docker image and `scripts\setup.ps1` / `scripts/setup.sh` install from the lock (`-Unpinned` / `--unpinned` uses
`requirements.txt` instead). The lock was checked on 2026-12-07 by installing it into a fresh Python 3.11 venv and
running the full test suite (174 passed, 3 skipped). Regenerate it after changing `requirements*.txt`. Phase 15
pinned ruff to 0.16.9 (the version CI and the benchmark use); `tests/test_standards.py` fails if a requirement is not
satisfied by the lock or CI lints with a different ruff.

## Backups

```powershell
python scripts\backup.py                  # SQLite: consistent online copy -> backups\reviews-<time>.db (integrity-checked)
python scripts\backup.py --keep 7         # and keep only the newest 7
python scripts\backup.py --postgres       # profile full: pg_dump -Fc inside the postgres container -> backups\cra-<time>.dump
```
- Restore SQLite: stop the app, copy the backup over `data\reviews.db`, start the app (migrations run on start).
- Restore Postgres: `docker compose --env-file deploy/full.env --profile full exec -T postgres pg_restore -U cra -d cra --clean < backups/cra-<time>.dump`.
- Schedule it: Windows Task Scheduler (`python scripts\backup.py --keep 14`, daily) or cron on Linux.
- What else to keep: `.env` (store it in a password manager, not in git), `deploy/full.env`. `data/cache` and the
  Ollama models can be rebuilt and need no backup. Redis holds only queued jobs and live events.

## Cloud (optional, not needed for local use)

Approach for **Azure** (an AWS mapping follows). The app is stateless apart from the database, so it maps onto managed
services directly. Code review needs a model: either a GPU node running Ollama (code stays in your tenant) or a
hosted API with `ALLOW_HOSTED_CODE=true` (code is sent to that provider; check its data terms first).

| Piece | Azure | AWS |
| --- | --- | --- |
| API container (this image) | Azure Container Apps, 1 vCPU / 2 GB, min 1 replica, ingress HTTPS, `API_KEYS` set | ECS Fargate service behind an ALB |
| Worker | Container Apps job/app with the same image, `python -m app.worker` | second ECS service |
| Database | Azure Database for PostgreSQL – Flexible Server (Burstable B1ms), `DATABASE_URL=postgresql+psycopg://...?sslmode=require` | RDS for PostgreSQL (db.t4g.micro) |
| Queue | Azure Cache for Redis (Basic C0), `JOB_BACKEND=redis`, `REDIS_URL=rediss://...` | ElastiCache for Redis |
| Model | GPU VM / AKS GPU node pool (e.g. NC4as T4 v3) running Ollama, private network only; or a hosted provider | EC2 g4dn.xlarge with Ollama; or a hosted provider |
| Secrets | Key Vault references for `API_KEYS`, DB password, `GITHUB_*` | Secrets Manager |
| Metrics / logs | Azure Monitor managed Prometheus scraping `/metrics`; Container Apps logs receive the JSON logs; OTLP to Application Insights (`OTEL_ENABLED=true`) | Amazon Managed Prometheus + CloudWatch Logs; OTLP to X-Ray/ADOT |
| Test sandbox | `SANDBOX_MODE=local` inside the container is the boundary there; for untrusted code prefer a separate job per review with no network | same (Fargate task per sandbox run) |

Checklist before exposing it: set `API_KEYS` and `AUTH_LOCALHOST_BYPASS=false`, keep rate limits on, use HTTPS only,
restrict ingress (IP allow-list or private network), set `RETENTION_DAYS`, back up the database (managed backups),
and keep the GitHub webhook secret in the secret store. None of this cloud setup has been deployed or tested by this
project; it is a documented approach only.
