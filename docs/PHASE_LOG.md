# Phase log

Each automated run appends one section: date, phases, what changed (files), tests (passed/skipped/failed),
measured results, blockers, and what the next run should start with.

## 2026-12-04 · Phase 1 (P0 reliability) · done

- Changes: see docs/IMPLEMENTATION_PLAN.md (Phase 1 delivered table).
- Tests: 64 passed, 2 skipped (planned: Phase 2 fix verification, Phase 3 repository reasoning).
- Measured: static-only eval recall 82%, precision 84%, 0 hallucinations (12 files, 33 bugs, 2 traps).
  Replay of the 132-line run: 10/10 target issues, 0 hallucinations.
- Blockers: no Docker daemon and no model in the build environment; latency/tokens need a laptop run.
- Next run starts with: Phase 2 (fix agent + regression validation), then Phases 3, 4, 5.

## 2026-12-04 — Hardware optimisation (4 GB GPU, 16 GB RAM)

Done: tiered model routing (`core/routing.py`), one-at-a-time model gate grouped by model, unload on switch,
per-tier keep-alive and context caps (start 4096), OOM and low-memory fallback, resource monitor
(`core/resources.py`, `/api/resources`), prompt compression (`core/compress.py`), LLM and review caches
(`core/cache.py`), per-model benchmark (`run_evals.py --models`), lighter sandbox and compose limits, PowerShell
scripts, `docs/HARDWARE_PROFILE.md`, `docs/VALIDATION_STATUS.md`. Tests: 76 passed, 2 skipped (mocked models).
Not yet done: any measurement on the laptop. All later phases follow `docs/HARDWARE_PROFILE.md`.

## 2026-12-05 · Day 1 · Phases 2, 3, 4, 5 · done

Starting state: 76 passed, 2 skipped (planned). Every phase was committed and pushed separately.

| Phase | Commit | Delivered |
| --- | --- | --- |
| 2 | e7a108d | Fix agent + regression validation (`core/fixes.py`): reviewer fix first (no model call), fix model (large tier) only on failure, ≤3 attempts with evidence fed back; patched copy, tests + static/quality before/after; verified / failed / unverified with evidence per attempt; regression risk. Code Quality agent (`core/quality.py`: radon cc/mi, function size, unreachable code, unused private functions). Fix API (list / approve / reject; never writes to a repo) and Fixes card in the UI. `test_16` real. |
| 3 | 677892e | mypy, eslint, tsc, go vet with explicit per-tool status (ran / unavailable / skipped / failed) in `review.tool_status`. Repository index (`core/repo_index.py`): symbols, imports, call graph, file-hash cache, secret-file deny-list, budgeted cross-file context (callees, callers, then RAG); optional tree-sitter for JS/TS/Go/Java. `test_15` real. |
| 4 | 04a8344 | Sandbox run stats (duration, written/collected/executed/passed/failed/skipped, output size/truncation, limits, local CPU/RSS), tmpfs size, `--ulimit fsize/nofile`, output cap, seccomp handling (default kept, custom allowed, unconfined refused), sandbox threat model in `docs/SECURITY.md`. Fixed a real bug: results marker lost when a test printed without a trailing newline. |
| 5 | 307f796 | Anthropic + Gemini adapters, OpenAI-compatible on a shared retry helper, provider-aware routing (one table), fallback provider, bounded retries, 429 Retry-After, timeouts, `ALLOW_HOSTED_CODE` opt-in, key redaction, health shows booleans only. |

Files added: `core/fixes.py`, `core/quality.py`, `core/repo_index.py`, `tests/test_fixes.py`, `tests/test_phase3.py`,
`tests/test_phase4.py`, `tests/test_providers.py`. Changed: `core/graph.py`, `core/models.py`, `core/static.py`,
`core/sandbox.py`, `core/llm.py`, `core/routing.py`, `core/rag.py`, `core/prompts.py`, `core/policy.py`,
`core/verify.py`, `core/supervisor.py`, `core/testcheck.py`, `sandbox/python/runner.py`, `app/config.py`,
`app/main.py`, `app/store.py`, `web/*`, `requirements.txt`, `.env.example`, docs.

- Tests: **114 passed, 0 skipped, 0 failed** (`pytest -q`, about 60 s). `test_15` and `test_16` are real tests now.
- Measured (real, cloud, no model): static-only eval unchanged after the new tools: recall 82%, precision 84%,
  F1 0.83, 0 hallucinations, 1 false alarm on clean files. Code-quality agent: 0 findings on all 12 eval files.
  UI Fixes card checked in headless Chromium with stub-model data.
