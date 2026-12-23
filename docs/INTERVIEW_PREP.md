# Interview preparation: CodeReview Agent

Everything here describes the code as it is in the repository. File references let you open the code during an
interview. Numbers are only the measured ones; model numbers are pending a laptop run (see
[VALIDATION_STATUS.md](VALIDATION_STATUS.md)).

## 1. Two-minute explanation

"CodeReview Agent reviews a file or a pull request. It's a hybrid: first, deterministic tools — Ruff, Bandit, mypy,
Semgrep, eslint, tsc, go vet, and my own AST rules — produce facts. A supervisor, which is plain code, looks at signals
in the file — SQL, shell, file I/O, auth, loops — and decides which specialist agents are worth a model call. The
specialists (bugs, security, performance, test writer) are LangGraph nodes using local Qwen2.5-Coder models through
Ollama, with structured Pydantic outputs. The tests they write run in a hardened Docker container; a failing test is
classified, and only a `source_bug` counts as proof. A critic merges and filters, and then a deterministic verifier
checks every AI claim against the code: a finding must quote its line, and claim-specific checks reject, say, 'SQL
injection' when there's no SQL with interpolation. Severity and CWE come from a policy table. Finally a fix agent
proposes patches, which are re-tested in an isolated copy — they're marked verified only if the failing test now
passes and nothing new breaks — and a human approves. It never merges.

The whole thing is designed for my laptop: a 4 GB RTX 3050 Ti. A 7B model doesn't fit, so I route by task — 1.5B for
judging, 3B for most analysis, 7B only for tests, fixes and security on risky code — with exactly one model call at a
time, unload-on-switch, a 4K starting context, and fallback to a smaller model on out-of-memory."

## 2. Architecture

| Layer | Where | Key idea |
| --- | --- | --- |
| Entry | `app/api/reviews.py`, `cli.py`, `app/api/github.py` | three front-ends, one pipeline entry: `core.graph.run_review` |
| Queue | `app/jobs.py`, `app/worker.py` | bounded (503 when full), 1 worker by default, in-process or Redis |
| Orchestration | `core/graph.py` | LangGraph `StateGraph`; static, quality and AI branches fan out and join at the critic; reducers merge findings |
| Agent selection | `core/supervisor.py` | deterministic, from code signals; no planner model in standard mode |
| Routing | `core/routing.py`, `core/llm.py` | table (mode × role → tier), risk-based security escalation, `ModelGate`, `RoutedClient` fallback chain |
| Evidence | `core/verify.py`, `core/policy.py` | quote anchoring, claim checks, restore/protect, severity clamp, CWE/OWASP |
| Tests | `core/sandbox.py`, `core/testcheck.py`, `sandbox/<lang>/` | 9 language harnesses; validate → run → repair (≤ 2) → classify → judge (only inconclusive) |
| Fixes | `core/fixes.py` | reviewer fix first, fix agent on failure, ≤ 3 attempts, before/after tests + static |
| Repo intelligence | `core/repo_index.py`, `core/rag.py` | symbols/imports/call graph, file-hash cache, deny-list, budgeted context |
| Storage | `app/db.py`, `app/store.py`, `migrations/` | SQLAlchemy 2, SQLite default, Postgres optional, Alembic |
| Output | `core/report.py`, `web/` | one report model → JSON/MD/HTML/SARIF/PDF; dashboard tabs |
| Ops | `core/observability.py`, `.github/workflows/ci.yml`, `docker-compose.yml` | Prometheus, OTel, JSON logs; CI; profile-based compose |

## 3. Key decisions and trade-offs

**Hybrid over LLM-only.** Tools are exact and reproducible but blind to logic; small models see intent but invent
things. So tools produce facts the critic is not allowed to drop, models produce candidates, and code verifies them.
Cost: the verifier's claim checks are rule-based and can reject a true but unusual finding (it then shows as
rejected with the reason, so a human can still see it). The benchmark ablations (`multi-agent-noverify` vs `hybrid`)
are there to measure that trade-off.

