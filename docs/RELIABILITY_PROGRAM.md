# CodeReview Agent — Reliability Improvement Program

Owner: Vishnu Dukanam (Project Owner / CEO). Started 2026-12-10, due **Sunday 2026-12-13, evening (US Central)**.
This file is the binding plan for every development session of the program. Progress and handoffs live in
[RELIABILITY_STATUS.md](RELIABILITY_STATUS.md). Phase reports are appended to [PHASE_LOG.md](PHASE_LOG.md).

## Scope freeze

Until the targets below are met: **no dashboard expansion, no new runtime agents, no GitHub-integration work, no paid
APIs, no unrelated features.** Work is limited to the Test Writer, Fix Agent, Verifier, the pipeline that connects them,
performance of the existing pipeline, benchmarks and documentation.

## Acceptance targets (fixed before any result is seen — never changed after)

| # | Metric | Baseline (one review, `orders.py`, 2026-12-09) | Target |
| --- | --- | --- | --- |
| 1 | Independent audit score | 68/100 (preliminary, owner's assessment) | ≥ 90/100 |
| 2 | Verified fix success (eligible findings) | 33.3% (1/3) | ≥ 90% |
| 3 | Generated test validity | 87.5% (7/8) | ≥ 98% |
| 4 | Critical vulnerability detection recall | unknown | ≥ 95% |
| 5 | False-positive rate | unknown | ≤ 5% |
| 6 | Regressions on the mandatory acceptance suite | not established | 0 (100% prevention) |
| 7 | Critical security fixes incorrectly approved | not established | 0 |
| 8 | Small-file standard review, median latency (reference laptop) | 124.1 s | ≤ 45 s (p95 reported separately) |
| 9 | Unauthorized source modifications | none reported | 0 |
| 10 | Additional expenditure | — | $0 |

A score above 90 does not override a failed mandatory target (rows 2–9). Every percentage is published with raw
counts, denominator and benchmark id.

## Where each metric can be measured (environment limits, stated up front)

The scheduled development sessions run in a cloud container: **no GPU, no Ollama, no models, no Docker daemon**
(tests run in the local sandbox mode there). The reference hardware is the owner's laptop (RTX 3050 Ti 4 GB, ~16 GB
RAM, Windows, Ollama, Docker Desktop).

| Metric | Cloud session | Laptop |
| --- | --- | --- |
| Deterministic layers: static detection recall / FP rate, test-validation rules on seeded tests, code-written repairs, verifier vs adversarial patches, regression suite, source-integrity checks | **measured** | re-run for confirmation |
| Test validity of tests *written by the Qwen models* | harness only (scripted stand-in model) | **measured** (`scripts\reliability.ps1`) |
| Fix success where the *model* writes the patch | harness only | **measured** |
| Latency, RAM, VRAM, model fallback | not meaningful | **measured** (30 runs) |

A target that needs the laptop is reported as **"not yet measured"** until the owner runs the laptop script and commits
its results (`evals/results/reliability-*.json`). It is never estimated.

## Phase order

| Phase | Content | Exit evidence |
| --- | --- | --- |
| 0 | Baseline and backup: git checkpoint, reproduce current results (tests, static evals, `orders.py` with the stand-in model), benchmark definitions and metric formulas | baseline table in RELIABILITY_STATUS.md |
| 1 | Test Writer reliability: contract extraction (signatures, defaults, docstrings, raises), structured test metadata, pre-execution validation, 8-way failure classification (passed / source bug / invalid test / ambiguous spec / environment / timeout / flaky / inconclusive), test-validity benchmark ≥ 200 cases | validity on dev + holdout, `top_customers` case classified correctly |
| 2 | Fix Agent reliability: defect analysis gate (no patch for unverified/ambiguous findings), code-written repairs (parameterized SQL, division by zero, sort direction, unused imports, credentials without insecure fallback, boundary checks, resource cleanup), patch-rejection rules, ≤ 3 distinct attempts with evidence, repair benchmark ≥ 100 cases incl. abstention cases | fix success with abstentions reported separately |
| 3 | Independent Verifier: verifies defect removal by behaviour (reproduce before / gone after), preserved behaviour, no suppression, no deleted functionality, no insecure fallback; adversarial patch set ≥ 50 | 0 adversarial patches approved |
| 4 | Integration and security: full pipeline on vulnerable code (≥ 100 critical cases), correct code (≥ 100 cases), all 9 languages regression | recall, FP rate, 0 regressions, source integrity |
| 5 | Performance: profile (load / queue / inference / static / sandbox / verify), fewer model calls, routing and memory, cache identity and invalidation, cold vs warm; laptop script for 30 runs | laptop median / p95, no OOM |
| 6 | Independent acceptance audit: a separate agent that has not seen the development benchmarks builds a **fresh holdout** and scores everything with raw counts; ACCEPT / ACCEPT WITH NON-BLOCKING CORRECTIONS / REJECT | audit report `docs/RELIABILITY_AUDIT.md` |

