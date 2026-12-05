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
