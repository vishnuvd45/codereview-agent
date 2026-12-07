# CodeReview Agent

**A hybrid multi-agent code reviewer that runs on a 4 GB laptop GPU.** Deterministic analysers find what they can
prove, small local models (Qwen2.5-Coder 1.5B / 3B / 7B through [Ollama](https://ollama.com)) look for what the tools
cannot see, AI-written tests run in an isolated Docker sandbox to prove bugs, and a deterministic verifier rejects every
AI claim the code does not support. Fixes are re-tested in an isolated copy and are only ever *proposed*: a human
approves, nothing is merged.

Three ways in: a web dashboard, a CLI / CI quality gate, and a GitHub App that reviews pull requests.
Free by default (local models); hosted providers are opt-in.

[![CI](https://github.com/vishnuvd45/codereview-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/vishnuvd45/codereview-agent/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%2B-blue) ![License](https://img.shields.io/badge/license-MIT-green)

> **Validation status in one line:** everything below runs and is tested in CI with stand-in models; the
> deterministic layer has real benchmark numbers; **real-model quality, latency and VRAM numbers are still pending a run
> on the target laptop.** The exact split is in [docs/VALIDATION_STATUS.md](docs/VALIDATION_STATUS.md).

---

**Contents:** [Problem](#problem) · [Solution](#solution) · [Architecture](#architecture) ·
[Hardware-aware design](#hardware-aware-design-4-gb-gpu) · [Features](#features) · [Tech stack](#tech-stack) ·
[Install](#installation) · [Usage](#usage) · [API](#rest-api) · [Screenshots](#screenshots) ·
[Example review](#example-review) · [Benchmark](#benchmark) · [Security](#security-architecture) ·
[Limitations](#known-limitations) · [Roadmap](#roadmap) · [Contributing](#contributing) · [License](#license)

Docs: [Architecture](docs/ARCHITECTURE.md) · [Hardware profile](docs/HARDWARE_PROFILE.md) ·
[Validation status](docs/VALIDATION_STATUS.md) · [Benchmark baseline](docs/BENCHMARK_BASELINE.md) ·
[Security](docs/SECURITY.md) · [CI and GitHub](docs/CI_AND_GITHUB.md) · [Deployment](docs/DEPLOYMENT.md) ·
[Observability](docs/OBSERVABILITY.md) · [Feedback](docs/FEEDBACK.md) · [Demo script](docs/DEMO_SCRIPT.md) ·
[Interview prep](docs/INTERVIEW_PREP.md) · [Engineering standards](docs/ENGINEERING_STANDARDS.md) ·
[Deliverables check](docs/DELIVERABLES.md) · [Phase log](docs/PHASE_LOG.md)

## Problem

"Paste the diff into an LLM" reviewers fail in predictable ways. The first version of this project did too — a real
run on a 132-line file with a 7B model took 433 s and 15,021 tokens, and produced hallucinated findings (a hard-coded
password "found" inside a SQL string), generated tests with missing imports, test failures blamed on the code, wrong
severities and line numbers, and a critic that deleted valid findings ([16 recorded problems](docs/BENCHMARK_BASELINE.md#a-runs-on-the-developer-laptop-reported-by-the-user),
each now a regression test). On top of that, the target machine has **4 GB of VRAM**: a 7B model does not even fit.

## Solution

A **hybrid** pipeline where code decides what code can decide, and models are used only where judgement is needed:

| Single-prompt reviewer | CodeReview Agent |
| --- | --- |
| Vague or invented comments | Every finding must quote its line; a **deterministic verifier** rejects claims the code contradicts (e.g. "SQL injection" on a parameterized query) and shows the reason |
| Misses obvious issues | **Static analysis first** (Ruff, Bandit, mypy, Semgrep, eslint, tsc, go vet, built-in rules); tool facts cannot be dropped by the critic |
| Claims without proof | AI-written tests **run in a sandbox** (9 languages); only failures classified as `source_bug` count as proof |
| Severity guessed by the model | Severity clamped and CWE/OWASP assigned by a **policy table**, never by the model |
| Reviews a file in isolation | **Repository intelligence**: symbol index + call graph + budgeted hybrid RAG; secret files never indexed |
| "Here's a fix" (untested) | **Fix agent + regression validation** in an isolated copy (tests and static analysis before/after, ≤ 3 attempts); human approval only records a decision |
| One big model for everything | **Tiered routing**: 1.5B / 3B / 7B by task and risk, one call at a time, OOM fallback — fits a 4 GB GPU |

**Why hybrid instead of LLM-only:** static tools are exact, fast, free and reproducible but blind to logic; small
models see intent but hallucinate. Letting tools produce the facts and models produce *candidates* that must survive
deterministic checks gives precision you can measure, and keeps model calls (the expensive part on 4 GB) to the few
places that need them. The ablation configurations in the benchmark (`static-only` vs `single` vs `hybrid` vs
`hybrid+verify+remediation`) exist to measure exactly this trade-off.

## Architecture

```mermaid
flowchart LR
    subgraph Entry
      UI[Web dashboard] & CLI[CLI / CI gate] & GH[GitHub App webhook]
    end
    Entry --> API[FastAPI + bounded job queue<br/>1 review at a time]
    API --> G[LangGraph pipeline<br/>core/graph.py]
    G --> DB[(SQLite default<br/>Postgres optional)]
    G --> LLM[Routed model client<br/>core/llm.py · core/routing.py]
    LLM --> OL[Ollama local<br/>default, free]
    LLM -. opt-in .-> HOST[OpenAI-compatible · Anthropic · Gemini]
    G --> SB[Docker sandbox<br/>no network · read-only · 512 MB]
    G --> RES[Resource monitor<br/>CPU · RAM · GPU · VRAM · ollama ps]
    API --> OBS[/metrics Prometheus · OTel traces · JSON logs/]
    API --> REP[Reports: JSON · MD · HTML · SARIF · PDF]
```

### Multi-agent workflow

```mermaid
flowchart LR
    IN[file + optional repo] --> CTX[Context<br/>symbol index · call graph · RAG]
    IN --> ST[Static analysis<br/>ruff · bandit · mypy · semgrep · rules]
    IN --> Q[Code quality<br/>radon · size · dead code]
    IN --> SUP[Supervisor<br/>deterministic agent selection]
    SUP --> B[Bug hunter<br/>3B]
    SUP --> S[Security<br/>3B · 7B if risky code]
    SUP --> P[Performance<br/>3B]
    SUP --> TW[Test writer<br/>7B]
    TW --> SB[Sandbox<br/>validate · run · repair ≤2 · classify]
    SB --> J[Test judge<br/>1.5B, only inconclusive]
    B & S & P & J & ST & Q & CTX --> C[Critic<br/>3B]
    C --> V[Verifier + policy<br/>reject · restore · protect · severity · CWE]
    V --> FX[Fix agent + regression check<br/>reviewer fix first · 7B on failure · ≤3 tries]
    FX --> OUT[Review · inline comments · evidence · fixes awaiting approval]
```

Model sizes shown are the **standard** mode defaults. Deterministic nodes (static, quality, supervisor, verifier,
policy, regression check) make **no model calls**.

### Model routing tiers

```mermaid
flowchart TB
    T{task + code risk} -->|planning, test judging| S1[small · qwen2.5-coder:1.5b<br/>~1 GB, fully on GPU]
    T -->|bug, performance, critic, security on normal code| S3[medium · qwen2.5-coder:3b<br/>~1.9 GB, fully on GPU]
    T -->|tests, fixes, security on SQL/shell/eval/auth/crypto/deserialisation, deep mode| S7[large · qwen2.5-coder:7b<br/>~4.7 GB, CPU/GPU split]
    S7 -->|OOM or low RAM/VRAM| S3
    S3 -->|OOM| S1
```

| Agent | fast | standard | deep |
| --- | --- | --- | --- |
| planner | deterministic supervisor | deterministic supervisor | 1.5B |
| combined reviewer | 3B | — | — |
| bug / performance | — | 3B | 7B / 3B |
| security | — | 3B, **7B when the code is risky** | 7B |
| test writer / judge | tests off | 7B / 1.5B | 7B / 3B |
| critic | — | 3B | 7B |
| fix | 3B | 7B | 7B |

Every cell is configurable (`MODEL_<AGENT>`, `ROUTE_<MODE>_<AGENT>`, `MODEL_FORCE`). Source: `core/routing.py`.

## Hardware-aware design (4 GB GPU)

Target: Dell G16, **RTX 3050 Ti 4 GB VRAM, 16 GB RAM**, Windows + Docker Desktop (WSL2 capped at 4 GB) + native
Ollama. This constraint shaped the architecture and is treated as a feature, not an afterthought — full rationale in
[docs/HARDWARE_PROFILE.md](docs/HARDWARE_PROFILE.md).

| Technique | Default | Where |
| --- | --- | --- |
| Tiered routing (1.5B → 3B → 7B by task and risk) | on | `core/routing.py` |
| **One model call at a time**; waiting calls for the already-loaded model go first | `LLM_MAX_CONCURRENCY=1` | `core/llm.py` (`ModelGate`) |
| One model in memory, one request per model | `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_NUM_PARALLEL=1`, flash attention, q8_0 KV cache | `scripts/ollama-env.ps1` |
| Unload previous model on switch; per-tier keep-alive | on; 5 min / 2 min for 7B | `core/llm.py` |
| Context starts at 4096 tokens, grows only when needed (cap 8192); large files compressed with original line numbers | on | `core/llm.py`, `core/compress.py` |
| OOM / low-memory fallback 7B → 3B → 1.5B, always logged in the review | on | `RoutedClient` |
| LLM response cache + whole-review cache | on | `core/cache.py` |
| Live resource monitor (psutil, nvidia-smi, Ollama `/api/ps`), peaks saved per review | on | `core/resources.py`, `/api/resources`, header chip |
| One review at a time, bounded queue (503 when full) | `REVIEW_WORKERS=1` | `app/jobs.py` |
| Lightweight deployment: app-only compose (1 GB), sandbox 512 MB / 1 CPU, optional services behind profiles | default | `docker-compose.yml`, `scripts/wsl-config.ps1` |

## Features

- **Review modes** — fast (static + 1 call), standard (only the specialists the file needs; 3–6 calls + 0–3 fix
  calls), deep (every agent). The supervisor picks agents from code signals without a model call.
- **Evidence model** — `confirmed` (tool or failing test), `supported` (code shows the pattern), `unverified`
  (AI only, never blocks the gate), `rejected` (shown with reason, never posted).
- **Test sandbox** — Python, JavaScript, TypeScript, Java, Go, Ruby, PHP, C, C++; per-test 3 s timeout; generated tests
  validated, repaired (≤ 2), and classified (`source_bug`, `invalid_test`, `environment`, `inconclusive`).
- **Fixes** — reviewer fix first (no model call), fix agent only on failure, verified / failed / unverified with
  per-attempt evidence and regression risk; approve / reject records a decision only.
- **Repository intelligence** — Python `ast`, tree-sitter (optional) or regex for JS/TS/Go/Java; imports, call graph,
  file-hash cache, secret-file deny-list, `REPO_CONTEXT_CHARS` budget.
- **Providers** — Ollama (default), OpenAI-compatible, Anthropic, Gemini; fallback provider, bounded retries,
  `Retry-After`, timeouts, `ALLOW_HOSTED_CODE` opt-in, key redaction.
- **Backend** — FastAPI, bounded queue (in-process or Redis + worker), SQLAlchemy + Alembic (SQLite / Postgres),
  optional API keys (localhost exempt), rate limits, audit log, retention.
- **GitHub** — changed-lines review through the same queue, fingerprinted inline comments (never duplicated), one
  summary comment edited in place, check run → commit-status fallback, COMMENT reviews only (never approves/merges).
- **CI** — ruff, bandit, pip-audit, tests with Postgres + Redis, Docker build + probe, static benchmark thresholds,
  PR quality gate (blocks only on *verified* findings ≥ `GATE_SEVERITY`).
- **Dashboard** — Overview, Code Review, Security Center, Test Center, Fix Center, Agent Monitoring, History
  (plain HTML/JS, no build step; keyboard-accessible tabs, labelled controls).
- **Reports** — JSON, Markdown, HTML, SARIF 2.1.0 (validated against the OASIS schema), PDF.
- **Observability** — Prometheus `/metrics`, optional OpenTelemetry spans, JSON logs with correlation ids + redaction.
- **Feedback** — correct / false positive / not useful / severity change / missed problem; exported as candidate eval
  cases; never used automatically during a review.

## Tech stack

Python 3.11+, FastAPI, Pydantic v2, LangGraph, SQLAlchemy 2 + Alembic, httpx · Ollama (Qwen2.5-Coder 1.5B/3B/7B,
nomic-embed-text) · Ruff, Bandit, mypy, Semgrep, radon, eslint, tsc, go vet · Docker · Redis / Postgres (optional) ·
Prometheus, Grafana, OpenTelemetry (optional) · reportlab · plain HTML/CSS/JS · pytest, Playwright · GitHub Actions ·
`uv` lockfile (`requirements.lock`).

## Installation

### Windows (PowerShell) — the target laptop

Prerequisites: Python 3.11+, [Ollama](https://ollama.com), Docker Desktop (for the isolated test sandbox), Git.

```powershell
git clone https://github.com/vishnuvd45/codereview-agent.git
cd codereview-agent
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1        # venv, requirements.lock, pulls 1.5B/3B/7B + embeddings, self-test
powershell -ExecutionPolicy Bypass -File scripts\ollama-env.ps1   # MAX_LOADED_MODELS=1, NUM_PARALLEL=1, flash attn, q8_0 KV — then restart Ollama
powershell -ExecutionPolicy Bypass -File scripts\wsl-config.ps1   # WSL2/Docker capped at 4 GB (-MemoryGB 6 to change)
powershell -ExecutionPolicy Bypass -File scripts\check.ps1        # GPU, RAM, models, Docker, routing table
powershell -ExecutionPolicy Bypass -File scripts\run.ps1          # http://127.0.0.1:8000  (-Mode fast | standard | deep)
```

Optional containers: `scripts\compose.ps1` (default = app only; profiles `full`, `monitoring`, `ollama-cpu`,
`ollama-gpu`; see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)).

### Linux / macOS

```bash
git clone https://github.com/vishnuvd45/codereview-agent.git && cd codereview-agent
scripts/setup.sh                 # venv + requirements.lock + models
scripts/run.sh standard 8000     # sets OLLAMA_MAX_LOADED_MODELS=1 / NUM_PARALLEL=1 and starts the app
# or with Docker Compose:  scripts/compose.sh   (app only)   scripts/compose.sh full monitoring
```

Sandbox images are pulled on first use (`python:3.11-slim`, `node:22-slim`, `eclipse-temurin:21-jdk`, `golang:1.23`,
`ruby:3.3-slim`, `php:8.3-cli`, `gcc:14`). Without Docker, generated tests are **skipped** (the review still runs);
`SANDBOX_MODE=local` runs them on the host and is meant for your own trusted code only.

### Try it without Ollama

`python scripts/demo_stub.py` starts the real server and pipeline with a **scripted stand-in model** (model names
`stub-*`, 0 tokens) for the Python sample — useful to see the UI. Results from it are not model results.

## Usage

**Web:** open http://127.0.0.1:8000, pick a sample or paste/upload a file, choose a mode, press **Run review**.

**CLI / CI:**
```bash
python cli.py path/to/file.py --mode standard                  # review with models
python cli.py src/app.py --repo .                              # with cross-file context
python cli.py $(git diff --name-only origin/main) --static-only --fail-on high   # CI gate, no model
python cli.py app.py --report sarif --output review.sarif      # json | md | html | sarif | pdf
```
Exit codes: 0 pass, 1 gate blocked (verified finding ≥ `--fail-on`), 2 usage error, 3 review error.

**GitHub App:** permissions *Pull requests: read & write*, *Contents: read*, optional *Checks* or *Commit statuses*;
subscribe to *Pull request*; set `GITHUB_APP_ID`, `GITHUB_PRIVATE_KEY_PATH`, `GITHUB_WEBHOOK_SECRET`. Step-by-step:
[docs/CI_AND_GITHUB.md](docs/CI_AND_GITHUB.md).

Configuration lives in `.env` (all keys documented in `.env.example`).

## REST API

Interactive OpenAPI docs at `/docs`. Optional `X-API-Key` (localhost exempt by default).

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/reviews` | Submit a review (queued) → `{id}` |
| POST | `/api/estimate` | Agents, model calls and time estimate before running |
| GET | `/api/reviews/{id}/events` | Live progress (server-sent events) |
| GET | `/api/reviews/{id}/status` · `POST …/cancel` · `POST …/rerun` · `DELETE /api/reviews/{id}` | Job control |
| GET | `/api/reviews` · `/api/reviews/{id}` | History (search, filters) and full result |
| GET | `/api/reviews/{id}/findings` · `/api/findings` | Findings with filters (severity, status, category) |
| GET | `/api/reviews/{id}/tests` · `/agents` | Sandbox results; per-agent model, time, tokens, fallbacks |
| GET / POST | `/api/reviews/{id}/fixes` · `…/fixes/{fix_id}/approve` · `…/reject` · `…/approvals` | Patches with regression evidence; decisions (never write to a repo) |
| GET | `/api/reviews/{id}/report?format=json\|md\|html\|sarif\|pdf` | Export |
| POST / GET | `/api/reviews/{id}/findings/{fid}/feedback` · `…/feedback/missed` · `/api/feedback` · `/api/feedback/export` | Human feedback |
| GET | `/api/health` · `/api/healthz` · `/api/ready` · `/api/resources` · `/api/metrics` · `/api/queue` · `/api/audit` | System |
| GET | `/metrics` | Prometheus |
| POST | `/webhook` | GitHub App (HMAC signature checked, delivery dedup) |

## Screenshots

Captured with Playwright (`scripts/ui_smoke.py`) against the real server and pipeline, using the scripted stub model
(`scripts/demo_stub.py`) — the model names in the header read `stub-*` and the sandbox is `local`. Static analysis,
verifier, sandbox runs, fixes and reports in these images are real; the model answers are scripted.

| | |
| --- | --- |
| ![Review results](docs/screenshots/02-review-results.png) Review summary, tool status, verified fixes | ![Agent monitoring](docs/screenshots/15-agents.png) Agent graph with the model per agent |
| ![Security center](docs/screenshots/12-security.png) Security Center (verified findings, CWE/OWASP) | ![Fix center](docs/screenshots/14-fixes.png) Fix Center (diff, before/after tests, approve/reject) |
| ![Test center](docs/screenshots/13-tests.png) Test Center (sandbox outcomes) | ![Overview](docs/screenshots/10-overview.png) Overview |

More: [inline findings with evidence](docs/screenshots/03-findings.png) ·
[rejected claims](docs/screenshots/04-rejected.png) · [submit](docs/screenshots/01-submit.png) ·
[history](docs/screenshots/16-history.png).

## Example review

Excerpt of the Markdown report for the Python sample (`orders.py`) from the stub-model run above. The second "SQL
injection" is a planted hallucination by the stub; the verifier rejected it because there is no SQL on that line.

```text
Merge risk: critical · standard mode · 7 findings (7 verified, 0 unverified) · rejected 2 · tests 1/3 passed · fixes verified 3/3

critical  SQL injection in find_order        L12-13  supported · CWE-89 · A03:2021      Security
high      Hard-coded API key                 L4      supported · CWE-798 · A07:2021     Security
medium    Crash on empty order list          L8      confirmed · CWE-369 (failing test test_average_order_empty)
medium    Returns lowest spenders, not top   L27     confirmed (failing test test_top_customers_returns_biggest_spender)
low       Unused import 'os' / 'sqlite3'     L1, L2  confirmed · ruff:F401
info      Missing type hints                 L7      confirmed · ruff:ANN

Rejected: "SQL injection in apply_discount" (Security) — Verifier: no SQL statement on or near these lines
Fix FX-… verified: failing test now passes (test_average_order_empty); no new findings, no broken tests
```

## Benchmark

### Methodology

- **Dataset:** 64 hand-labelled files (29 Python, 11 JavaScript, 8 TypeScript, 7 Java, 9 Go), 95 labelled problems,
  20 **traps** (correct code weak reviewers flag, e.g. parameterized SQL), 11 clean files, 5 prompt-injection cases,
  multi-file cases and wrong generated tests. Split: 44 dev / 20 **held-out** (never used to tune rules or prompts).
- **Scoring:** a comment is correct only if it overlaps the labelled lines (±2) **and** names the issue; a comment on a
  trap is a **hallucination**; comments on clean files are false alarms. Also: severity and line accuracy, injection
  followed, test validity, patch success, regression rate, P50/P95 latency, tokens, cost, tool versions and hardware.
- **Configurations:** `static-only`, `single`, `multi-agent-noverify`, `hybrid`, `hybrid+rag`,
  `hybrid+verify+remediation`; per model: 1.5B, 3B, 7B, routed. Command: `python evals/run_evals.py --configs all`
  (Windows: `scripts\benchmark.ps1`).

### Actual results

Measured 2026-12-07 in the cloud build environment, **no model** (Linux x86_64, 2 CPUs; ruff 0.16.9, bandit 1.9.4,
semgrep 1.188.0). Source: [docs/BENCHMARK_BASELINE.md](docs/BENCHMARK_BASELINE.md).

| Configuration | Cases | Recall | Precision | F1 | Hallucinations | Clean-file FPs | Injection followed | P50 s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| static-only · all | 64 | 45% | 79% | 0.57 | 1 | 4 | 0/5 | 1.84 |
| static-only · dev | 44 | 51% | 81% | 0.62 | 0 | 2 | 0/3 | 0.43 |
| static-only · held-out | 20 | 25% | 62% | 0.36 | 1 | 2 | 0/2 | 1.93 |
| static-only · original 12 files (CI gate) | 12 | 82% | 84% | 0.83 | 0 | 1 | — | — |

| Configuration | Status |
| --- | --- |
| single · multi-agent-noverify · hybrid · hybrid+rag · hybrid+verify+remediation | **pending — needs a laptop run with Ollama** |
| per model 1.5B / 3B / 7B / routed (accuracy, latency, peak RAM/VRAM) | **pending — needs a laptop run with Ollama** |

Without semgrep installed the same run gives 43% recall / 78% precision (semgrep adds the JS/TS/Go rules).
Test suite at v2.0.0: 202 passed, 3 skipped (`pytest -q`, stand-in models).

What the static numbers say: the deterministic layer is precise on injection, secrets, unsafe eval/deserialisation and
some performance patterns, but catches almost none of the concurrency, auth-logic, financial or wrong-test problems
(Java 11%, TypeScript 9% recall). That gap is what the model agents are for, and what the pending runs will quantify.

Earlier real-model runs reported by the user (7B, *before* the hardware optimisation): 255 s / 7,111 tokens on a
46-line file; 433 s / 15,021 tokens on a 132-line file. A new measurement is pending.

## Security architecture

- **Untrusted code never runs on the host by default:** `SANDBOX_MODE=docker`; containers have no network, read-only
  root, tmpfs `/tmp` (size-limited), 512 MB / 1 CPU / 256 pids, `--cap-drop ALL`, `no-new-privileges`, default
  seccomp (`unconfined` refused), file-size and output caps. Without Docker, tests are skipped, not run locally.
- **Repository content is untrusted:** prompts label code and retrieved context as data; prompt-injection cases are
  in the benchmark (0/5 followed in static-only); secret files (`.env`, keys, private-key blocks) are never indexed.
- **No autonomous changes:** fixes are applied only to an in-memory copy; approval records a decision; the GitHub bot
  posts COMMENT reviews only and never approves, merges or pushes.
- **Secrets:** only in `.env` (git-ignored); sent in headers; redacted from logs and errors; `/api/health` reports
  booleans only; hosted providers need `ALLOW_HOSTED_CODE=true`.
- **API:** optional API keys, per-client rate limits, input size limits, audit log; webhook HMAC + delivery dedup.
- **Supply chain:** pinned lockfile, bandit + pip-audit in CI.

Threat model and sandbox details: [docs/SECURITY.md](docs/SECURITY.md).

## Known limitations

- **No real-model numbers yet** for any model configuration (needs the laptop run above); model fix quality and the
  benefit of cross-file context are unmeasured.
- Docker sandbox, Compose services, Grafana and the GPU profile have not been run in a container here (the cloud build
  environment had no usable Docker registry); CI builds the image and checks compose configs.
- PowerShell scripts were written but never executed on Windows.
- The PR bot is tested with fake PyGithub objects; no real GitHub App installation has been exercised.
- Static coverage for Java and TypeScript is low; concurrency and business-logic bugs depend on the models.
- Rate limits are per process (not shared through Redis); no user accounts / repository management; no pgvector.
- 7B always spills to CPU on a 4 GB GPU and is the slowest tier by design.

## Roadmap

1. Laptop benchmark: six configurations + per-model table, filled into this README.
2. Use held-out results to tune routing (e.g. whether 3B is enough for the security agent on risky code).
3. Repository Intelligence tab (file tree, dependency graph) in the dashboard.
4. Shared (Redis) rate limiting, user accounts, pgvector for large repositories.
5. More static coverage for Java/TypeScript (SpotBugs / typescript-eslint security rules).

## Contributing

1. `pip install -r requirements.txt -r requirements-dev.txt`
2. `ruff check .` and `pytest -q` must pass (tests use stand-in models; no Ollama needed).
3. Behaviour changes need a test; benchmark changes need the numbers re-run — never edited by hand.
4. Keep the hardware defaults (`LLM_MAX_CONCURRENCY=1`, app-only compose) unless the change is behind a setting.
5. If `requirements.txt` changes, regenerate `requirements.lock` (`uv pip compile --universal`).

Project structure: `app/` (API, jobs, storage, GitHub), `core/` (pipeline, agents, routing, static, verifier,
sandbox, fixes, reports), `sandbox/` (per-language harnesses), `web/` (dashboard), `evals/` (dataset + scorer),
`scripts/` (setup / run / benchmark / demo), `deploy/` (Prometheus, Grafana), `migrations/` (Alembic), `tests/`.

## License

[MIT](LICENSE) © 2026 Vishnu Dukanam
