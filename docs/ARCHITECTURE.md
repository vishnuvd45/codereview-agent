# Architecture

Status: Phases 1-16 complete (v2.0.0, 2026-12-07); sections 5d/6 cover Phases 10-13, [ENGINEERING_STANDARDS.md](ENGINEERING_STANDARDS.md) and [DELIVERABLES.md](DELIVERABLES.md) cover 15-16. This document describes the system as it is in the repository, not as planned.
Planned work is in [DEVELOPMENT_ROADMAP.md](DEVELOPMENT_ROADMAP.md).

## 1. Stack inventory

| Layer | Technology | Where |
| --- | --- | --- |
| Backend | Python 3.11+, FastAPI, Pydantic v2, server-sent events | `app/` |
| Orchestration | LangGraph `StateGraph` (fan-out / fan-in, reducers) | `core/graph.py` |
| Models | Ollama (default, local), OpenAI-compatible, Anthropic, Gemini; one routing table, fallback provider | `core/llm.py`, `core/routing.py` |
| Static analysis | Ruff, Bandit, mypy (Python); eslint (JS); tsc (TS); go vet (Go); Semgrep (local rules); built-in rules. Missing tools reported as unavailable | `core/static.py`, `sandbox/semgrep/` |
| Code quality | radon complexity / maintainability, function size, dead code | `core/quality.py` |
| Fixes | fix agent + regression validation in an isolated copy | `core/fixes.py` |
| Repository intelligence | symbol index (Python ast; tree-sitter or regex for JS/TS/Go/Java), imports, call graph, file-hash cache, secret deny-list, cross-file retrieval | `core/repo_index.py` |
| Verification | deterministic evidence checks, severity policy, test linking | `core/verify.py`, `core/policy.py` |
| Test execution | per-language harnesses; Docker (default) or explicit local opt-in | `core/sandbox.py`, `sandbox/<lang>/` |
| Test validation | syntax / name checks, repair loop, outcome classification, judge | `core/testcheck.py` |
| RAG | AST chunking, embeddings (Ollama `nomic-embed-text`), keyword + cosine hybrid | `core/rag.py` |
| Storage | SQLAlchemy 2: SQLite file by default, Postgres optional (`DATABASE_URL`); Alembic migrations | `app/db.py`, `app/store.py`, `migrations/` |
| Jobs | bounded review queue: in-process (default, 1 worker) or Redis (optional) with a standalone worker | `app/jobs.py`, `app/runs.py`, `app/worker.py` |
| API security | optional API keys (localhost exempt by default), per-client rate limits, audit log | `app/auth.py` |
| Frontend | plain HTML/CSS/JS, no build step; dashboard tabs (Overview, Code Review, Security Center, Test Center, Fix Center, Agent Monitoring, History) | `web/index.html`, `web/app.js` (review flow), `web/dashboard.js` (tabs) |
| GitHub | GitHub App webhook (delivery dedup), changed-lines review through the job queue, fingerprinted inline comments, one edited summary, check run / commit status | `app/github_bot.py`, `app/api/github.py` |
| Quality gate / CI | blocks only on verified findings ≥ `GATE_SEVERITY`; static-only CLI mode; GitHub Actions (lint, bandit, pip-audit, tests with Postgres/Redis, Docker, benchmark, gate) | `core/gate.py`, `cli.py`, `.github/workflows/ci.yml` — see [CI_AND_GITHUB.md](CI_AND_GITHUB.md) |
| Reports | JSON, Markdown, HTML, SARIF 2.1.0, PDF (reportlab) from one report model; counts checked against the listed findings | `core/report.py` |
| Evals | labelled dataset with planted bugs and traps, scorer | `evals/` |

## 2. Review pipeline

