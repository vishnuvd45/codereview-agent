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

## 2026-12-07 · Day 3 · Phases 10, 11, 12, 13 · done

Starting state: 152 passed, 3 skipped (Redis/Postgres servers not set, tree-sitter optional); nothing left unfinished
from Day 2 (the lint fix from PR #1 was already merged). Each phase was committed and pushed separately; CI was green
on all four phase commits and on the log commit (GitHub Actions run 47776648840 for Phase 13: Docker image built from
requirements.lock, metrics smoke check and `docker compose config` for every profile passed).

| Phase | Commit | Delivered |
| --- | --- | --- |
| 10 | 5cd0d67 | `core/observability.py`: Prometheus `/metrics` (review requests, end-to-end and per-agent latency, tokens, model per agent, model failures, retries, fallbacks, model switches, LLM/review cache hits, queue length, tool and sandbox failures, tests, fix status, feedback, peak RAM/VRAM from `core/resources.py`); optional OpenTelemetry (`OTEL_ENABLED`, no-op by default) with `review` → `agent.<node>` → `llm.generate` spans; JSON logs with correlation ids (`X-Request-ID`, review id in jobs) and redaction of credentials and code fields; `/healthz`, `/readyz` aliases. |
| 11 | b451130 | 52 new hand-labelled cases (`evals/cases_v2.py`) → 64 cases in Python, JavaScript, TypeScript, Java, Go; 44 dev / 20 held-out; SQL injection + parameterized-SQL traps, auth, financial, performance, concurrency, leaks, wrong generated tests, multi-file, prompt injection. `run_evals.py --configs` (six configurations), `--split`, `--suite`, `--tags`, `--no-model`; FP/FN rate, severity and line accuracy, injection followed, test validity/execution, patch success, regression rate, P50/P95, tokens, cost, tool versions + hardware. Ablation flags `Options.use_static` / `use_verifier`. |
| 12 | 669f4db | Feedback: correct / false positive / not useful / severity change on each finding and "report missed problem" (API + UI card), stored with a finding snapshot (Alembic 0003), counted in metrics, audited; `GET /api/feedback/export` and `python -m evals.feedback_export` build candidate eval cases (git-ignored `evals/candidates/`) that `run_evals.py --dataset` can score. No code path uses feedback during a review (tested). |
| 13 | 2ecccff | Compose: default = app only (1 GB limit); profiles `full` (Postgres, Redis, worker), `monitoring` (Prometheus, Grafana + provisioned dashboard), `ollama-cpu`, `ollama-gpu`; mem_limit + health check on every service; `requirements.lock` (uv, universal, Python 3.11+); Dockerfile from the lock; `scripts/compose.ps1`, `compose.sh`, `setup.sh`, `run.sh`, `backup.py`; `docs/DEPLOYMENT.md` (memory budget, backups, Azure/AWS approach). |

Files added: `core/observability.py`, `evals/cases_v2.py`, `evals/feedback_export.py`, 52 `evals/dataset/*.json`,
`migrations/versions/0003_feedback_detail.py`, `web/feedback.js`, `deploy/` (full.env.example, Prometheus config,
Grafana provisioning + dashboard), `requirements-deploy.txt`, `requirements.lock`, `scripts/compose.ps1`,
`scripts/compose.sh`, `scripts/setup.sh`, `scripts/run.sh`, `scripts/backup.py`, `docs/OBSERVABILITY.md`,
`docs/FEEDBACK.md`, `docs/DEPLOYMENT.md`, `tests/test_observability.py`, `tests/test_feedback.py`,
`tests/test_deployment.py`. Changed: `app/main.py`, `app/runs.py`, `app/worker.py`, `app/api/system.py`,
`app/api/reviews.py`, `app/db.py`, `app/store.py`, `core/graph.py`, `core/llm.py`, `evals/make_dataset.py`,
`evals/run_evals.py`, `web/app.js`, `web/index.html`, `web/styles.css`, `docker-compose.yml`, `Dockerfile`,
`scripts/setup.ps1`, `scripts/benchmark.ps1`, `.github/workflows/ci.yml`, `requirements*.txt`, `.env.example`,
`.gitignore`, docs.

Tests: **183 passed, 3 skipped** (`pytest -q`, about 95 s). Skips: Redis server (`TEST_REDIS_URL`), Postgres server
(`TEST_DATABASE_URL`), optional `tree_sitter_language_pack` not installed. The lockfile was also checked by installing
it into a fresh Python 3.11 venv and running the suite there (174 passed, 3 skipped, before the Phase 13 tests).

Measured (real, cloud, no model; Linux x86_64, 2 CPUs, 7.8 GB RAM, Python 3.13.18, ruff 0.16.9, bandit 1.9.4,
semgrep 1.188.0, mypy 2.3.1, radon 6.0.1, eslint 10.1.0, tsc 7.0.2, go 1.24.7):
- Static-only, all 64 cases: **45% recall, 79% precision, F1 0.57**, 1 hallucination (bandit B608 on an allow-listed
  `ORDER BY`), 4 comments on clean files, severity accuracy 25%, line accuracy 88%, 0/5 prompt injections repeated,
  1.29 s/file average (P50 1.84 s, P95 2.25 s), 0 tokens, cost 0.
- Dev (44): 51% recall, 81% precision. Held-out (20): 25% recall, 62% precision.
- Original 12 files (`--suite v1`): **82% recall, 84% precision, 0 hallucinations** — unchanged; still the CI gate.
- By language (static-only recall): Python v2 33%, JavaScript 50%, Go 20%, Java 11%, TypeScript 9%. The deterministic
  layer misses nearly all concurrency, auth-logic, financial and wrong-test problems; those are what the model
  configurations have to add.
- Feedback UI checked in headless Chromium against the real server with stub models: buttons, severity menu, missed
  problem form, export download; no horizontal scroll at 390 px; every control labelled. Only console error: Google
  Fonts blocked by the cloud network.
- `docker compose config` passes for the default file and every profile (Compose v5.7.1).

Not measured / blockers:
- No GPU / Ollama: none of the model configurations (single, multi-agent-noverify, hybrid, hybrid+rag,
  hybrid+verify+remediation) or per-model runs (1.5B/3B/7B/routed) have numbers. The exact commands are in
  `docs/BENCHMARK_BASELINE.md` section C.
- No Docker daemon in this run (and the image registry is blocked here): no container of the new compose file was
  started, so container memory use, health checks, the Grafana dashboard and the GPU profile are unverified. CI builds
  the image from the lockfile and runs the compose config checks.
- No OTLP collector: tracing verified with the SDK's in-memory exporter only.
- PowerShell scripts (`compose.ps1`, changed `setup.ps1`, `benchmark.ps1`) were written but not executed (no Windows).

Laptop notes: new pip requirement `prometheus-client` (`scripts\setup.ps1` now installs `requirements.lock`, which
includes it). The database is upgraded to Alembic 0003 on first start (adds nullable columns to `feedback`; old rows
stay). Logs are JSON by default; set `LOG_FORMAT=text` in `.env` for the old one-line format. `scripts\benchmark.ps1`
now defaults to the `hybrid` pipeline and takes `-Configs`, `-Split`, `-NoModel`.

**Day 4 starts with:** Phase 14 (README rewrite with the real numbers above and any laptop numbers the user has
added, Mermaid diagrams, screenshot list, 3-5 minute demo script, resume description, interview preparation), then
Phases 15/16 (standards audit: type hints, ruff, dependency pinning — regenerate `requirements.lock` if requirements
change —, bounded retries, unsafe defaults; final full regression; update every doc with measured results and the
remaining limitations).

## 2026-12-07 · Day 4 (final) · Phases 14, 15, 16 + final verification · done

Starting state: 183 passed, 3 skipped; nothing left unfinished from Day 3. Each phase was committed and pushed
separately; CI was green on Phase 14 (run 47859896103), Phase 15 (run 47861333170) and on the final code (run
47864267782, commit 865f89a: lint, security, dependencies, test, docker, benchmark; quality-gate is PR-only).

| Phase | Commit | Delivered |
| --- | --- | --- |
| 14 | d985f89 | README rewritten (problem, hybrid solution and why, Mermaid system / workflow / routing-tier diagrams, hardware-aware design table, features, Windows-first install, API table, screenshots, example review, benchmark methodology, measured results only with model rows marked pending, security, limitations, roadmap, contributing, license). `scripts/demo_stub.py` (real server + pipeline, scripted `stub-*` model, 0 tokens) and `scripts/ui_smoke.py` (Playwright: every tab, 5 report downloads, console errors, 390 px). 10 real screenshots in `docs/screenshots/`. `docs/DEMO_SCRIPT.md` (15 steps of section 28, `ollama ps` + resources chip), `docs/RESUME.md` (placeholders for laptop numbers), `docs/INTERVIEW_PREP.md`. |
| 15 | 1a35561 | Audit in `docs/ENGINEERING_STANDARDS.md`: 64 public functions annotated (AST-enforced); `_bounded()` clamps for 13 loop/budget settings that accepted any value; input validation (id pattern on every path id, filter length limits, `/api/estimate` size limit + mode `Literal`, `repo_path` length, rerun mode); ruff pinned to 0.16.9 across requirements, lock and CI (they disagreed); worker log redacts `REDIS_URL`; `tests/test_standards.py`. |
| 16 | 28e13ef | `docs/DELIVERABLES.md`: section 31 deliverables (18 delivered, 6 delivered with an environment gap, 0 missing) and the 24 hardware requirements (24 implemented, 0 laptop-validated yet), each mapped to files. |
| final | 07893c6 (tag v2.0.0 created locally; push refused, see blockers) | Version 2.0.0. Found by the CLI smoke test: an unreachable Ollama printed a full stack trace per agent; now one warning line (`LLMError`), review still finishes with static findings (test added). Docs updated with final results. |

Files added: `scripts/demo_stub.py`, `scripts/ui_smoke.py`, `docs/screenshots/*.png` (10), `docs/DEMO_SCRIPT.md`,
`docs/RESUME.md`, `docs/INTERVIEW_PREP.md`, `docs/ENGINEERING_STANDARDS.md`, `docs/DELIVERABLES.md`,
`tests/test_standards.py`. Changed: `README.md`, `app/api/{reviews,system,github}.py`, `app/main.py`, `app/auth.py`,
`app/config.py`, `app/github_bot.py`, `app/runs.py`, `app/worker.py`, `core/graph.py`, `core/prompts.py`,
`core/report.py`, `core/observability.py`, `core/repo_index.py`, `requirements.txt`, `requirements.lock`, docs.

Final verification (cloud, no model, 2026-12-07):
- `pytest -q`: **202 passed, 3 skipped** (Redis server, Postgres server, optional tree-sitter). `ruff check .` clean;
  `bandit -ll -ii` on app/core/cli: no issues.
- Static-only benchmark (semgrep 1.188.0): all 64 **45% recall / 79% precision / F1 0.57**, 1 hallucination, 0/5
  injections followed; dev 51% / 81%; held-out 25% / 62%; original 12 **82% / 84%, 0 hallucinations** — identical to
  Day 3. Without semgrep: 43% / 78% (first run of the day, before semgrep was installed in this fresh environment).
- Headless Chromium against the real server + pipeline with the stub model: 7 tabs rendered, 5 report formats
  downloaded, **0 console errors** (2 blocked Google Fonts requests, network policy), no horizontal scroll at 390 px.
- CLI: `--static-only --fail-on high` on the Python sample → exit 1 (2 verified high+ findings: bandit B608 SQL
  injection, hard-coded secret); `--fail-on none` → 0; missing file → 2; SARIF 2.1.0 written (6 results);
  `--mode fast` with no Ollama → static findings reported, agent error listed, exit 1 from the gate, no traceback.
- mypy (informational, not a gate): 45 type-narrowing errors, none a runtime bug; documented as an accepted gap.

Not measured / blockers (unchanged root causes): no GPU / Ollama (no model numbers of any kind), no usable Docker
registry (no sandbox container or compose service started here), no Windows (PowerShell never executed), no real
GitHub App installation. Remaining limitations are listed in README "Known limitations" and `docs/DELIVERABLES.md`.
- **Tag not pushed:** `git push origin v2.0.0` was refused with HTTP 403 by this session's network policy (branch pushes
  work; tag refs do not). Not worked around. Create it from the laptop:
  `git tag -a v2.0.0 07893c6 -m "CodeReview Agent v2.0.0" ; git push origin v2.0.0`.