**Why 1.5B / 3B / 7B routing on a 4 GB GPU.** Q4 weights: 1.5B ≈ 1 GB and 3B ≈ 1.9 GB fit fully in VRAM with room for
the KV cache; 7B ≈ 4.7 GB cannot fit, so Ollama splits layers onto the CPU and it is several times slower per token.
So 7B is used only where quality matters most and mistakes are expensive — writing tests (a wrong test produces false
proof), fixes, and security review when the code contains SQL/shell/eval/auth/crypto/deserialisation
(`routing.risk_of`). Judging a test against its name is a small classification task → 1.5B. Everything else → 3B.
The trade-off is explicit and configurable (`MODEL_FORCE` to benchmark one model everywhere; `deep` mode puts every
reviewer on 7B).

**One model call at a time.** Parallel calls on a 4 GB GPU fight over VRAM, and with `OLLAMA_MAX_LOADED_MODELS=1`
every interleaved call for a different model would reload weights. `ModelGate` (`core/llm.py`) is a condition-variable
gate: it admits `LLM_MAX_CONCURRENCY` calls (default 1) and, among waiting calls, serves the ones for the currently
loaded model first, which groups calls by model and minimises switches (counted in `cra_model_switches_total`). The
LangGraph branches are still parallel; they just queue for the GPU. On a bigger GPU you raise one setting.

**Deterministic supervisor instead of a planner model.** A planner call costs a model load and seconds; regex/AST
signals decide just as well whether a file needs a security agent. The planner model is kept for `deep` mode only.

**Reviewer fix first.** The specialist or critic often already proposed replacement lines; trying them first costs no
model call. The 7B fix agent runs only if that attempt fails, with the failure evidence fed back.

**Only `source_bug` failures are proof.** Generated tests are often wrong. `core/testcheck.py` classifies failures
(`source_bug`, `invalid_test`, `environment`, `dependency`, `timeout`, `inconclusive`) from the error and the test
body, repairs invalid tests up to twice, and asks the 1.5B judge only about inconclusive ones.

**SQLite + in-process queue by default, Postgres/Redis optional.** The laptop has 16 GB RAM shared with a 7B model;
every extra container costs memory. The default compose runs the app alone (1 GB limit); Postgres, Redis, worker,
Prometheus and Grafana are profiles. The same code path is tested against real Postgres 16 and Redis 7 in CI.

**Plain HTML/JS dashboard.** No build step, nothing to install on Windows, fewer dependencies to audit. Trade-off:
more manual DOM code (`web/app.js`, `web/dashboard.js`), mitigated by tests that check every referenced element id
exists.

## 4. Challenges (real ones from the phase log)

- **The first real run was bad:** 433 s, 15,021 tokens, hallucinated "hard-coded password" inside SQL, tests with
  missing imports, test failures blamed on the code, critic deleting valid findings. Each of the 16 problems became a
  regression test (`tests/test_regressions.py`), and a replay test feeds the pipeline the same bad model answers and
  checks the final review still gets 10/10 issues with 0 hallucinations.
- **Results marker lost** when a generated test printed without a trailing newline — the harness couldn't parse
  results. Found while adding sandbox statistics (Phase 4).
- **External worker mode** kept a stale `queued` copy of a job in the API process; only found by an end-to-end run
  against real Redis + Postgres (Phase 6).
- **A metric that was always 0:** `verified_security` compared the category to a value no finding had.
- **Self-review exposed over-severity:** running the quality gate on this repository flagged Bandit B603/B607
  (subprocess without shell) as critical command injection; fixed in the policy without changing benchmark numbers.
- **Honest benchmark growth:** going from 12 to 64 cases dropped static-only recall from 82% to 45% — the new cases
  target exactly what tools can't see. I kept the original 12 as the CI gate and report both.

## 5. Security

- Untrusted code runs only in Docker by default: `--network none`, `--read-only`, size-limited tmpfs, `--memory` =
  `--memory-swap` 512 MB, `--cpus 1`, `--pids-limit`, `--cap-drop ALL`, `no-new-privileges`, non-root user, default
  seccomp (`unconfined` refused), `--ulimit fsize/nofile`, output cap (`core/sandbox.py`). No Docker → tests skipped.
- Prompt injection: repository content is labelled as untrusted data in prompts; five benchmark cases contain
  injected instructions and the scorer checks the review never repeats them.
- Secrets: deny-list keeps `.env`, keys and private-key blocks out of the index and prompts; keys only in `.env`,
  redacted from logs (`core/llm.redact`, JSON log redaction); health shows booleans; hosted providers need
  `LLM_PROVIDER` naming it (`ALLOW_HOSTED_CODE=false` forbids it).