```mermaid
flowchart LR
    IN[Web UI / API / CLI / PR webhook] --> R[Retrieve: repo RAG]
    R --> ST[Static analysis<br/>ruff · bandit · semgrep · rules]
    R --> SUP[Supervisor<br/>mode + agent selection]
    SUP --> B[Bug hunter]
    SUP --> S[Security]
    SUP --> P[Performance]
    SUP --> TW[Test writer]
    TW --> SB[Sandbox<br/>validate · run · repair ≤2 · classify · judge]
    B --> C[Critic]
    S --> C
    P --> C
    SB --> C
    R --> Q[Code quality<br/>radon · size · dead code]
    ST --> C
    Q --> C
    C --> V[Verifier + policy<br/>reject · restore · protect · severity · CWE]
    V --> FX[Fix agent + regression check<br/>isolated copy · tests + static before/after · ≤3 tries]
    FX --> OUT[Review: findings, fixes, tests, counts, timings]
```

Static analysis, code quality and all AI branches run in parallel; the critic node waits for every branch.
The fix node runs after the critic, one fix at a time (one model at a time on a 4 GB GPU).

### Fixes and regression validation (`core/fixes.py`)

| Step | What happens | Model call? |
| --- | --- | --- |
| Pick | up to `FIX_MAX_FINDINGS` (3) findings with status confirmed/supported, span ≤ 15 lines, not type hints or complexity; test-proven first, then severity | no |
| Analyse | `core/repairs.py`: cause, expected and existing behaviour, impact; decides standard repair, model, or **abstain** with a reason (unproven, undocumented behaviour, unsafe context) | no |
| Attempt 1 | standard repair written by code, else the replacement already in the review | no |
| Attempts 2-3 | fix agent (role `fix`, large tier in standard/deep) with the analysis, trusted tests, the previous attempt and its evidence; equivalent patches are not tried twice | yes |
| Reject | `core/patchrules.py`: deleted code or returns, suppressed warnings, skipped tests, kept credentials or fallbacks, hidden errors, changed interfaces, new dependencies | no |
| Validate | patch an in-memory copy; Python parse check; static + quality analysis before/after (new findings = regressions); generated tests re-run on the patched copy in the sandbox (passed→failed = regression) | no |
| Verdict | **verified**: a linked `source_bug` test now passes, or the tool rule behind the finding stopped firing, and no regression; **failed**: did not apply/parse/load, regression, or the linked test still fails; **unverified**: nothing broke but nothing proved it; **abstained**: no patch on purpose | no |

Regression risk = the higher of a deterministic estimate (lines changed, signature changed) and the model's own
estimate. Approval (`/api/reviews/{id}/fixes/{fix_id}/approve|reject`) only records a decision in the review;
nothing is written to any repository.

### Code quality agent (`core/quality.py`)

Python: radon cyclomatic complexity per function (> `QUALITY_MAX_CC`), radon maintainability index
(< `QUALITY_MIN_MI`), functions longer than `QUALITY_MAX_FUNC_LINES`, unreachable statements after
return/raise/break/continue (AST), unused private functions. Brace languages: function size only.
Results are facts for the critic (it cannot drop them); per-check status is in `review.tool_status`.

### Review modes (`core/supervisor.py`)

| Mode | Agents | Model calls (typical) |
| --- | --- | --- |
| fast | static + quality + one combined reviewer + verifier | 1 |
| standard | static + quality + only the specialists the file needs + tests + judge + critic + fixes | 3–6, +0–3 fix calls |
| deep | static + quality + planner model + every specialist + tests + judge + critic + fixes | 6–8, +0–3 fix calls |

The supervisor decides from code signals (SQL, shell, files, network, secrets, loops, I/O) without a model call.

### Static tools per language (`core/static.py`)

| Language | Tools (when installed) |
| --- | --- |
| Python | bandit, ruff, mypy (annotated code only; missing third-party stubs ignored); radon in the quality agent |
| JavaScript | eslint (correctness rules only, no config lookup), semgrep |
| TypeScript | tsc `--noEmit` (missing modules / Node globals ignored), semgrep |
| Go | go vet (standard-library files; files with outside imports are reported as skipped), semgrep |
| others | semgrep, built-in rules |