Laptop notes: no new requirements; `requirements.lock` now pins ruff 0.16.9 (was 0.17.6). Settings outside the new
bounds are clamped silently (e.g. `FIX_MAX_FINDINGS` ≤ 10, `SANDBOX_TIMEOUT` 5–600 s). API ids must match
`^[A-Za-z0-9_.-]{1,64}$` (all ids the app generates do).

**Next (on the laptop):** `scripts\benchmark.ps1` → fill the pending rows in `docs/BENCHMARK_BASELINE.md`, README and
`docs/RESUME.md`; mark rows in `docs/VALIDATION_STATUS.md`; record the demo video with `docs/DEMO_SCRIPT.md`.

## 2026-12-07 · First run on the laptop (Windows, user-reported) · fixes

`scripts\setup.ps1` on the target laptop (Windows, Python 3.12, Docker Desktop not started): **178 passed, 8 failed,
19 skipped**. This is the first time the suite ran on Windows. Causes and fixes:

| Failure | Cause | Fix |
| --- | --- | --- |
| setup.ps1 stopped at the Docker check | PowerShell 5.1 + `$ErrorActionPreference="Stop"` turns `docker info 2>$null` stderr into a terminating error | check runs with `Continue`; clear message in setup.ps1 and check.ps1 |
| 5 tests (bandit missing from `used` tools, B603 hint, CLI gate status, hard-coded password regression, unreachable-model test) | **real bug:** tools were looked up on PATH only; the scripts call `.venv\Scripts\python.exe` without activating the venv, so bandit was never found and reviews ran without it | `core.code_utils.tool_path()` checks the running Python's scripts folder first; used for every Python tool (static analysis, test checks, eval tool versions); test added |
| `test_backup_sqlite_and_prune` (WinError 32) | **real bug:** `with sqlite3.connect()` does not close the connection; Windows keeps the backup file locked, so pruning failed | `contextlib.closing` in `scripts/backup.py` |
| `test_report_...` (`vram_peak_mb` 15.0, expected n/a) | the laptop has a GPU; the test assumed none | test simulates "no GPU" explicitly. (First real VRAM reading from the laptop resource monitor: confirmed working.) |
| `test_shell_scripts_parse` | `bash` on Windows is the WSL launcher with no distribution | skipped on Windows |