- Not measured: anything with a real model (fix quality of the 7B, effect of cross-file context on accuracy),
  Docker sandbox runs, hosted provider calls (no keys; all mocked).
- Blockers: no Docker daemon (Docker path verified by command inspection only); no GPU/Ollama; no hosted API keys.
- Notes for the laptop: mypy and radon are new pip requirements. eslint/tsc/go are optional; when missing they show
  as "unavailable" in the tool status. `tree-sitter-language-pack` is optional (regex fallback). Hosted providers
  now need `ALLOW_HOSTED_CODE=true` (behaviour change for anyone using `LLM_PROVIDER=openai` with a hosted URL).
- Pre-existing lint (not touched): F401/F821 in `evals/bank_service.py`, `tests/bank_service_tests.py`
  (intentional fixture code), `tests/test_languages.py`, `tests/test_quality.py` → Phase 15 audit.

**Day 2 starts with:** Phase 6 (backend: services split, background job queue with optional Redis, SQLAlchemy with
SQLite default + optional Postgres, Alembic, API key auth + rate limiting, endpoints for findings/tests/fixes/approve/
metrics — reuse the fix approve/reject endpoints added today), then Phases 7, 8, 9. Keep `run_review` as the single
pipeline entry point; persist `review.fixes` approvals through the new database layer.

## 2026-12-06 · Day 2 · Phases 6, 7, 8, 9 · done

Starting state: 113 passed, 1 skipped (optional tree-sitter); nothing left unfinished from Day 1. Each phase was
committed and pushed separately.

| Phase | Commit | Delivered |
| --- | --- | --- |
| 6 | 37a7c63 | Routers split out of `app/main.py` (`app/api/reviews.py`, `app/api/system.py`). Bounded review queue, one review at a time by default (`REVIEW_WORKERS=1`), 503 when full, cancel while queued, queue time per review; optional Redis queue + standalone worker (`python -m app.worker`). SQLAlchemy store (SQLite default, Postgres via `DATABASE_URL`), Alembic `0001` (legacy table kept) + `0002` (findings, agent executions, test results, patches, approvals, feedback, audit log, webhook deliveries). Optional API keys (localhost exempt) + per-client rate limits. New endpoints: status, findings (filters), tests, agents, approvals, feedback, re-run, delete, metrics, queue, audit, liveness/readiness, retention purge. `Review.usage` / `tokens` / `queue_seconds`. |
| 7 | 7c955ed, 6703a4c | `core/gate.py` (blocks only on verified findings ≥ `GATE_SEVERITY`); `cli.py --static-only --fail-on`, several files, exit codes 0/1/2/3. PR bot: files go through the shared queue, changed-lines scope, fingerprinted inline comments never posted twice, one summary comment edited in place, check run → commit status fallback, COMMENT reviews only (never approve/merge). Webhook: `X-GitHub-Delivery` and same-commit dedup. CI: ruff, bandit, pip-audit, pytest with Postgres + Redis services, Docker build + probe smoke test, static benchmark thresholds, PR quality gate. `pyproject.toml` (ruff rules), `.dockerignore`. |
| 8 | c5a0803 | Dashboard tabs (plain HTML/JS kept): Overview, Code Review (+ upload, severity/confidence filters), Security Center, Test Center, Fix Center, Agent Monitoring, History (search, filters, compare, JSON/CSV export, live re-run, delete). API-key prompt. `/api/findings`. |
| 9 | aa70c0f | `core/report.py`: JSON, Markdown, HTML, SARIF 2.1.0, PDF (reportlab) from one report model with a count check before every render; API `GET /api/reviews/{id}/report?format=`, CLI `--report/--output`, dashboard export buttons. |

Files added: `app/api/{__init__,reviews,system,github}.py`, `app/auth.py`, `app/db.py`, `app/jobs.py`,
`app/worker.py`, `alembic.ini`, `migrations/` (env, template, 0001, 0002), `core/gate.py`, `core/report.py`,
`web/dashboard.js`, `pyproject.toml`, `.dockerignore`, `requirements-dev.txt`, `docs/CI_AND_GITHUB.md`,
`tests/test_backend.py`, `tests/test_github_ci.py`, `tests/test_dashboard.py`, `tests/test_reports.py`.
Changed: `app/main.py`, `app/runs.py`, `app/store.py`, `app/config.py`, `app/github_bot.py`, `cli.py`,
`core/graph.py`, `core/models.py`, `core/policy.py`, `core/static.py`, `core/diff_utils.py`, `core/sandbox.py`,
`core/rag.py`, `evals/run_evals.py`, `web/index.html`, `web/app.js`, `web/styles.css`, `.github/workflows/ci.yml`,
`Dockerfile`, `requirements.txt`, `.env.example`, `README.md`, docs.

