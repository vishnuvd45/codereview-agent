# Resume entry

Placeholders in `[brackets]` must be filled from a real laptop run (`scripts\benchmark.ps1` →
`docs/BENCHMARK_BASELINE.md`). Do not fill them with targets or estimates. Numbers without brackets are measured.

**CodeReview Agent** — hybrid multi-agent AI code reviewer · Python, FastAPI, LangGraph, Ollama, Docker, PostgreSQL,
GitHub Actions · [github.com/vishnuvd45/codereview-agent](https://github.com/vishnuvd45/codereview-agent)

- Built a hybrid code-review pipeline (LangGraph) combining static analysers (Ruff, Bandit, mypy, Semgrep) with
  specialist LLM agents and a deterministic evidence verifier that rejects unsupported AI claims; on a 64-case labelled
  benchmark with traps and a held-out split, reached [X]% precision / [Y]% recall vs [Z]% precision for a single-prompt
  baseline (static-only baseline: 79% precision, 46% recall, measured).
- Designed hardware-aware model routing for a 4 GB laptop GPU (Qwen2.5-Coder 1.5B/3B/7B by task and code risk, one
  model call at a time, unload-on-switch, OOM fallback, response caching), cutting review time on a 132-line file from
  433 s to [N] s and tokens from 15,021 to [M]; in 10 real laptop reviews peak VRAM stayed at 2.2–3.5 GB of 4 GB
  (measured).
- Made AI output verifiable: generated tests run in a hardened Docker sandbox (no network, read-only, 512 MB) across 9
  languages, and AI-proposed patches are re-tested in an isolated copy (tests + static analysis before/after, ≤ 3
  attempts) and require human approval — the system never merges or writes to a repository.
- Shipped it as a product: FastAPI backend with a bounded job queue, SQLAlchemy/Alembic (SQLite/Postgres), GitHub App
  PR reviews with deduplicated inline comments and a verified-only quality gate, SARIF/PDF reports, Prometheus +
  OpenTelemetry, and a CI pipeline (lint, bandit, pip-audit, 236 automated tests, Docker build, benchmark thresholds).

Short version (one line): *Hybrid multi-agent code reviewer (LangGraph, Ollama, Docker) that verifies AI findings with
static analysis, sandboxed tests and a deterministic verifier; runs on a 4 GB GPU via tiered 1.5B/3B/7B routing.*

Fill-in sources: [X]/[Y]/[Z] → `run_evals.py --configs all --split heldout`; [N]/[M] → the 132-line bank file in
standard mode (table A of the benchmark baseline); The test count (236) is the 2026-12-09 `pytest -q` result recorded in `docs/PHASE_LOG.md`.