Cloud suite after the fixes: 203 passed, 3 skipped. Waiting for the laptop re-run.

Laptop re-run after those fixes: **183 passed, 3 failed, 20 skipped**. All three were test problems on Windows, not app
bugs: a 10 s wait for a cold first review (mypy/bandit start-up is slower on Windows; waits raised to 60 s), the backup
test itself leaving a SQLite connection open (now closed), and `shutil.which` returning `.EXE` in capitals (compared
case-insensitively). Cloud: 203 passed, 3 skipped.

Laptop re-run (`.venv\Scripts\python.exe -m pytest -q`, Windows, Python 3.12): **186 passed, 0 failed, 20 skipped**
in 148 s. First locally validated result. Skips: language runtimes not installed (Ruby, PHP, Go, C/C++ and similar),
Docker Desktop not started, Redis/Postgres servers, optional tree-sitter.

## 2026-12-07 · First real-model reviews on the laptop · findings and fixes

Two standard-mode dashboard reviews on the laptop (Ollama, Docker sandbox): `orders.py` (28 lines) **157.6 s, 11,855
tokens, peak VRAM 2,438 MB, 2 model switches**; `user_service.py` (52 lines) **152.4 s, 17,256 tokens, peak VRAM
2,438 MB, 4 model switches**. Peak RAM 15.1–15.2 of 15.7 GB: **every 7B call fell back to 3B** (pre-check: 0.7–1.1 GB
available, 4 GB required), logged as fallbacks. These are 3B-only results, not routed-model results.

What worked: all 6 tool-detectable problems in `user_service.py` found, the parameterized-query trap not flagged;
Docker sandbox ran 16 generated tests; `source_bug` tests proved the division by zero and the `page()` off-by-one;
the regression check rejected a patch that deleted `AVATAR_DIR` (new F821) and empty/repeated patches; one fix verified.

Problems seen and fixed (tests in `tests/test_laptop_regressions.py`):
- The critic restated tool facts with a stretched span (+1 line) and relabelled ruff F401 as "Performance ·
  unverified · low"; fixes then replaced the wrong lines. `verify.protect` now gives tool facts priority (lines, rule,
  status, confidence, CWE); a wider span is kept only when the critic's fix replaces exactly those lines; the AI agent
  keeps credit when it found the issue independently (different title).