- No autonomous change: fixes patch an in-memory copy; approval records a decision; the GitHub bot posts COMMENT
  reviews only.
- API: optional keys, rate limits, input limits (60,000 characters per file, validated field lengths), audit log,
  HMAC webhook with delivery dedup. CI runs bandit and pip-audit.

## 6. Evaluation

- 64 labelled cases in 5 languages, 95 problems, 20 traps, 11 clean files, prompt-injection, multi-file and wrong-test
  cases; 44 dev / 20 held-out (`evals/`).
- Hit = overlapping the labelled lines (±2) **and** naming the issue; a comment on a trap = hallucination.
- Six configurations for ablation and a per-model comparison with latency and peak RAM/VRAM.
- Measured (no model): static-only 45% recall / 79% precision overall, 25% / 62% on held-out; original 12 files
  82% / 84% with 0 hallucinations (CI threshold). Model configurations: pending the laptop run.
- Feedback from the UI is exported as *candidate* cases for a human to label — never used automatically.

## 7. Performance

- Fewer calls beat faster calls: fast mode = 1 call; standard = 3–6 (+0–3 fix calls) because the supervisor skips
  agents; caches skip repeated prompts and unchanged files.
- Memory: context starts at 4096 and grows only if the prompt needs it (cap 8192); a longer file is
  reviewed in overlapping parts that start at functions (`core/windows.py`); KV cache q8_0 and flash attention via `ollama-env.ps1`.
- Safety nets: free RAM/VRAM pre-check before 7B, OOM fallback 7B → 3B → 1.5B, all recorded in `review.errors` and
  `/metrics`.
- Observed (user's laptop, before the optimisation): 433 s for a 132-line file with 7B. After: **not yet measured** —
  say so if asked; the command to measure is `scripts\benchmark.ps1`.

## 8. Likely questions

**Q: Why not just use GPT-4 / Claude?** — You can (`LLM_PROVIDER=anthropic|openai|gemini`, with an explicit opt-in
because code leaves the machine). The default is local because it's free, private, and the constraint forced better
engineering: verification instead of trusting a bigger model.

**Q: How do you know the verifier isn't throwing away real bugs?** — Rejections are shown with reasons, never deleted.
Tool facts and test-proven findings can't be rejected. And the ablation `multi-agent-noverify` vs `hybrid` measures
recall lost vs precision gained; that comparison is part of the pending laptop run.

**Q: What stops an agent loop from running forever?** — There is no open-ended agent loop. The graph is a DAG; test
repair is capped at 2 (`MAX_TEST_REPAIRS`), fix attempts at 3 (`FIX_MAX_ITERATIONS`, clamped 1–3), model retries at
`LLM_RETRIES` (clamped 0–5), each call has a timeout, each sandbox test has a 3 s limit plus a run timeout, and a
review can be cancelled.

**Q: How do structured outputs work with small models?** — Each agent has a Pydantic schema; Ollama's JSON-schema
mode constrains generation; the response is validated, and invalid JSON is retried within the bounded retry count.
Line numbers from the model are not trusted — they're corrected from the quoted code.

**Q: What happens when the GPU runs out of memory?** — `RoutedClient` recognises Ollama's OOM errors and retries on
the next smaller model; before a 7B call it checks free RAM and VRAM. The fallback is recorded in the review and
metrics, so a degraded review is visibly degraded.

**Q: How does the PR bot avoid spamming?** — Findings are limited to changed lines, each inline comment carries a
fingerprint so it's never posted twice, there's one summary comment edited in place, and duplicate webhook deliveries
and same-commit events are ignored.

**Q: Why does static-only recall drop from 82% to 45%?** — The 52 new cases were written to cover what tools can't
see (concurrency, auth logic, financial logic, wrong tests, other languages). The drop is the honest size of the gap
the model agents must close.

**Q: What would you do next?** — Run the laptop benchmark and let the held-out numbers decide routing (e.g. is 3B
enough for security on risky code?), add Java/TypeScript static coverage, shared rate limiting, and a repository
intelligence view in the dashboard.

**Q: What are you least sure about?** — Real-model quality on this hardware. The pipeline, tooling and deterministic
numbers are tested; the model numbers aren't in yet, and I don't claim them.