Every applicable tool gets a status in `review.tool_status`: `ran`, `unavailable (<how to install>)`,
`skipped (<why>)` or `failed: <error>`. A tool that did not run is never listed as used. All findings share one
schema (`Finding`), with `rule_id` = `<tool>:<code>` and status `confirmed`.

### Repository intelligence (`core/repo_index.py`)

```mermaid
flowchart LR
    F[repo files] -->|skip deps, >200 KB, deny-list .env / keys / secrets / private-key blocks| P[parse]
    P -->|Python: ast · JS/TS/Go/Java: tree-sitter or regex| I[symbols · imports · calls]
    I -->|file-hash cache data/cache/index| C[(cache)]
    I --> G[call graph: imports first, then unique names]
    G --> X[cross-file context: callees, callers, then hybrid RAG · REPO_CONTEXT_CHARS budget]
```

The reviewed file is indexed from the submitted text (it replaces the repo copy). Context order: definitions the
file calls in other files, then functions in other files that call it, then hybrid RAG (embeddings + keywords).
Each chunk carries a `reason`. Prompts label the context as untrusted data. Stats are in `review.repo`.

## 3. Evidence model

Every finding has: `id`, file line range, `quote` (the exact code), `category`, `severity` (critical…info),
`confidence` (high/medium/low), `status`, `rule_id`, `cwe`, `owasp`, `evidence`, `fix`.

| Status | Meaning | Source |
| --- | --- | --- |
| confirmed | proven: a tool rule matched, or a test failed because of the code | ruff/bandit/semgrep, sandbox (`source_bug`) |
| supported | the code shows the pattern the claim needs | built-in rules, verifier positive checks |
| unverified | an AI claim with no independent evidence | AI agents |
| rejected | the code contradicts the claim (shown with the reason, never posted) | verifier |

Rules enforced in code:
1. An AI finding must quote its line. The line number is corrected from the quote; a quote not found in the file is rejected.
2. Claim-specific checks: "SQL injection" needs SQL text with interpolation and no placeholders; "sensitive data" needs sensitive names; and so on.
3. Tool facts and `confirmed` findings are always kept. `supported` AI findings removed by the critic are restored.
4. Severity is clamped per category by `core/policy.py`; CWE/OWASP come from the tool or the policy table, never from a model.
5. Only failing tests with outcome `source_bug` are attached as proof.

## 4. Test outcomes (`core/testvalidity.py`, `core/testcheck.py`)

Before running, each test is compared with the signatures and the documentation (`core/contracts.py`) and rejected on its
own when it cannot be right. `passed`, `source_bug`, `invalid_test`, `ambiguous_spec`, `flaky`, `environment`, `dependency`, `timeout`, `skipped`, `inconclusive`.
Deterministic classification first (where did it crash, was the error raised on purpose, was the call wrong);
assertion failures are then judged by a model against names, docstrings and comments. A test that cannot be proven
to fail because of the code is never used as evidence.

### Sandbox run statistics (`core/sandbox.py`)

Every run returns `stats`: mode, duration, written / collected / executed / passed / failed / skipped, exit code,
failed phase, output bytes and truncation, the limits in force and (local POSIX runs only) CPU seconds and peak RSS.
The review keeps the final run's stats plus repair count and outcome counts in `review.sandbox_stats`.
Threat model and limits: [SECURITY.md](SECURITY.md).

## 4b. Model providers (`core/llm.py`)

```mermaid
flowchart LR
    A[agent role + mode + risk] --> RT[routing table<br/>role → tier]
    RT -->|tier names of LLM_PROVIDER| P[RoutedClient: primary provider]
    P -->|Ollama only: OOM / low memory| SM[smaller tier 7B → 3B → 1.5B]
    P -->|LLMError after bounded retries| FB[RoutedClient: LLM_FALLBACK_PROVIDER]
    P --> C[(answer cache)]
```

| Provider | Structured output | Key | Hosted (needs `LLM_PROVIDER` to name it) |
| --- | --- | --- | --- |
| ollama | Ollama `format` = JSON schema | — | no |
| openai | `response_format: json_object` + schema in the system message | `Authorization: Bearer` | yes, unless the base URL is localhost |
| anthropic | forced tool call (`tool_choice`), schema as `input_schema` | `x-api-key` header | yes |
| gemini | `responseMimeType: application/json` + schema in the system instruction | `x-goog-api-key` header (never in the URL) | yes |

