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
