# Architecture

Status: Phase 1 complete (2026-12-04). This document describes the system as it is in the repository, not as planned.
Planned work is in [DEVELOPMENT_ROADMAP.md](DEVELOPMENT_ROADMAP.md).

## 1. Stack inventory

| Layer | Technology | Where |
| --- | --- | --- |
| Backend | Python 3.11+, FastAPI, Pydantic v2, server-sent events | `app/` |
| Orchestration | LangGraph `StateGraph` (fan-out / fan-in, reducers) | `core/graph.py` |
| Models | Ollama (default, local) or any OpenAI-compatible API; per-role models | `core/llm.py` |
| Static analysis | Ruff, Bandit, Semgrep (local rules), built-in AST/regex rules | `core/static.py`, `sandbox/semgrep/` |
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
    ST --> C
    C --> V[Verifier + policy<br/>reject · restore · protect · severity · CWE]
    V --> OUT[Review: findings, tests, counts, timings]
```

Static analysis and all AI branches run in parallel; the critic node waits for every branch.

### Review modes (`core/supervisor.py`)

| Mode | Agents | Model calls (typical) |
| --- | --- | --- |
| fast | static + one combined reviewer + verifier | 1 |
| standard | static + only the specialists the file needs + tests + judge + critic | 3–6 |
| deep | static + planner model + every specialist + tests + judge + critic | 6–8 |

The supervisor decides from code signals (SQL, shell, files, network, secrets, loops, I/O) without a model call.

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

## 5. API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/health` | provider, models, sandbox per language, static tools, readiness |
| POST | `/api/estimate` | agents, reasons, model calls and time estimate before a review |
| POST | `/api/reviews` | start a review (`filename`, `code`, `repo_path?`, `mode?`) |
| GET | `/api/reviews/{id}/events` | live server-sent events (node status, logs, result) |
| POST | `/api/reviews/{id}/cancel` | cancel a running review |
| GET | `/api/reviews` / `/api/reviews/{id}` | history / one review |
| POST | `/webhook` | GitHub App pull-request events (signature checked) |

FastAPI also serves OpenAPI docs at `/docs`.

## 6. Known architectural limits (Phase 1)

- Single-process server with in-memory run registry; SQLite history. No job queue yet (Phase 6).
- RAG is in-memory per review; no persistent index or call graph (Phase 3).
- No automatic fix verification yet (Phase 2).
- Frontend is a single page without a build step; dashboard sections are planned (Phase 8).