Hosted calls: `LLM_RETRIES` (2) bounded retries on timeouts, connection errors, 5xx and invalid answers; HTTP 429
waits for `Retry-After` (capped at `LLM_RETRY_MAX_WAIT`, else exponential backoff) and raises `RateLimitError` when
exhausted; 401/403/404/400 fail at once. Keys are redacted from every error and log line; `/api/health` reports
only booleans (`configured`, `hosted`, `allowed`). The opt-in is checked before a review starts and again whenever
a client is created, so no request is sent without it. Embeddings stay local (Ollama) unless the provider is an
opted-in OpenAI-compatible API.

## 5. Backend and API

### Services

| Concern | Module |
| --- | --- |
| HTTP app, middleware, webhook | `app/main.py` |
| Review endpoints | `app/api/reviews.py` |
| Health, readiness, metrics, queue, audit | `app/api/system.py` |
| Job queue (in-process / Redis) and worker process | `app/jobs.py`, `app/runs.py`, `app/worker.py` |
| Persistence and migrations | `app/db.py`, `app/store.py`, `migrations/` |
| Authentication, rate limiting | `app/auth.py` |
| Review orchestration | `core/graph.py` (`run_review` is the only pipeline entry point) |
| Static analysis, quality, repository index, verification, sandbox, tests, fixes, providers | `core/static.py`, `core/quality.py`, `core/repo_index.py`, `core/verify.py` + `core/policy.py`, `core/sandbox.py`, `core/testcheck.py`, `core/fixes.py`, `core/llm.py` + `core/routing.py` |
| GitHub integration | `app/github_bot.py` |
| Evaluation | `evals/` |

### Jobs

```mermaid
flowchart LR
    API[POST /api/reviews] -->|row status=queued| DB[(SQLite / Postgres)]
    API --> Q{JOB_BACKEND}
    Q -->|inprocess default| W1[REVIEW_WORKERS threads, default 1]
    Q -->|redis| RL[(Redis list)] --> W2[worker threads in the API or python -m app.worker]
    W1 --> RR[core.graph.run_review]
    W2 --> RR
    RR -->|status, review JSON, findings, agent executions, tests, patches| DB
    W2 -->|live events| RE[(Redis events list)] --> SSE[GET /events]
```

One review runs at a time by default (`REVIEW_WORKERS=1`): the GPU serves one model call at a time, so a second
review would only wait at the model gate. `JOB_MAX_QUEUE` (50) bounds the queue; beyond it new reviews get 503 with
`Retry-After`. Queue time is stored per review (`review.queue_seconds`). Jobs left queued/running when an in-process
server stops are marked `error` at the next start.

### Database

Tables: `reviews` (job + full review JSON + counts), `findings` (shown findings plus rejected ones with the reason),
`agent_executions` (node, status, ms, model, calls, tokens, queue wait, fallbacks, error), `test_results`, `patches`,
`approvals`, `feedback`, `audit_log`, `webhook_deliveries`. Alembic revisions: `0001` (the pre-Phase-6 `reviews`
table, left untouched when it already exists) and `0002` (everything else). The app upgrades on first use
(`DB_AUTO_MIGRATE=true`); `alembic upgrade head` does the same by hand. `RETENTION_DAYS` deletes old reviews at start,
`DELETE /api/reviews/{id}` and `POST /api/retention/purge?days=N` delete on request.

### Authentication and rate limiting

Off by default. `API_KEYS=k1,k2` requires `X-API-Key` (or `Authorization: Bearer`) on `/api/*`, except the probes;
requests from 127.0.0.1/::1 are exempt unless `AUTH_LOCALHOST_BYPASS=false`. Keys are compared in constant time and
only a short hash is written to the audit log. Rate limits are per client (key, else IP), sliding one-minute window,
kept in the process: `RATE_LIMIT_PER_MINUTE` (300), `RATE_LIMIT_REVIEWS_PER_MINUTE` (20); 429 with `Retry-After`.

### Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/health` | provider, models, sandbox per language, static tools, auth/jobs/database settings, model readiness |
| GET | `/api/healthz` · `/api/ready` | liveness · readiness (database at latest migration, queue usable; model server reported) |
| GET | `/api/resources` | live CPU/RAM/GPU/VRAM and loaded models |
| GET | `/api/metrics` | totals: reviews, severity distribution, verified findings, durations (P50/P95), test pass rate, tokens, fix verification rate, feedback, model per node, queue |
| GET | `/api/queue` · `/api/audit` | queue state and jobs · audit log |
| POST | `/api/estimate` | agents, reasons, model calls and time estimate before a review |
| POST | `/api/reviews` | queue a review (`filename`, `code`, `repo_path?`, `mode?`) → `{id, status, position}` |
| GET | `/api/reviews` | history with `q`, `risk`, `status`, `source`, `mode`, `limit`, `offset` |
| GET | `/api/reviews/{id}` · `/status` · `/events` | full review · status, queue position and wait · live server-sent events |
| POST | `/api/reviews/{id}/cancel` · `/rerun` | cancel (queued or running) · run the same file again |
| DELETE | `/api/reviews/{id}` | delete the review and its rows |
| GET | `/api/reviews/{id}/findings` | filters `severity`, `min_severity`, `status` (incl. `verified`), `category`, `confidence`, `include_rejected` |
| GET | `/api/reviews/{id}/tests` · `/agents` | tests with sandbox stats and log · agent executions, routing, resources, tokens, errors |
| GET | `/api/reviews/{id}/fixes` | proposed patches: diff, explanation, regression risk, status, evidence per attempt |
| POST | `/api/reviews/{id}/fixes/{fix_id}/approve` · `/reject` | record a decision (+ approvals row, audit); failed fixes cannot be approved; never writes to a repository |
| GET | `/api/reviews/{id}/approvals` | approval history |
| POST/GET | `/api/reviews/{id}/findings/{fid}/feedback` · `/api/reviews/{id}/feedback` | accept / reject / false_positive / severity_change |
| POST | `/api/retention/purge?days=N` | delete old reviews |
| POST | `/webhook` | GitHub App pull-request events (signature checked) |

OpenAPI: `/docs` and `/openapi.json`.

## 5b. Dashboard (`web/`)

| Tab | Shows | Data |
| --- | --- | --- |
| Overview | total reviews, verified (and verified security) findings, median / avg / P95 review time, test pass rate, tokens, fix verification rate, queue wait, severity distribution, verification and test outcomes, false-positive feedback, cached reviews, fallbacks, model per agent, live CPU/RAM/GPU/VRAM/loaded models (`n/a` when unavailable) | `/api/metrics`, `/api/resources` (polled every 5 s while open) |
| Code Review | editor, file upload, sample files, mode, estimate, live agent graph and trace, annotated code with severity / confidence filters, evidence, suggested fixes, tests, removed findings, repository context | `/api/reviews`, `/events`, `/api/estimate` |
| Security Center | security findings of the selected review with CWE / OWASP / rule / status; verified security findings across all reviews with search and severity filter | review JSON, `/api/findings?category=security&status=verified` |
| Test Center | sandbox mode, collected / executed / passed / skipped, exit code, duration, repairs; per test result, outcome, reason, error; stdout/stderr; test code | review JSON (`tests`, `sandbox_stats`, `sandbox_log`) |
| Fix Center | per patch: side-by-side original / proposed, unified diff, tests before → after, fixed / broken tests, tool rule resolved, new findings, attempts; approve / reject with a note | review JSON, `/fixes/{id}/approve|reject` |
| Agent Monitoring | execution graph by stage with status, time and model; per agent model, route, time, queue wait, calls, tokens, retries, fallbacks, errors; peak RAM / VRAM (`n/a` when not measured); queue state | `/api/reviews/{id}/agents`, `/api/queue` |
| History | search, risk / status / mode filters, open, re-run (live), delete, JSON per review, export the list as JSON or CSV, compare two reviews (metrics + findings only in one) | `/api/reviews`, `/rerun`, `DELETE` |