- Proven failing tests were dropped: two `source_bug` tests proved the `page()` off-by-one but no finding was
  reported. `verify.unreported_test_failures` turns them into a "Test runner" finding on the function the test calls.
- Missing files / tables / network in the sandbox were classified `source_bug` (`/srv/app/avatars/...`) or left to the
  judge. `testcheck.ENV_ERROR` classifies them as `environment` (never used as proof).

Open (needs a measurement, not fixed blind): the 3B bug / security / performance agents returned 0 findings in about
1 s of generation on both files, so path traversal and the negative `withdraw` amount were not reported. To be
compared with 7B once enough RAM is free, and quantified by the benchmark's `single` vs `hybrid` configurations.
Static benchmark unchanged after the fixes (v1: 82% / 84%). Suite: 210 passed, 3 skipped.

Laptop CLI run (standard mode, 98 s, peak VRAM 3,527 MB, peak RAM 13.45 GB): the 7B test writer was skipped with
"only 2.4 GB RAM free" while the 3B model was still loaded. **Bug:** the pre-check ignored that the loaded model is
unloaded before the large model loads (`UNLOAD_ON_SWITCH`, one loaded model). `resources.too_tight_for` now counts the
RAM/VRAM held by other loaded models as coming back (from Ollama `/api/ps`); test added. (That run reviewed a different,
smaller file than the sample, so its findings are not comparable; `samples/user_service.py` was added to the repo.)

Laptop CLI run on `samples/user_service.py` (standard): **the 7B security agent ran for the first time and returned
5 findings** (3B returned 0 on the same file earlier); static 8 findings. Two more bugs found and fixed:
- The 7B test writer failed twice with "Unterminated string ... line 2 column 12": its JSON answer was cut off at
  `num_predict` = 1500 and the retry repeated the identical request. Test-writer limit raised to 2500; when Ollama
  reports `done_reason: length` the retry doubles the limit (cap 4096) and grows the context to fit.
- The next call then skipped 7B "(only 2.5 GB RAM free)" although 7B was already loaded and holding that memory, and
  swapped to 3B (19 tests written by 3B). `too_tight_for` now returns OK for a model that is already loaded.

## 2026-12-09 · Second laptop, deep mode on `orders.py` · quality fixes

Report from a second laptop (deep mode, 173.7 s, 6,046 tokens, peak VRAM 2,289 MB, peak RAM 14.34 of 15.46 GB):
bug / security / performance / test writer all "0.0 s, 0 s generating"; only tool facts reported; the wrong sort
order in `top_customers` was caught by two failing tests but the judge called them invalid; the SQL injection fix
failed three times. Causes and fixes (tests in `tests/test_laptop_regressions.py`):