Tests:
- Cloud, default settings: **152 passed, 3 skipped** (Redis and Postgres tests need `TEST_REDIS_URL` /
  `TEST_DATABASE_URL`; tree-sitter optional), about 75 s.
- Cloud with a real Postgres 16 and Redis 7 server and the official SARIF schema: **154 passed, 1 skipped**.
- GitHub Actions (first observed CI runs of this workflow): **152 passed, 3 skipped** on aa70c0f; the Postgres and
  Redis tests ran there; skipped: tree-sitter, tsc, eslint (not installed on the runner).

Measured (real, no model):
- Static-only benchmark: **82% recall, 84% precision, F1 0.83, 0 hallucinations, 1 false alarm on clean files**, in the
  cloud and on GitHub Actions, after the Phase 7 policy changes (unchanged from Day 1). Without semgrep installed the
  same run gives 79% recall; the CI benchmark job installs semgrep.
- API + separate worker over real Redis + Postgres: a fast-mode review (no model) went queued → done, live events
  streamed from Redis, findings stored (this run found and fixed a bug, below).
- Quality gate on this repository's own changed files: passed. pip-audit on `requirements.txt`: no known
  vulnerabilities. Docker image: built and answered `/api/healthz` + `/api/ready` on GitHub Actions.
- Dashboard: headless Chromium against the real server + pipeline with the stub model: every tab, approve with note,
  compare, CSV export, live re-run, upload, report downloads (SARIF result count = findings), keyboard tabs, no
  unlabelled controls, no horizontal scroll at 390 px. Only console error: Google Fonts blocked by the cloud network.
- SARIF output validated against the official OASIS 2.1.0 JSON schema.

Bugs found and fixed during the run:
- External worker mode: the API kept its own stale `queued` copy of the job (found by the real Redis + Postgres
  end-to-end run; regression test added).
- `verified_security` metric compared the category to `"security"`, which no finding has (always 0).
- The header resources chip was never polled (pre-existing).
- bandit B603/B606/B607 (process without a shell) were rated critical command injection; built-in shell / eval /
  weak-hash rules fired on patterns inside string literals and on `usedforsecurity=False`. Found by running the gate
  on this repository; benchmark unchanged after the fix.
- Markdown reports passed raw `<...>` from findings through; finding messages were missing from the Markdown table.
- The pushed Phase 7 commit failed CI lint (import order changed after the local lint run); fixed in 6703a4c.

Blockers and limits:
- Docker: the daemon starts in this cloud environment but the image registry is blocked, so no image could be built or
  sandbox container run here (the image was built on GitHub Actions instead).
- No GPU / Ollama: nothing about model quality, latency, VRAM or tokens with real models was measured.
- No real GitHub App installation: the PR bot is tested with fake PyGithub objects only; the PR-only quality-gate job
  has not run yet.
- Not built: Repository Intelligence tab (file tree, dependency graph), user accounts / repository management
  endpoints, pgvector, Redis-backed rate limiting (limits are per process).

Laptop notes: `sqlalchemy`, `alembic`, `reportlab` are new requirements. The existing `data/reviews.db` is upgraded on
first start (tested with a copy of the old schema; old reviews stay). No new `.env` keys are required; optional ones
are in `.env.example` (storage/jobs, API keys, rate limits, retention, quality gate, PR scope).

**Day 3 starts with:** Phase 10 (OpenTelemetry traces, Prometheus endpoint — use `/metrics`, since `/api/metrics` is the
dashboard JSON — structured JSON logs with correlation ids and redaction; readiness already exists at `/api/ready`),
then Phase 11 (≥50-case benchmark, dev/held-out split, 6 configurations, P50/P95, tokens), Phase 12 (feedback: the
table and `POST /findings/{id}/feedback` exist; add the UI and use it in evals) and Phase 13 (Compose with worker,
Postgres, Redis, Ollama, Prometheus, Grafana; CPU/GPU profiles).