Accessibility: WAI-ARIA tabs (arrow keys, Home/End), every control labelled, visible focus, `prefers-reduced-motion`
respected, no horizontal scroll at 390 px. When API keys are on, the page asks for a key and sends it as `X-API-Key`
(live events then fall back to polling, because EventSource cannot send headers).

## 5c. Reports (`core/report.py`)

`report.build(review)` makes one report dict; the five renderers read only that dict, so every format lists the same
findings. Sections: summary (risk, mode, time, queue wait, counts by severity), verified findings by area (Security,
Bugs and correctness, Performance, Code quality), unverified findings (separate, never gate-blocking), rejected
findings with the verifier's or critic's reason, tests with sandbox stats and output, fixes with diff and regression
results (tests before → after, fixed / broken tests, new findings), agent metrics (model, route, time, queue wait,
calls, tokens, fallbacks, errors), models and tokens, resources (peak RAM / VRAM or `n/a`), tool status and
limitations. `check_counts()` runs before every render and fails if a displayed count differs from the listed findings.

| Format | Where | Notes |
| --- | --- | --- |
| JSON, Markdown, HTML | API, CLI, dashboard | HTML is standalone and print-friendly; untrusted text is escaped in HTML and Markdown |
| SARIF 2.1.0 | API, CLI (`--report sarif`), dashboard | one run; verified findings use the level of their severity, unverified AI claims are `note`; `security-severity` on security rules; validated against the official OASIS schema in tests (CI downloads it) |
| PDF | API, CLI, dashboard | reportlab (pure pip install, works on Windows) |

API: `GET /api/reviews/{id}/report?format=json|md|html|sarif|pdf` (attachment). CLI:
`python cli.py file.py [--static-only] --report sarif --output results.sarif` (several files go into one report).

## 5d. Observability, evaluation, feedback, deployment (Phases 10-13)

- Observability (`core/observability.py`, [OBSERVABILITY.md](OBSERVABILITY.md)): Prometheus registry in the process,
  `GET /metrics`; optional OpenTelemetry spans `review` → `agent.<node>` → `llm.generate` (no-op by default); JSON logs
  with a correlation id (request `X-Request-ID`, or the review id inside a job) and redaction of credentials and code.
- Evaluation (`evals/`, [BENCHMARK_BASELINE.md](BENCHMARK_BASELINE.md)): 64 labelled cases in five languages with a
  dev / held-out split; `run_evals.py --configs` compares static-only, single, multi-agent-noverify, hybrid,
  hybrid+rag and hybrid+verify+remediation (ablations via `Options.use_static`, `use_verifier`, `use_rag`,
  `use_tests`, `use_critic`, `use_fixes`); `--models` compares 1.5B / 3B / 7B / routed.
- Feedback ([FEEDBACK.md](FEEDBACK.md)): verdicts and missed problems stored in the `feedback` table with a snapshot
  of the finding; exported as candidate eval cases for a person to check. The pipeline never reads feedback.
- Deployment ([DEPLOYMENT.md](DEPLOYMENT.md)): default Compose = app only; Postgres, Redis, worker, Prometheus,
  Grafana and containerised Ollama are optional profiles with memory limits.

## 6. Known architectural limits

- Live events are kept in the API process (mirrored to Redis only with `JOB_BACKEND=redis`); rate limits are per process.
- No user accounts or repository management endpoints: API keys identify clients, not people.
- Embeddings are cached in memory per process; the symbol index is cached on disk per file hash. No pgvector yet.
- The call graph resolves calls through imports and unique names; calls on objects of unknown type are not resolved.
- Frontend is one page without a build step (no React): the existing stack was kept on purpose. The Repository Intelligence view (file tree, dependency graph) is not built; repository stats and retrieved context are shown in Code Review.