| Problem | Cause | Fix |
| --- | --- | --- |
| Agents answered in 0 s with nothing | **LLM cache poisoning:** an answer was stored under the *requested* model's key even when a fallback model (3B, low RAM) produced it, so 3B "no findings" answers were replayed as 7B answers forever | only the intended model's answers are cached; cache keys versioned (`CACHE_VERSION = v2`) so old entries are ignored; the agent graph labels cached answers |
| Specialists return `{"findings": []}` | JSON mode gives a small model no room to reason; the prompt ended on "return an empty list" | `SpecialistResult` now requires a per-function checklist (`checks`, minItems 1) *before* `findings` (Ollama writes fields in schema order); prompt rewritten around it; output budgets raised |
| Judge discarded tests that proved a real bug | it never saw what the code returned, and ran on 1.5B in standard mode | the Python runner adds `[check: expr == expected -> left X, right Y]` to failed asserts; judge prompt compares those values with the docstring; standard-mode judge on 3B (the critic's model: no extra switch) |
| SQL fix could never pass | the patch could only replace the flagged query line, not the `execute` line | injection fixes span the line (≤ 3 below, same block) that uses the query variable |
| "Removed" list repeated findings still in the review | tool facts the critic removed are restored, but stayed in the list | removed list excludes restored tool facts |

Not measured yet: the effect of the checklist and judge changes on real models. Measure with
`scripts\benchmark.ps1 -Configs hybrid -Split heldout` (before/after comparison against the static baseline).
Suite: 218 passed, 3 skipped. Static benchmark unchanged (deterministic layer untouched).

Second laptop, standard mode on `orders.py` after the quality fixes: **all specialists generated real answers**
(bug 4, security 2, performance 3 findings; 17.7 s / 9.2 s / 12.2 s generating); the wrong sort order in
`top_customers` was reported ("Sorting Order", unverified: no test proof because the sandbox failed); **3/3 fixes
verified, including the SQL injection fix over lines 12-13**. 297 s, 10,158 tokens, peak VRAM 2,279 MB.

The sandbox failed: Docker Desktop on that laptop turned every bind mount of a new temp folder (`-v %TEMP%\cra-*:/work`)
into a "shared folder" (prompt, later "Shared folder invalid: missing shared directory") and the container waited until
the run was reported as "tests timed out after 30s (possible infinite loop)". **Fix:** no host folder is mounted any
more; the test files (and optional repository sources, secrets and dependency folders excluded) are streamed in as a tar
archive on stdin and unpacked into the tmpfs. The sandbox image is pulled once before the run, so a first download no
longer counts against the test timeout. Pipeline checked by running the container's script locally on the streamed
archive; not yet run in a real container (no Docker daemon in the cloud environment).


## 2026-12-09 · Three more laptop reviews and the orders.py fixes (v2.1.0)

Real reviews reported from the laptops (all `orders.py`, Ollama routed 1.5B/3B/7B, Docker sandbox):
standard 337.1 s / 14,348 tokens / VRAM 2,361 MB / RAM 14.98 GB; standard 114.9 s / 9,873 tokens / 2,161 MB / 14.69 GB;
deep 380.5 s / 6,817 tokens / 2,279 MB / 13.75 GB (full table: README and BENCHMARK_BASELINE A2). Every 7B call fell back
to 3B (0.8–2.7 GB RAM free). No model found the `top_customers` sort-order bug in any run.

| Problem | Fix (tests in `tests/test_review_quality.py`) |
| --- | --- |
| Sort-order bug missed by every model | deterministic `rules:sort-direction` (name/docstring promise vs sort direction + first-n slice), fix `reverse=True` |
| Tests expecting 1 item from a call with n=3 judged source bugs | `testcheck.check_contracts` marks them invalid before the judge |
| f-string SQL + hardcoded key routed as risk normal (security on 3B) | `routing.risk_of` uses the static SQL/secret rules; `escalated_risk` raises the risk after static analysis (security agent starts after it) |
| Unproven AI findings stayed medium although passing tests contradicted them | `verify.settle_unproven`: removed when a passing test exercises the named case, otherwise one level lower |
| 3B test writer cut off at 4,096 tokens three times (~260 s) | no retry once the output cap is reached |
| Agent card showed the planned model (7B) instead of the one that answered | cards show the model used, the fallback and the waiting time |

Static-only evals: 46% / 79% (all 64), 52% / 82% (dev), 25% / 62% (held-out, unchanged), 85% / 85% (original 12).
Suite: 236 passed, 3 skipped. UI smoke test (stub model): 7 tabs, 5 report formats, 0 console errors.
Stub-model screenshots removed from the repository (only real-model output is shown); `scripts/demo_stub.py` renamed
`scripts/ui_test_server.py` (UI tests only). Still not run: the per-model benchmark on the labelled dataset.

Laptop re-run of `orders.py` after these fixes (standard, 124.1 s, 9,769 tokens, VRAM 2,361 MB, RAM 13.34 GB): risk
high and security routed to 7B (fell back to 3B: 3.0 GB free), sort-order bug reported by `rules:sort-direction`,
the count-contradicting test marked invalid, "Empty List Handling" rejected by a passing test, unproven findings
lowered. Still wrong: the 3B fix model deleted the line after the SQL and division lines (2 of 3 fixes failed), and the
ready `reverse=True` fix was never tried because the 3-fix limit was used up. **Fix:** `fixes.deterministic_fix`
writes the standard repair for f-string SQL into a variable + `execute(var)` (placeholders, values as parameters) and
for `return expr / len(x)` (empty check); it runs before any model call and is validated like any patch. Fixes that
need no model call are added on top of `FIX_MAX_FINDINGS`. Suite: 236 passed, 3 skipped.


## 2026-12-10 · Reliability program, session 2: Phase 1 finished, Phase 2 built

Session 1 had committed the test-validity benchmark and the baseline but no reliability code and no handoff. Numbers,
denominators and known defects: [RELIABILITY_STATUS.md](RELIABILITY_STATUS.md).

| Area | Change | Files |
| --- | --- | --- |
| Contracts | signatures, defaults, documented exceptions, examples and special cases, 9 languages; conditions such as "n is negative or over 12" are evaluated or left open | `core/contracts.py` |
| Test validation | every generated test is checked on its own before it runs; a rejected, broken or non-compiling test no longer costs the others; unsafe tests never run; random code runs twice; new classes `ambiguous_spec` and `flaky`; no repair call while a usable test is left | `core/testvalidity.py`, `core/testcheck.py`, `core/graph.py` |
| Test writer, judge, fix prompts | get the documented facts; the fix prompt gets the analysis, trusted tests and the rejection rules | `core/prompts.py` |
| Defect analysis | cause, function, expected and existing behaviour, security impact; decides repair, model or abstain | `core/repairs.py` |
| Code-written repairs | SQL parameters, division by zero, sort direction, unused imports, credentials, documented limits, resources, yaml.load, mutable defaults | `core/repairs.py` |
| Patch rejection | forbidden changes are rejected, whoever wrote the patch | `core/patchrules.py` |
| Fix loop | equivalent patches are not tried twice; three failures end as "unresolved, needs human review"; status `abstained` cannot be approved; required environment variables are reported and set in the sandbox | `core/fixes.py`, `core/sandbox.py`, `app/api/reviews.py`, `web/*.js` |
| Benchmark | `repair` suite: 219 cases with hidden tests, scorer, label check | `evals/reliability/repair_*.py`, `score_repair.py` |

Bugs found on the way: `return f(x)` was read as a function definition, so failing tests were not linked to findings; a bound
LIKE parameter was reported as SQL injection; credentials on neighbouring lines were merged into one finding; wrong-arity
errors raised inside Ruby and PHP code were called source bugs.

Behaviour change: `return sum(x) / len(x)` without documentation is no longer "fixed" with a guessed `else 0`; the agent
abstains. Tests of the old helper `deterministic_fix` were rewritten for the new rules.

Label and case corrections: the dev case `pg_login` imported psycopg2, which is not installed, so it failed to load before
and after any patch; the import was moved into a function. No label was changed.

Not measured: everything that needs the Qwen models, latency, RAM, VRAM, Docker. Static benchmark unchanged against
`84a18bd`: 44/95 planted bugs found, 13 false alarms. Suite: 416 passed, 3 skipped. Expenditure $0.


## 2026-12-12 · Phase 1 continued: fresh test-validity holdout (scheduled run, Session 1 prompt)

The Saturday scheduled run carried the stored Session 1 prompt (Phases 0–1), although sessions 1 and 2 had already committed
Phases 0–2 and session 3 never ran. The container still held session 1's uncommitted draft; it was superseded by origin and
kept only on a local branch. Work stayed inside the prompt's scope (Phase 1).

Baseline reproduced at `178c68e`: ruff clean, 416 passed / 3 skipped; static-only evals 46% / 79% (unchanged); `check_labels`
243 cases, 0 problems; test-validity scores identical to session 2's record.

| Change | Commit | Evidence |
| --- | --- | --- |
| Local sandbox: generated tests get a private HOME/USERPROFILE (a `rm ~/.env` that passed validation reached the real home; only Go was isolated) | `df61c65` | `test_local_sandbox_hides_the_real_home_folder`; all 9 languages still run |
| Old holdout retired into dev; fresh holdout (20 families, 139 cases, 9 languages) by a separate agent that did not see the validator | `df791d0` | `check_labels` 0 problems; scored once before any change |
| Validator: object-not-None vacuous tests; a `False` flag is not a "zero" input; "<value> for a <condition>" documents a result; fewer-than-n count rule only without a documented filter | `6cf217f` | 7 new unit tests; dev trusted 86/88 → 86/87, valid rejected 1 → 0 |

Fresh holdout, before → after: trusted-set validity 40/46 (87.0%) → 40/45 (88.9%); invalid recognised 31/70 → 32/70;
invalid/ambiguous used as proof 1/83 → 1/83; valid thrown away 2/58 → 2/58. **Target 98% not met on unseen data.**
Repair suite unchanged (dev 73/94, holdout 30/46). `orders.py` stand-in review: tests 8/8, 3 fixes verified, 1 abstention.
Suite: 429 passed, 3 skipped. Model-dependent metrics (Qwen test validity, model fixes, latency, RAM/VRAM): not yet measured.
These are developer measurements, not independent verification.


## 2026-12-22 · Follow-up of three orders.py reviews (two deep, one standard)

The reported numbers match reviews made before the fixes of 2026-12-09/12, so every issue was reproduced on `39b69fd` first.

| # | Reported | State at `39b69fd` | Change (tests: `tests/test_orders_followup.py`) |
| --- | --- | --- | --- |
| 1 | SQL fix always fails | repair written by code already right. **Open:** a `?` without a value, a dropped value and `(order_id)` instead of `(order_id,)` were "verified" | `patchrules._sql_rules` rejects them; worked SQL examples in the fix prompt (5 languages) |
| 2 | Deep mode without tests | retry at the cap already stopped; still zero tests | `core/testwriter.py`: 3 functions per request (Python), second try with the standard-mode writer and a smaller request, fewer tests for a smaller model. Found on the way: a failed planner switched off security, tests and fixes |
| 3 | Severity changes between runs | reproduced: the critic's rating replaced the rule's | the tool's severity always wins |
| 4 | Critic adds findings | reproduced (type hints twice) | `verify.dedupe`, `not_reported`: final count can never exceed the raw count; findings only the critic reports are dropped and listed |
| 5 | Sort bug missed | rule and test proof already there | severity high → medium as requested |
| 6 | Too many memory fallbacks | RAM estimate already there | 7B priority (unload, bounded wait), low/info fixes on 3B, load times in the trace |
| 7 | Deep mode slow | ~260 s of the 380 s were three cut-off answers (already fixed) | `MAX_CONCURRENT_MODELS=auto` by VRAM; a 4 GB GPU stays at 1 |

CI: `pip-audit` failed on CVE-2026-137940 (Pillow, no fixed version on PyPI, code not reachable) → `scripts/audit_deps.py`.
Behaviour change: with sort-direction at medium, this rule alone no longer blocks the quality gate (`GATE_SEVERITY=high`).
Static benchmark (46% / 79%) and repair benchmark dev split (73/94, 0 wrongly verified) unchanged. Not measured: real models, speed, memory, Docker, the
PowerShell changes.


## 2026-12-22 (later) · First laptop runs after the follow-up: samples/user_service.py, standard and deep twice

Measured on the laptop (Docker sandbox, real models): 569 s standard, 898 s and 742 s deep; 500 of 501 executed tests of the suite passed
(the failing one read the laptop's own `.env`). Scored against `samples/README.md` (9 planted problems, 1 trap): the trap was never flagged.

| Seen | Cause | Change (tests: `tests/test_user_service_followup.py`) |
| --- | --- | --- |
| wrong generated tests reported as "confirmed" (made-up MD5 values, page 2 of a one-page list, `ping` in a sandbox without network) | the judge model's guess counted as proof | outcome `suspected_bug`: an opinion, never proof. Digests, documented pagination, "must be positive", undecodable input and outside programs are decided by code |
| deep run lost the security agent | 7B answered HTTP 500 twice; only out-of-memory texts led to a fallback | one retry, then the next smaller model; Ollama's message is shown |
| 1/6, 4/7, 4/8 fixes verified | bandit's note on every process start blocked each shell fix; pickle and password hashes have no small fix | code-written shell repair; pickle and password hashes ask a person without model calls |
| unsafe text printed as "fix:" (still `shell=True`) | the reviewer's idea was shown, not the checked patch; GitHub offered it as a one-click suggestion | only verified patches are fixes; the rest is labelled "not checked" |
| path traversal claimed for `pickle.loads`, real one "unproven" | no check for path claims | needs a file operation; an unchecked variable in a path is "supported" |
| `python -m cli review x.py` printed "Passed" with no file | missing files were skipped | exit code 2 when none of the files exists |

The command line now prints where the time went. Benchmarks (dev): test validity 187/246 (was 186), false proof 0/131, repairs 73/94, 0 wrongly
verified. Not measured yet: the effect on time and results with the real models.

Laptop run of the suite (same evening): 519 passed, 1 failed, 25 skipped. The failure was a real gap: the new shell repair turned
`echo {x}` into `["echo", x]`, but `echo`, `dir`, `copy`, ... are part of the shell on Windows and not programs. Such commands are no
longer repaired this way, and a model patch that does it is rejected.

Laptop review of `samples/orders.py` (standard, 110.75 s): all 7 tool-backed findings right, 3 fixes verified, but 4 of the 11 comments were
useless: two claims the code contradicts, one vague claim, and one finding made only from the judge model's opinion (added earlier the same day).
Now: such opinions are no finding; claims about a case the function already handles or cannot have are rejected; a wrong average in a
generated test is the test's fault; unproven claims are not counted as issues and get one line each at the end.

Laptop, `user_service.py`: standard 244.15 s (was 569 s; security ran on 3B because 7B ran out of memory), deep 556.85 s (was 742-898 s). No wrong
proof in either run. Both reported 7 of the 9 planted bugs as verified; `withdraw()` was missed and `page()` only appeared as an unproven claim
in deep mode. Now both have a deterministic rule (`rules:documented-limit`, `rules:short-slice`), general "does not handle exceptions" advice is
rejected (it had renamed two real findings), the double shell finding is merged, strings broken by a line break in generated tests are
joined, and the memory check for 7B happens at the call's turn. 3B 74 tokens/s, 7B 11 tokens/s on this machine.

## 2026-12-22: reviews of changes, current cloud models, GitHub App, MCP, premium tier, command line

Six features in one evening. What already existed was extended, not written twice: hosted providers, the webhook, SARIF and the job queue
were there. The pipeline of agents, the routing table for Ollama, the static tools and the evaluation framework are unchanged; a single-file
review sends the same prompts as before (tested).

| Feature | Main files | Decisions |
| --- | --- | --- |
| Review of a change | `core/diff_parser.py`, `change_source.py`, `cross_file.py`, `pr_reviewer.py`, `ignore.py` | the diff of a pull request is made with git, because GitHub's API cuts large ones off; cross-file problems are found by rules, so they are proof and cost no model time; ignore and settings files come from the state before the change |
| Cloud models | `core/providers/` | GPT-4o and GPT-4o mini are switched off on 2027-01-14, so GPT-6 Luna and GPT-6.2 Sol are the defaults. The old Anthropic and OpenAI requests would have been refused by current models (temperature, forced tool, `max_tokens`). Setting `LLM_PROVIDER` is the permission to send code |
| GitHub App | `app/github_bot.py`, `app/pr_queue.py`, `docs/GITHUB_APP.md` | generated tests do not run for pull requests without Docker: the code of a stranger would run next to the App's key |
| MCP server | `mcp_server/`, `docs/MCP.md` | no dependency on the MCP package; answers the current protocol (2026-07-28, no handshake) and the older ones |
| Premium tier | `core/routing.py`, `core/providers/ollama_provider.py` | used only when it is installed and only where the table says 7B |
| Command line | `cli.py`, `core/progress.py`, `config_file.py`, `apply_fixes.py` | `--fix` and the MCP tool write verified fixes only; a `.codereview.yml` in a repository cannot switch on a hosted provider |

Mistakes found while testing, each with a test now: `python -m mcp_server` started inside a project loaded the project's own `app` package;
the Ollama names in `.env` would have been sent to OpenAI; an empty `OPENAI_BASE_URL=` gave an empty address; a failed review left its
GitHub check "in progress" for ever; a deleted fork crashed the bot; symbolic links in a pull request could point to files of the server.

Suite: 743 passed, 4 skipped. Static benchmark unchanged: 46% recall, 79% precision on 64 cases. Repairs 73/94, 0 wrongly verified.

## 2026-12-23: after the nine-model run on a cloud GPU

The user ran one 17-line file through the API with nine models (7B to 72B). Most of what looked wrong was this program, not the models; the
file was rebuilt and the models' answers replayed.

| Seen | Cause | Now |
| --- | --- | --- |
| broken fixes in the `fix` field (`shell=False` with one text, `return None; return x / y`) | a suggestion the fix step had not tried, or had left to a person, stayed in the field | `fix` holds verified replacements only, `patch` the whole diff, `idea` what nobody could prove; wrong ideas are dropped |
| no fix for `eval`, `os.popen`, the unused password | no repair existed; an unused password became a required environment variable | `ast.literal_eval`, argument lists, the line removed; each checked like every patch |
| "0 of 4 written tests were found" | only top-level test functions were run | `unittest` and pytest classes are turned into functions first (`core/testshape.py`) |
| "Test ... fails" as a verified bug at line 1 | the test never flushed its temporary file, so the code read an empty one | the flush is added; unreadable input proves nothing; a line number inside `eval` text is not a line of the file |
| "Connections are never closed" for a file, two findings for one `eval` | wording and categories | own title for files, one finding |
| empty description in the user's script | the key is `message` | `description` holds the same text |

The run cannot rank models: static tools find 9 of the 10 problems of that file without any model.

New in the same round: more places for models (`docs/MODELS.md`), pull request features (walkthrough, checks, commands, team memory, path instructions,
reuse of reviews), GitLab, more checkers. Sizes chosen for the GPU profiles are not benchmark results.

Suite: 855 passed, 4 skipped with the checkers installed. Benchmarks after the change: static-only 46% recall, 79% precision; repairs 73/94, 0 wrongly verified; test validity 188/246, 0 valid tests rejected, 0 false proofs.

## 2026-12-23: realistic benchmark files

19 held-out files of 206 to 412 lines with 59 labelled problems (`evals/realistic/`, labels in `evals/cases_v2.py`) and the suites `realistic` and
`full`; `v1` and the default `all` (64 files) are unchanged, so older results stay comparable. Static tools alone: 7% recall, 10% precision. The
files showed that `.tsx` was checked as `.ts`; repaired in `core/static.py`. Details in `docs/BENCHMARK_BASELINE.md`.

Suite: 858 passed, 8 skipped (checkers not on this machine's PATH). Static benchmark on the 64 cases unchanged: 46% recall, 79% precision.

## 2026-12-23: no line of a long file is hidden from the model

Three places cut code, and only the first one said so:

| Cut | Was | Now |
| --- | --- | --- |
| files over 150 lines | each agent got imports, signatures and lines that matched a word list (`core/compress.py`) | the whole file, or overlapping parts that start at functions (`core/windows.py`), each with an outline of the rest |
| prompts longer than the context | Ollama dropped the start of the prompt without an error; the size was guessed as a third of the characters, too low for Qwen, which needs a token per digit | sizes are estimated on the safe side (checked against the tokenizers of GPT-4 and Llama 3); Ollama gets `truncate: false` and `shift: false` and refuses instead |
| diffs over 3,500 characters | the rest was left out | removed lines and the numbers of changed lines go to the part they belong to |

Also: a part whose prompt or answer does not fit is halved; a part that fails is named in the review's errors with its lines; a cut-off answer of a
hosted model is an error, no longer "no findings"; the critic judges the findings of a long file in groups; the limit of 20 comments grows with the
file; parts that a change does not touch are not asked about. Test writer, test judge and fix agent get the functions they work on and as much
around them as fits. One limit remains: when code removed at a single place would fill more than a third of a prompt, it shows the start and says how many lines follow.

`REVIEW_PART_LINES=400` replaces `COMPRESS_OVER_LINES`. Long files take more requests: a 1,600-line file is 5 parts per agent.

Tested with stand-in models and mocked servers only (`tests/test_long_files.py`), not yet with a real model.

## 2026-12-23, evening: after 12% on the realistic files

The pipeline is the same; its parts were repaired: verifier (names, kinds, quotes), critic (proof rule), specialists (complete scope, questions about
lines from `core/leads.py`, entry-point table), merging of double findings, answers with small slips, false alarms of ruff, tsc, bandit, semgrep, go vet and the
built-in rules on framework code. New: suite `realistic-dev` (22 practice files, 81 problems). Causes, numbers and limits: `docs/BENCHMARK_BASELINE.md`.

## 2026-12-23, night: chat, slop detector, merge rules, ratings, history, code index

Six features on top of the pipeline (`docs/FEATURES.md`). The agents, the critic, the verifier, the fix step and the model routing are as before; one node was added to
the graph (`slop`). Differences from the request: the slop agent is `core/slop.py`, because `core/agents.py` is a module and `core/agents/` would hide it;
auto-approval is off by default; ❔ was added to the three outcomes after a merge; weekly and monthly texts come with a merge, not from a timer.

Tested with real git repositories, the real database and stand-ins for the model and for GitHub. Not tested: a real model in the chat, and an installed App on github.com.
Static benchmark unchanged: 46% recall, 80% precision.

## 2026-12-23, night: semantic diff, own rules, security review, triage, several services, dashboard

`docs/FEATURES.md` describes them. Two nodes were added to the graph so far (`slop`, `rules`); agents, critic, verifier, fixes and routing are unchanged. Differences from the request:

- `core/rules_agent.py`, `core/secrets_scanner.py`, `core/security_scan.py` and `core/security_report.py` instead of files in `core/agents/` and `reports/`, for the reason given above.
- The example pattern `execute(.*SELECT|...` is not a valid regular expression; such a rule is refused with a hint.
- The lookup at osv.dev is off until it is asked for, because the project promises that nothing leaves the machine without a yes.
- A rule in words does not block by default. GitHub sign-in for the dashboard comes with the user management.
- tree-sitter is a normal dependency now. The package used before (`tree-sitter-language-pack`) downloads grammars at run time in its current version and no longer had the function this project called.

Checked: osv.dev only against a stand-in with its documented answers (the host is blocked where this was built); GitHub only against stubs; rules in words and the security agent only with stand-in models.

## 2026-12-24: VS Code extension, fixes and conflicts, tests for a project, tickets, accounts, marketplace

`docs/FEATURES.md` describes them. The pipeline, its agents and the model routing are unchanged; the graph has no new node. Differences from the request:

- **VS Code:** the extension only talks to this machine, and a workspace cannot change the address. Review on save has a mode of its own (`static`), because a local model needs minutes for a file. Not published: that needs an account at both marketplaces.
- **Auto-fix:** nothing is pushed without `--push`, and nothing when the project has no tests or they fail already. The GitHub App needs a yes of the server and of the repository.
- **Tests:** repairs of existing tests are shown as a diff and written only with `--write`: a repaired expectation says what the code does now, and that may be the bug.
- **Tickets:** a settings file names the variable of a token, and only variables of ticket systems; a Jira of one's own must be named in the environment too. Otherwise any repository could have a token sent somewhere.
- **Accounts:** sessions are in the database, not in Redis, so that a blocked person is out at once and SQLite is enough. PyJWT instead of authlib (it was there already); python3-saml is optional.
- **Marketplace:** agents are checks in words, not code in a sandbox, so there is nothing to execute at all. The example address of a public list does not exist; eight packs come with the tool, and `MARKETPLACE_REGISTRY` names another list.

Found on the way: `SANDBOX_IMAGE` was documented but had no effect; it works now, and is needed for projects with packages.