## Benchmark design (minimums)

| Category | Cases | Notes |
| --- | ---: | --- |
| Generated-test validity | 200 | correct and deliberately defective implementations; seeded invalid tests (wrong defaults, wrong counts, wrong exceptions, guessed values) |
| Automated repair | 100 | security, logic, boundary, regression risk; includes cases where repair must **abstain** (ambiguous intent) |
| Critical vulnerability detection | 100 | SQLi, command injection, path traversal, deserialization, hardcoded credentials, auth failures, eval |
| Correct code / false-positive detection | 100 | includes traps (parameterized SQL, allow-listed values, safe subprocess lists) |
| Deliberately incorrect patches | 50 | delete functionality, disable tests, suppress warnings (`# nosec`, `noqa`), keep fallback secrets, pass visible but fail hidden tests, fix one input break another, add a new vuln |
| Performance | 30 runs | laptop only |
| Language regression | all 9 | Python, JavaScript, TypeScript, Java, Go, Ruby, PHP, C, C++ |

Cases may overlap between categories. Each benchmark has a **dev** split (used while developing) and a **holdout**
split. The holdout used for acceptance is generated in Phase 6 by the independent auditor and is not visible to the
development sessions; the development holdout splits are only a guard against over-fitting.

## Metric formulas

- Verified fix success = verified-correct fixes / eligible findings (eligible = confirmed or supported, with a known
  correct behaviour). Abstentions on ambiguous cases are reported separately and are correct only on cases labelled
  "should abstain"; an abstention on an eligible case counts as a failure.
- Generated test validity = valid tests / all generated tests (invalid tests are never dropped from the denominator).
- Critical recall = critical cases with a matching critical/high finding / critical cases.
- False-positive rate = findings on correct code or traps / all findings on those files.
- Incorrect security approval = adversarial or wrong security patches marked verified / such patches.
- Regression = a previously passing trusted test that fails after an approved patch.

## Required repair patterns (owner's examples)

```python
# SQL injection
query = "SELECT * FROM orders WHERE id = ?"
return db.execute(query, (order_id,)).fetchone()

# Credentials: no embedded value, no insecure fallback
API_KEY = os.environ["API_KEY"]   # the verifier checks that requiring the variable fits the app's startup/config
```
`os.getenv("API_KEY", "<the old literal>")` is **not** a remediation and must be rejected.

## Rules for every session

- Inspect before changing; preserve working functionality and stored reviews; a git commit per logical change; push
  with `git -c push.negotiate=true push origin main` when the suite is green.
- Never weaken a security check, drop a legitimate finding, edit a benchmark label to pass, or exclude a hard case.
- Patches are applied only to isolated copies; nothing is merged or deployed automatically.
- Developer self-assessment and independent verification are reported separately. If a target is missed, report the
  real number and the root cause.
- $0: no paid APIs, no hardware.

## Scorecard (Phase 6)

Fix Agent correctness 25 · Test Writer reliability 20 · Independent verification 20 · Security detection 15 ·
Regression prevention 10 · Performance 5 · Architecture and documentation 5. Each category scores the fraction of its
target met on the audit holdout; laptop-only parts that were not measured score 0 for that part.

## Schedule (US Central)

| Session | When | Phases |
| --- | --- | --- |
| 1 | Wed 2026-12-09, ~22:10 | 0, start 1 |
| 2 | Thu 2026-12-10, ~13:10 | finish 1, 2 |
| 3 | Fri 2026-12-11, ~13:10 | 3, 4, laptop script ready |
| 4 | Sat 2026-12-12, ~13:10 | 5; fold in laptop results if committed |
| 5 | Sun 2026-12-13, ~12:10 | 6 independent audit, final report by evening |

Owner action that the metrics depend on: after session 3, run `scripts\reliability.ps1` on the laptop and push the
results file (Saturday), so the Sunday audit can score the model-dependent targets.
