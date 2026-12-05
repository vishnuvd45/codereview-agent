# Architecture

Status: Phases 1-5 complete (2026-12-05). This document describes the system as it is in the repository, not as planned.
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
| Storage | SQLite review history | `app/store.py` |
| Frontend | plain HTML/CSS/JS, no build step | `web/` |
| GitHub | GitHub App webhook, inline review comments with suggestion blocks | `app/github_bot.py` |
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
| Attempt 1 | the replacement already in the review (from a specialist or the critic) | no |
| Attempts 2-3 | fix agent (role `fix`, large tier in standard/deep) with the previous attempt and its evidence | yes |
| Validate | patch an in-memory copy; Python parse check; static + quality analysis before/after (new findings = regressions); generated tests re-run on the patched copy in the sandbox (passed→failed = regression) | no |
| Verdict | **verified**: a linked `source_bug` test now passes, or the tool rule behind the finding stopped firing, and no regression; **failed**: did not apply/parse/load, regression, or the linked test still fails; **unverified**: nothing broke but nothing proved it | no |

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

## 4. Test outcomes (`core/testcheck.py`)

`passed`, `source_bug`, `invalid_test`, `environment`, `dependency`, `timeout`, `skipped`, `inconclusive`.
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

| Provider | Structured output | Key | Hosted (needs `ALLOW_HOSTED_CODE=true`) |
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

## 5. API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/health` | provider, models, sandbox per language, static tools, readiness |
| POST | `/api/estimate` | agents, reasons, model calls and time estimate before a review |
| POST | `/api/reviews` | start a review (`filename`, `code`, `repo_path?`, `mode?`) |
| GET | `/api/reviews/{id}/events` | live server-sent events (node status, logs, result) |
| POST | `/api/reviews/{id}/cancel` | cancel a running review |
| GET | `/api/reviews` / `/api/reviews/{id}` | history / one review |
| GET | `/api/reviews/{id}/fixes` | proposed patches: diff, explanation, regression risk, status, evidence per attempt |
| POST | `/api/reviews/{id}/fixes/{fix_id}/approve` · `/reject` | record a decision (failed fixes cannot be approved); never writes to a repository |
| POST | `/webhook` | GitHub App pull-request events (signature checked) |

FastAPI also serves OpenAPI docs at `/docs`.

## 6. Known architectural limits (Phase 1)

- Single-process server with in-memory run registry; SQLite history. No job queue yet (Phase 6).
- Embeddings are cached in memory per process; the symbol index is cached on disk per file hash. No pgvector yet.
- The call graph resolves calls through imports and unique names; calls on objects of unknown type are not resolved.
- Frontend is a single page without a build step; dashboard sections are planned (Phase 8).
