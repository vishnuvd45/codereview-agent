# CodeReview Agent

**A hybrid multi-agent code reviewer that runs on a 4 GB laptop GPU.** Deterministic analysers find what they can
prove, small local models (Qwen2.5-Coder 1.5B / 3B / 7B through [Ollama](https://ollama.com)) look for what the tools
cannot see, AI-written tests run in an isolated Docker sandbox to prove bugs, and a deterministic verifier rejects every
AI claim the code does not support. Fixes are re-tested in an isolated copy and are only ever *proposed*: a human
approves, nothing is merged.

Five ways in: a web dashboard, a CLI / CI quality gate, a GitHub App that reviews pull requests, a [VS Code extension](vscode-extension/README.md), and an MCP
server for Claude Code and Cursor. Reviews single files or whole changes, including **what a change breaks in files it does not touch**.
Free by default (local models); larger GPUs, your own model server and 14 hosted services are opt-in ([Models](docs/MODELS.md)).

[![CI](https://github.com/vishnuvd45/codereview-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/vishnuvd45/codereview-agent/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%2B-blue) ![License](https://img.shields.io/badge/license-MIT-green)

> **Validation status in one line:** the full pipeline has run end to end on the target laptop with real Qwen2.5-Coder
> models and the Docker sandbox (10 recorded reviews, [results below](#real-reviews-on-the-laptop)); the test suite is
> green on Windows and in CI; the deterministic layer has benchmark numbers; **the per-model benchmark (1.5B / 3B / 7B /
> routed on the 64 labelled cases) has not been run yet**; [preliminary runs](docs/BENCHMARK_BASELINE.md) of 14B, 32B and 70B models on 12 cases exist. The exact split is in
> [docs/VALIDATION_STATUS.md](docs/VALIDATION_STATUS.md).

---

**New: review a change**

```bash
python cli.py --diff                                   # everything you have not committed yet
python cli.py --diff HEAD~1                            # since a commit; also main...my-branch
python cli.py --diff --staged                          # what git commit would record now
python cli.py --pr https://github.com/owner/repo/pull/123      # nothing is posted
```

```text
[HIGH] `get_user` was renamed to `fetch_user`   app/report.py L5 · Cross-file · confirmed
    - def get_user(db, user_id):
    + def fetch_user(db, user_id):
    This line still uses `get_user` from app/users.py, but this change renamed it to `fetch_user`. It fails with AttributeError when it runs.
```

**On a pull request** ([GitHub App](docs/GITHUB_APP.md)) the summary says what the change does, function by function, with a diagram of who calls what,
the result of your own checks, and the review effort. People with write access can talk to it in comments:

| `/codereview ...` | |
| --- | --- |
| `review`, `full review` | review now; after a push only files the push affects are reviewed again |
| `ask <question>` | about the change, or as a reply to a finding |
| `ignore [reason]`, `ignore rule [reason]` | a finding or a rule is not reported again; hidden findings stay listed with who decided it |
| `remember <rule>` | a rule in plain words for every later review |
| `tests` | the generated tests that passed, ready to copy |
| `pause`, `resume`, `memory`, `forget <number>`, `help` | |

GitLab merge requests work from the command line and in GitLab CI: `python cli.py --pr https://gitlab.com/group/project/-/merge_requests/12 --comment`.

---

**Contents:** [Problem](#problem) · [Solution](#solution) · [Architecture](#architecture) ·
[Hardware-aware design](#hardware-aware-design-4-gb-gpu) · [Features](#features) · [Tech stack](#tech-stack) ·
[Install](#installation) · [Usage](#usage) · [API](#rest-api) · [Screenshots](#screenshots) ·
[Real review](#example-review-real-laptop-run) · [Benchmark](#benchmark) · [Security](#security-architecture) ·
[Limitations](#known-limitations) · [Roadmap](#roadmap) · [Contributing](#contributing) · [License](#license)

Docs: [Architecture](docs/ARCHITECTURE.md) · [Hardware profile](docs/HARDWARE_PROFILE.md) ·
[Validation status](docs/VALIDATION_STATUS.md) · [Benchmark baseline](docs/BENCHMARK_BASELINE.md) ·
[Security](docs/SECURITY.md) · [CI and GitHub](docs/CI_AND_GITHUB.md) · [GitHub App setup](docs/GITHUB_APP.md) · [Models](docs/MODELS.md) · [MCP server](docs/MCP.md) · [Deployment](docs/DEPLOYMENT.md) ·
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
| Misses obvious issues | **Static analysis first** (Ruff, Bandit, mypy, Semgrep, eslint, tsc, go vet, built-in rules); tool facts cannot be dropped by the critic. Optional: ShellCheck, hadolint, actionlint, yamllint, cppcheck |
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
    SUP --> S[Security<br/>3B · 7B if risky code<br/>or a tool finds SQLi / a secret]
    SUP --> P[Performance<br/>3B]
    SUP --> TW[Test writer<br/>7B]
    TW --> SB[Sandbox<br/>validate · run · repair ≤2 · classify<br/>contract check on expected values]
    SB --> J[Test judge<br/>3B, only inconclusive]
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
    T{task + code risk} -->|planning| S1[small · qwen2.5-coder:1.5b<br/>~1 GB, fully on GPU]
    T -->|bug, performance, critic, test judge, security on normal code| S3[medium · qwen2.5-coder:3b<br/>~1.9 GB, fully on GPU]
    T -->|tests, fixes, security on SQL/shell/eval/auth/crypto/deserialisation, deep mode| S7[large · qwen2.5-coder:7b<br/>~4.7 GB, CPU/GPU split]
    S7 -->|OOM or low RAM/VRAM| S3
    S3 -->|OOM| S1
```

| Agent | fast | standard | deep |
| --- | --- | --- | --- |
| planner | deterministic supervisor | deterministic supervisor | 1.5B |
| combined reviewer | 3B | — | — |
| bug / performance | — | 3B | 7B / 3B |
| security | — | 3B, **7B when the code is risky** (SQL built from values, secrets, shell, eval, auth/crypto — from the code or from a static-analysis finding) | 7B |
| test writer / judge | tests off | 7B / 3B | 7B / 3B |
| critic | — | 3B | 7B |
| fix | 3B | 7B | 7B |

Optional fourth tier: `ollama pull deepseek-r1:14b` (9 GB). When it is installed, the bug, security and critic agents use it wherever the
table says 7B; without the memory for it they use 7B as before. Its effect on review quality has not been measured.

Every cell is configurable (`MODEL_<AGENT>`, `ROUTE_<MODE>_<AGENT>`, `MODEL_FORCE`). Source: `core/routing.py`.

## Hardware-aware design (4 GB GPU)

Target: Dell G16, **RTX 3050 Ti 4 GB VRAM, 16 GB RAM**, Windows + Docker Desktop (WSL2 capped at 4 GB) + native
Ollama. This constraint shaped the architecture and is treated as a feature, not an afterthought — full rationale in
[docs/HARDWARE_PROFILE.md](docs/HARDWARE_PROFILE.md).

| Technique | Default | Where |
| --- | --- | --- |
| Tiered routing (1.5B → 3B → 7B by task and risk) | on | `core/routing.py` |
| **One model call at a time on a 4 GB GPU** (2 above 6 GB of VRAM, 3 above 10 GB); waiting calls for the already-loaded model go first | `MAX_CONCURRENT_MODELS=auto` | `core/llm.py` (`ModelGate`) |
| One model in memory, one request per model | `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_NUM_PARALLEL=1`, flash attention, q8_0 KV cache | `scripts/ollama-env.ps1` |
| Unload previous model on switch; per-tier keep-alive | on; 5 min / 2 min for 7B | `core/llm.py` |
| Context starts at 4096 tokens, grows only when needed (cap 8192). A file or diff that does not fit is reviewed in overlapping parts: every line is shown, none is cut | on | `core/llm.py`, `core/windows.py` |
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
  validated, repaired (≤ 2), and classified (`source_bug`, `invalid_test`, `environment`, `ambiguous_spec`, `flaky`, `inconclusive`).
- **Only verified fixes are called fixes** — a suggestion that no check could prove is shown as an idea, and one that is wrong by itself (does not parse,
  keeps the problem, adds a new one) is not shown at all.
- **Fixes** — standard repairs written by code first (no model call), fix agent only when needed, abstains when the right
  behaviour is not documented; verified / failed / unverified / abstained with per-attempt evidence and regression risk; approve / reject records a decision only.
- **Reviews of a change** — git diff, staged changes or a pull request: every changed file runs through the pipeline with its diff,
  findings are grouped by file with before/after lines and limited to what the change touched. **Cross-file checks** (rules, no
  model) find calls to renamed or removed functions, calls that no longer fit a signature, imports missing from the dependency
  files, requests for a removed route, migration columns the model class lacks, and conflict markers. `.codereviewignore`, batches
  for large changes; files beyond `MAX_PR_FILES` get the checks without AI agents, and the result says so.
- **Project settings** — `.codereview.yml`: mode, severity threshold, ignore patterns and the project's own rules in plain words.
- **Repository intelligence** — Python `ast`, tree-sitter (optional) or regex for JS/TS/Go/Java; imports, call graph,
  file-hash cache, secret-file deny-list, `REPO_CONTEXT_CHARS` budget.
- **Pull request checks** — title, description, tests changed, size, and your own in plain words. A check in words blocks only with a quote that is
  really in the change, so a model cannot block a merge by a claim.
- **Providers** — Ollama (default, also on another machine, with profiles for 16 to 80 GB GPUs), LM Studio, vLLM, llama.cpp, OpenAI, Anthropic, Gemini,
  OpenRouter, Groq, Together, DeepSeek, Mistral, xAI and others, or `LLM_PROVIDER=auto`; fallback provider,
  bounded retries, `Retry-After`, timeouts, key redaction, tokens and estimated cost per review. Code leaves the machine only when
  `LLM_PROVIDER` says so.
- **After the review** ([docs/FEATURES.md](docs/FEATURES.md)) — ask about findings (`--chat last`), dismiss them per repository, rate them, rules for what blocks a
  merge, what became of findings after the merge, fix rate and false positive rate.
- **Slop detector** — comments that repeat the code, copies, wrappers, placeholders, dead branches, with the simpler version.
- **Semantic diff** — syntax trees of both versions: files that only changed in layout skip the agents, the others are reviewed with a list of what changed in the logic.
- **Your own rules** — patterns, limits and rules in words, in `.codereview.yml` or `.codereview/rules/`.
- **Security review** — `--security`: secrets, vulnerable and look-alike packages, OWASP and audit controls, HTML/PDF/SARIF reports.
- **Triage** — risk, review time, labels and reviewers. **Several services** — what a change breaks in another service or repository.
- **Reports** — `/dashboard`: trends, fix rate, false positives, rules, team, with CSV and JSON.
- **VS Code extension** — squiggles, a list, verified fixes in the light bulb, questions at a finding, review on save; talks only to your own machine.
- **Fixes on a pull request** — `--auto-fix --push`: one commit with the verified fixes, only when the project's own tests pass in a container; never security fixes, never a merge.
  `--conflicts`: suggestions for merge conflicts.
- **Tests for your project** — `--qa`: tests for untested functions, for uncovered lines (`--coverage`), and repairs after a change (`--maintain`). Only tests that ran and passed.
- **Tickets** — Jira and Linear, for what was merged unsolved; a closed ticket solves its finding.
- **Accounts** — optional: roles, single sign-on (OpenID Connect, GitHub, SAML), admin pages, encrypted keys, audit log.
- **Marketplace** — packs of rules, agents and report templates; plain data, nothing in them is executed.
- **Code index** — callers, endpoints, models and tests of the whole repository, updated incrementally.
- **MCP server** — `review_file`, `review_diff`, `review_pr`, `get_findings`, `apply_fix`, `chat`, `chat_finding`, `rate_finding` for Claude Code, Cursor and others.
- **Backend** — FastAPI, bounded queue (in-process or Redis + worker), SQLAlchemy + Alembic (SQLite / Postgres),
  optional API keys (localhost exempt), rate limits, audit log, retention.
- **GitHub** — queued → in progress → completed check, five pull requests at a time, a newer push stops the review of the old
  commit; changed-lines review through the same queue, fingerprinted inline comments (never duplicated), one
  summary comment edited in place, check run → commit-status fallback, findings as annotations, questions answered in the thread; never merges, approves only when the repository asks for it.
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

## Usage

**Web:** open http://127.0.0.1:8000, pick a sample or paste/upload a file, choose a mode, press **Run review**.

**CLI / CI:**
```bash
python cli.py path/to/file.py --mode standard                  # review with models
python cli.py src/app.py --repo .                              # with cross-file context
python cli.py $(git diff --name-only origin/main) --static-only --fail-on high   # CI gate, no model
python cli.py app.py --report sarif --output review.sarif      # json | md | html | sarif | pdf
python cli.py --diff --severity critical,high                  # show only these
python cli.py --diff main --describe                           # also say what the change does, file by file
python cli.py app.py --provider lmstudio --model <name>        # other models for one command; --models lists them
python cli.py app.py --fix                                     # write VERIFIED fixes into the file (a copy is kept)
python cli.py app.py --watch --static-only                     # review again after every save
python cli.py --diff main --quiet                              # only the exit code: 0 clean, 1 findings, 2 error
python cli.py --qa src/orders.py                                # tests for functions no test uses
python cli.py --pr URL --auto-fix --push                       # verified fixes as a commit on the branch
python cli.py marketplace install django-rules                 # a pack of rules
python cli.py --diff main --static-only --format github        # annotations in GitHub Actions (also json, sarif)
```
Exit codes: 0 pass, 1 gate blocked (verified finding ≥ `--fail-on`), 2 usage error, 3 review error.

**Settings of a project** (`.codereview.yml` in its main folder, or `--config FILE`):
```yaml
mode: standard
severity_threshold: medium
ignore_patterns: ["*.test.*", "migrations/", "vendor/"]     # more in .codereviewignore, same syntax as .gitignore
custom_rules:
  - All database queries must use parameterized statements
  - No hardcoded credentials
path_instructions:          # for some files only
  - path: "api/**"
    instructions: Every endpoint must check the user's permission
checks:                     # for a whole pull request; mode error blocks, warning only shows
  - {name: Changelog, instructions: A new option must be described in CHANGELOG.md, mode: warning}
builtin_checks: {title: warning, description: warning, tests: error, size: off}
llm_provider: ollama        # a hosted provider counts only with --config, so a repository cannot send your code away
```

**Hosted models:** `LLM_PROVIDER=openai`, `anthropic` or `gemini` with its key in `.env`, or `auto` (the first one with a key, else
Ollama). Defaults: GPT-6 Luna / GPT-6.2 Sol, Claude Haiku 5.5 / Claude Sonnet 5.6. The review shows tokens and estimated cost.

**VS Code:** [vscode-extension](vscode-extension/README.md). **GitHub App:** step-by-step in [docs/GITHUB_APP.md](docs/GITHUB_APP.md). **MCP server:** [docs/MCP.md](docs/MCP.md).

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

Screenshots will be taken from real reviews on the laptop (Ollama + Docker sandbox). Earlier images made with a
scripted stand-in model were removed so that nothing in this repository shows output that did not come from a real
model. To add them: run a review in the dashboard, capture the Code Review, Security, Test, Fix and Agent Monitoring
tabs, and save them as `docs/screenshots/*.png`.

## Example review (real laptop run)

`orders.py` sample, **standard mode, 2026-12-09**, on the laptop (RTX 3050 Ti 4 GB, 15.7 GB RAM, Ollama
qwen2.5-coder 1.5B/3B/7B, Docker sandbox). Copied from the dashboard; this run is *before* the fixes it led to
(described below).

```text
Merge risk: critical · 10 issues (1 critical, 2 high, 4 medium, 2 low, 1 info) from 13 raw (4 merged, 1 restored)
Time 337.1 s · 14,348 tokens · peak VRAM 2,361 MB · peak RAM 14.98 GB · 1 model call at a time

critical  SQL Injection Vulnerability       L12     confirmed · CWE-89 · A03:2021 · bandit B608   Security
           (the critic removed it; the verifier restored it: the code shows the pattern)
high      Hardcoded secret                  L4      supported · CWE-798 · rules                    Static
high      Division by Zero Error            L8      confirmed · CWE-369 · failing test test_average_order_empty_list_raises_error
medium    Insufficient Customer Handling    L23-24  "confirmed" by 3 failing tests (wrong verdict, see below)
medium    Database Query Missing Existence Check · Invalid Input Handling · Empty List Handling   unverified
low       Unused import 'os' / 'sqlite3'    L1, L2  confirmed · ruff F401
info      Missing type hints                L7      confirmed · ruff ANN

Sandbox (Docker): 10 tests written by the model · 10 ran · 6 passed · 4 failed as source bugs
Fixes: FX-F47933 verified (division by zero: failing test now passes, no new findings)
       FX-F6DA23 failed   (patch crashed: set() of dicts -> TypeError in the linked tests)
       FX-DAC46F failed   (patch deleted the return line -> new ruff findings; the rule still fired)
Fallback: every 7B call (tests, fix) ran on 3B: only 0.8-1.5 GB RAM free, the 7B pre-check needs 4 GB
Agent generation times: bug 50.9 s · security 27.6 s · performance 19.8 s · tests 42.5 s · critic 35.1 s
```

What this real run showed, and what was changed because of it (regression tests in `tests/test_review_quality.py`):

| Seen in the run | Change |
| --- | --- |
| **Missed bug:** `top_customers()` sorts ascending and keeps `[:n]`, so it returns the customers who spent the *least*. No agent said so | deterministic rule `rules:sort-direction`: a function whose name or docstring promises the largest items (top, most, highest) but sorts ascending and keeps the first items is reported, with `reverse=True` as the fix |
| Three tests expected `['Bob']` from `top_customers(orders)` with `n=3`; the 3B judge called them source bugs | contract check: an expected list shorter than what the call's own `n` asks for (when the code returned exactly that many) is an invalid test, decided before the judge |
| The file has an f-string SQL query and a hardcoded key, but was routed as risk *normal* (security on 3B) | risk detection uses the static SQL and secret rules; a high/critical security fact from static analysis raises the risk before the AI agents start |
| "Empty List Handling" stayed at medium although `test_top_customers_empty_orders_list` passed | unproven AI findings are removed when a passing generated test exercises the case they name, otherwise lowered one severity level |
| In the 380.5 s deep run the 3B test writer was cut off at the 4,096-token cap three times (~260 s) while other agents waited | an answer cut off at the cap is not retried with the identical request |
| The 3B fix model rewrote the SQL and division lines but deleted the line after them (laptop re-run after these fixes) | standard repairs written by code, validated like any patch: parameterized query (`?` / `%s`) and an empty check before `/ len(x)`; fixes that need no model no longer use up the 3-fix limit |
| The test-writer card said `7b` although 3B answered | agent cards show the model that actually answered, the fallback, and the time spent waiting for a turn |

The two failed patches show the regression check working as intended: both were rejected automatically and nothing
was applied.

## Benchmark

### Methodology

- **Dataset:** 64 hand-labelled files (29 Python, 11 JavaScript, 8 TypeScript, 7 Java, 9 Go), 95 labelled problems,
  20 **traps** (correct code weak reviewers flag, e.g. parameterized SQL), 11 clean files, 5 prompt-injection cases,
  multi-file cases and wrong generated tests. Split: 44 dev / 20 **held-out** (never used to tune rules or prompts).
- **Scoring:** a comment is correct only if it overlaps the labelled lines (±2) **and** names the issue; a comment on a
  trap is a **hallucination**; comments on clean files are false alarms. Also: severity and line accuracy, injection
  followed, test validity, patch success, regression rate, P50/P95 latency, tokens, cost, tool versions and hardware.
- **Realistic suite** (`--suite realistic`): 19 more held-out files of 206 to 412 lines (Django, DRF, FastAPI, Flask, SQLAlchemy,
  Express, WebSocket, React, Go, Java), 59 labelled problems of the kind found in pull requests (access control, races, leaks, a wrong
  migration, bugs visible only through an imported file) and 4 clean files. The sources are in `evals/realistic/`. Use
  `--mode hybrid+rag` with it, so that the model also gets the imported files (the default mode does not).
- **Practice files** (`--suite realistic-dev`): 22 more large files with 81 problems, written by authors who had not seen the held-out ones. Rules and
  prompts are tuned on these, never on `realistic`.
- **Suites:** `v1` = the quick 12 files, `all` (default) = the 64 files, `realistic` = the 19 large held-out files, `full` = those 83.
- **Configurations:** `static-only`, `single`, `multi-agent-noverify`, `hybrid`, `hybrid+rag`,
  `hybrid+verify+remediation`; per model: 1.5B, 3B, 7B, routed. Command: `python evals/run_evals.py --configs all`
  (Windows: `scripts\benchmark.ps1`).

### Actual results

#### Real reviews on the laptop

Every review below ran on the user's laptops (RTX 3050 Ti-class 4 GB GPU, 15.5–15.7 GB RAM) with real models (Ollama, Qwen2.5-Coder) and was reported from the
dashboard or CLI. Source: [docs/BENCHMARK_BASELINE.md](docs/BENCHMARK_BASELINE.md) and
[docs/PHASE_LOG.md](docs/PHASE_LOG.md). n/r = not reported.

| Date | File | Mode | Time | Tokens | Peak VRAM | Peak RAM | What happened |
| --- | --- | --- | ---: | ---: | ---: | ---: | --- |
| 2026-12-07 | `orders.py` (28 lines) | standard | 157.6 s | 11,855 | 2,438 MB | 15.1–15.2 / 15.7 GB | every 7B call fell back to 3B (low RAM) |
| 2026-12-07 | `user_service.py` (52 lines) | standard | 152.4 s | 17,256 | 2,438 MB | 15.1–15.2 / 15.7 GB | 3B only; all 6 tool-detectable problems found, parameterized-query trap not flagged; 16 tests in Docker; 1 fix verified |
| 2026-12-07 | smaller file (CLI) | standard | 98 s | n/r | 3,527 MB | 13.45 GB | 7B test writer wrongly skipped (pre-check bug, fixed) |
| 2026-12-07 | `user_service.py` (CLI) | standard | n/r | n/r | n/r | n/r | first 7B security run: 5 findings (3B: 0 on the same file) |
| 2026-12-09 | `orders.py` | deep | 173.7 s | 6,046 | 2,289 MB | 14.34 / 15.46 GB | agents replayed empty cached answers (cache bug, fixed); 9 tests in Docker, 6 passed; 2/3 fixes verified |
| 2026-12-09 | `orders.py` | deep | 380.5 s | 6,817 | 2,279 MB | 13.75 / 15.46 GB | 7B → 3B for bug, security and tests (2.7 GB RAM free); 3B test writer cut off at 4,096 tokens three times (~260 s; fixed: no retry at the cap); 2/3 fixes verified |
| 2026-12-09 | `orders.py` | standard | 114.9 s | 9,873 | 2,161 MB | 14.69 / 15.46 GB | 3B specialists returned 0 findings; 6 tests in Docker, 5 passed (1 source bug); 2/3 fixes verified; 7B → 3B fallback |
| 2026-12-09 | `orders.py` | standard | 297 s | 10,158 | 2,279 MB | n/r | all specialists answered; 3/3 fixes verified incl. the SQL injection fix; sandbox failed (Docker bind mount, fixed) |
| 2026-12-09 | `orders.py` | standard | 337.1 s | 14,348 | 2,361 MB | 14.98 / 15.69 GB | [example above](#example-review-real-laptop-run): 10 tests ran in Docker, 1/3 fixes verified, 7B → 3B fallback |
| 2026-12-09 | `orders.py` | standard | 124.1 s | 9,769 | 2,361 MB | 13.34 / 15.69 GB | **after the fixes**: risk high, security routed to 7B (fell back to 3B, 3.0 GB free); sort-order bug found by the new rule; wrong test marked invalid; "Empty List Handling" rejected by a passing test; 8 tests in Docker, 6 passed; 1/3 fixes verified (3B patches deleted the next line, which led to fixes written by code) |

Peak VRAM stayed between 2.2 and 3.5 GB on the 4 GB GPU in every run: one model call at a time and the 7B → 3B
fallback did their job. The tightest limit on this laptop is **system RAM** (Docker Desktop + browser + Ollama), which
pushed most 7B calls to 3B.

Earlier runs of the first version (7B, before the hardware-aware design): 255 s / 7,111 tokens on a 46-line file;
433 s / 15,021 tokens and 15 final findings on a 132-line file.

#### Deterministic layer (no model)

Measured 2026-12-09 in a Linux build environment, **no model** (Python 3.13, ruff 0.16.9, bandit 1.9.4, semgrep
1.188.0, mypy 2.3.1, eslint 10.1.0, tsc 7.0.2, go 1.24.7). Command: `python evals/run_evals.py --mode static-only`.

| Configuration | Cases | Recall | Precision | F1 | Hallucinations | Clean-file FPs | Injection followed | P50 s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| static-only · all | 64 | 46% | 79% | 0.58 | 1 | 4 | 0/5 | 1.66 |
| static-only · dev | 44 | 52% | 82% | 0.64 | 0 | 2 | 0/3 | 0.44 |
| static-only · held-out | 20 | 25% | 62% | 0.36 | 1 | 2 | 0/2 | 1.73 |
| static-only · original 12 files (CI gate) | 12 | 85% | 85% | 0.85 | 0 | 1 | — | 0.32 |

The sort-direction rule added on 2026-12-09 raised dev recall from 51% to 52% and the original-12 result from
82% / 84% to 85% / 85%; held-out is unchanged (the rule was not tuned on it). Without semgrep installed (the default
on Windows) recall is lower: 44% on all 64 cases, because semgrep adds the JS/TS/Go rules.

On the realistic suite (2026-12-23) the same tools find **3 of 59 problems (5% recall, 43% precision)**, with 3 comments on the 4 clean
files. These bugs need an understanding of what the code should do, which is the work of the models. The first model run, before the repairs of
that evening, found 12% (qwen2.5-coder:14b); see [the baseline](docs/BENCHMARK_BASELINE.md) for what was wrong and what a run afterwards has to show.

#### Model configurations — not run yet

| Configuration | Status |
| --- | --- |
| single · multi-agent-noverify · hybrid · hybrid+rag · hybrid+verify+remediation on the labelled cases | **not run yet** — `scripts\benchmark.ps1 -Configs all -Split heldout` on the laptop |
| per model 1.5B / 3B / 7B / routed (accuracy, latency, peak RAM/VRAM) | **not run yet** — `scripts\benchmark.ps1 -Split heldout` |

#### Cross-file checks (no model)

False alarms on real code: `python -m evals.cross_file_releases` compares consecutive releases of 18 well-known packages (Django,
Flask, FastAPI, Pydantic, Celery, pytest ...). A released package works, so every report there is probably wrong. 2026-12-22:
**2,275 changed files, 0 reports.** Two earlier rounds of the same test gave 19 reports that were wrong or of no use, which led to rules for packages moved
into `src/`, optional imports, nested requirements files and `__getattr__`. So these releases were used to tune the checks: the zero shows
that they are quiet on this set, not that false alarms are impossible. How many real cross-file problems they find has not been measured
on real pull requests; the known kinds are covered by tests.

Test suite: **743 passed, 4 skipped** (`pytest -q`, Linux, stand-in models) on 2026-12-22; 519 passed, 1 failed (fixed the same day),
25 skipped on Windows on 2026-12-22 before the change reviews were added (skips: language runtimes not installed).

What the static numbers say: the deterministic layer is precise on injection, secrets, unsafe eval/deserialisation and
some performance patterns, but catches almost none of the concurrency, auth-logic, financial or wrong-test problems.
That gap is what the model agents are for, and what the per-model benchmark will quantify.

## Security architecture

- **Untrusted code never runs on the host by default:** `SANDBOX_MODE=docker`; containers have no network, read-only
  root, tmpfs `/tmp` (size-limited), 512 MB / 1 CPU / 256 pids, `--cap-drop ALL`, `no-new-privileges`, default
  seccomp (`unconfined` refused), file-size and output caps. Without Docker, tests are skipped, not run locally.
- **Repository content is untrusted:** prompts label code and retrieved context as data; prompt-injection cases are
  in the benchmark (0/5 followed in static-only); secret files (`.env`, keys, private-key blocks) are never indexed.
- **No autonomous changes:** fixes are applied only to an in-memory copy; approval records a decision; the GitHub bot
  never merges or pushes, and approves only with `auto_approve_if_clean: true` in the settings of the base branch.
- **Secrets:** only in `.env` (git-ignored); sent in headers; redacted from logs and errors; `/api/health` reports
  booleans only; code goes to a hosted provider only when `LLM_PROVIDER` names one (or `auto`); `ALLOW_HOSTED_CODE=false` forbids it.
- **API:** optional API keys, per-client rate limits, input size limits, audit log; webhook HMAC + delivery dedup.
- **Supply chain:** pinned lockfile, bandit + pip-audit in CI.

Threat model and sandbox details: [docs/SECURITY.md](docs/SECURITY.md).

## Known limitations

- **The per-model benchmark has not been run**: model accuracy on the 64 labelled cases (single vs hybrid, 1.5B / 3B /
  7B / routed) is unmeasured. The real reviews above are individual runs, not a benchmark.
- **7B rarely runs on a 16 GB laptop with Docker Desktop and a browser open**: the RAM pre-check (4 GB free) sends most
  7B calls to 3B. Closing the browser and capping WSL2 (`scripts\wsl-config.ps1`) helps; this is a deliberate
  trade-off (no swapping, no crash), not a bug.
- 3B specialists still miss logic bugs that no tool or test exposes, and the 3B critic and judge make mistakes; the
  judge's wrong verdicts are caught automatically only for list-length contradictions.
- Compose services, Grafana and the GPU compose profile have not been run on the laptop; CI builds the image and
  checks the compose configs.
- Not there yet, compared with commercial pull request reviewers: Bitbucket and Azure DevOps and comments on lines in GitLab.
- The GitHub App is tested with a stub of GitHub and real git; it has not run as an installed App yet. Hosted providers, the
  DeepSeek-R1 tier, the larger model profiles, GitLab and the MCP server inside Claude Code or Cursor are tested without the real counterpart too.
- Cross-file checks are exact for Python and for named JavaScript/TypeScript imports. Methods called on an object, star imports and
  other languages are left to the agents. A change is reviewed file by file, so 10 files in standard mode take a laptop a long time.
- Static coverage for Java and TypeScript is low; concurrency and business-logic bugs depend on the models.
- Rate limits are per process (not shared through Redis); no pgvector.
- The VS Code extension is not in the marketplaces yet. Jira, Linear and the identity providers were replaced by stand-ins in the tests; Maven and Gradle did not run.
- 7B always spills to CPU on a 4 GB GPU and is the slowest tier by design.

## Roadmap

1. Laptop benchmark: six configurations + per-model table, filled into this README; real screenshots.
2. Use held-out results to tune routing (e.g. whether 3B is enough for the security agent on risky code).
3. Repository Intelligence tab (file tree, dependency graph) in the dashboard.
4. Shared (Redis) rate limiting, pgvector for large repositories.
5. More static coverage for Java/TypeScript (SpotBugs / typescript-eslint security rules).

## Contributing

1. `pip install -r requirements.txt -r requirements-dev.txt`
2. `ruff check .` and `pytest -q` must pass (tests use stand-in models; no Ollama needed).
   `scripts/ui_test_server.py` + `scripts/ui_smoke.py` run a headless-browser check of every dashboard tab.
3. Behaviour changes need a test; benchmark changes need the numbers re-run — never edited by hand.
4. Keep the hardware defaults (`MAX_CONCURRENT_MODELS=auto`, app-only compose) unless the change is behind a setting.
5. If `requirements.txt` changes, regenerate `requirements.lock` (`uv pip compile --universal`).

Project structure: `app/` (API, jobs, storage, GitHub), `core/` (pipeline, agents, routing, static, verifier,
sandbox, fixes, reports, change reviews, `providers/`), `mcp_server/` (MCP tools and protocol), `dashboard/` (reports and admin pages), `integrations/` (Jira, Linear), `marketplace/` (packs), `vscode-extension/`, `sandbox/` (per-language harnesses), `web/` (dashboard), `evals/` (dataset + scorer),
`scripts/` (setup / run / benchmark / UI tests), `deploy/` (Prometheus, Grafana), `migrations/` (Alembic), `tests/`.

## Author

Designed and built by **Vishnu Dukanam** ([@vishnuvd45](https://github.com/vishnuvd45)).

## License

[MIT](LICENSE) © 2026 Vishnu Dukanam
