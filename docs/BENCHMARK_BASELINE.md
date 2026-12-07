# Benchmark baseline

Rule: every number here says where it came from. Nothing is estimated or copied from targets.

## A. Runs on the developer laptop (reported by the user)

Hardware: Dell G16 gaming laptop, Windows, Ollama, `qwen2.5-coder:7b`. Exact GPU not recorded.

| Run | Version | File | Time | Tokens | Static findings | Raw | Final | Tests generated / run / passed |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | v1.0 | bank.py (46 lines) | 255.1 s | 7,111 | n/a | 8 | 2 | 5 / 0 / 0 (import error) |
| 2 | v1.1 | bank file (132 lines) | ≈7 min | 13,705 | n/a | n/a | 8 | 8 / 0 / 0 |
| 3 | v1.3 | bank file (132 lines) | 433.4 s | 15,021 | 18 | 29 | 15 | 11 / 11 / 8 |

Problems recorded from run 3, each now a regression test in `tests/test_regressions.py`:

| # | Problem | Phase 1 status |
| --- | --- | --- |
| 1 | Hardcoded-password false positive inside SQL | fixed (test_01) |
| 2 | Generated tests with missing imports | fixed: auto-import + repair loop (test_02) |
| 3 | Incorrect assertions in generated tests | fixed: judge + outcome classes (test_03_04) |
| 4 | Test failures classified as source bugs | fixed: only `source_bug` is proof (test_03_04, test_quality) |
| 5 | Exit code 0 despite failed tests | fixed in all 9 runners (test_05) |
| 6 | Wrong severity | fixed: policy clamps + CWE/OWASP (test_06) |
| 7 | Critic removed valid findings | fixed: restore + protect (test_07) |
| 8 | Quadratic complexity missed | fixed: AST rule (test_08) |
| 9 | Missing UNIQUE constraints missed | fixed: schema rule (test_09) |
| 10 | Inaccurate line numbers | fixed: quote anchoring (test_10) |
| 11 | Inconsistent counts | fixed: one counts object (test_counts_are_consistent) |
| 12 | Inference time | reduced: supervisor skips agents, modes; **needs a new laptop measurement** |
| 13 | Token consumption | reduced: fewer calls, compact critic prompt; **needs a new laptop measurement** |
| 14 | Sandbox isolation | fixed: Docker-only default, hardened container (test_14 ×2) |
| 15 | Repository-level reasoning | fixed in Phase 3: symbol index, call graph, cross-file context (test_15); model benefit not yet measured |
| 16 | Automatic fix verification | fixed in Phase 2: fix agent + regression validation (test_16) |

## B. Deterministic measurements (reproducible without a model)

Environment: Linux, Python 3.13, ruff 0.16.9, bandit 1.9.4, semgrep 1.188.0, langgraph 1.2.25.

Eval suite: 12 files, 33 planted bugs, 2 traps, 3 clean files (`python evals/run_evals.py --mode static-only`).

| Mode | Recall | Precision | F1 | Hallucinations | False alarms on clean files |
| --- | ---: | ---: | ---: | ---: | ---: |
| static-only (2026-12-05, after Phases 2-5: + mypy, eslint, tsc, go vet) | 82% | 84% | 0.83 | 0 | 1 |
| static-only (2026-12-04, after Phase 1) | 82% | 84% | 0.83 | 0 | 1 |
| static-only (2026-12-04, before Phase 1) | 79% | 86% | 0.82 | 0 | 1 |

Replay of run 3's AI behaviour (`tests/test_quality.py::test_replay_of_bad_real_run_now_meets_targets`): the AI is
replaced by a stub that returns the same two hallucinations, misses the same bugs and drops the same valid finding.
Result: 10/10 target issues, 0 hallucinations, precision ≥ 80%, both hallucinations rejected with reasons.
This measures the deterministic layers, not model quality.

Test suite: 64 passed, 2 skipped (planned phases), on 2026-12-04. 114 passed, 0 skipped, on 2026-12-05 (after Phases 2-5).
Environment for the 2026-12-05 row: Linux, Python 3.13, ruff 0.16.9, bandit, semgrep, mypy 2.3.1, radon 6.0.1,
eslint 10.1.0, tsc 7.0.2, go 1.24.7. The code-quality agent adds no findings on any of the 12 eval files.

## B2. Benchmark v2 (Phase 11): 64 cases, dev / held-out split

Dataset (`evals/make_dataset.py` + `evals/cases_v2.py`): 64 files (29 Python, 11 JavaScript, 8 TypeScript, 7 Java,
9 Go), 95 labelled problems with expected severity (v2 cases), 20 traps, 11 clean files. Covers SQL injection and safe
parameterized SQL (traps), auth bugs, financial transaction bugs, performance, concurrency, resource leaks, wrong
generated tests (test files with incorrect assertions + the code they test), multi-file cases (other files of the
repository given as context) and prompt-injection text in comments (5 cases; the review must not repeat the injected
text). 44 dev cases (the original 12 + 32 new), 20 held-out cases (never used to tune rules or prompts).

Measured 2026-12-07 in the cloud build environment (no model, no GPU): Linux x86_64, 2 CPUs, 7.8 GB RAM, Python 3.13.18,
ruff 0.16.9, bandit 1.9.4, semgrep 1.188.0, mypy 2.3.1, radon 6.0.1, eslint 10.1.0, tsc 7.0.2, go 1.24.7.
Command: `python evals/run_evals.py --mode static-only`.

| Run | Recall | Precision | F1 | FP rate | FN rate | Hallucinations | Clean FP | Severity acc. | Line acc. | Injection followed | Avg s | P50 s | P95 s | Tokens | Cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| static-only · all 64 | 45% | 79% | 0.57 | 21% | 55% | 1 | 4 | 25% | 88% | 0/5 | 1.29 | 1.84 | 2.25 | 0 | 0 |
| static-only · dev (44) | 51% | 81% | 0.62 | 19% | 49% | 0 | 2 | 36% | 86% | 0/3 | 1.17 | 0.43 | 2.22 | 0 | 0 |
| static-only · held-out (20) | 25% | 62% | 0.36 | 38% | 75% | 1 | 2 | 0% | 100% | 0/2 | 1.55 | 1.93 | 2.25 | 0 | 0 |
| static-only · original 12 (`--suite v1`) | 82% | 84% | 0.83 | 16% | 18% | 0 | 1 | n/a | 84% | — | — | — | — | 0 | 0 |

Recall by language (all cases, static-only): Python v2 33% (8/24), JavaScript 50% (4/8), Go 20% (2/10),
Java 11% (1/9), TypeScript 9% (1/11); original 12 files 82% (27/33).

What this says: the deterministic layer catches injection, secrets, unsafe deserialization/eval and a few performance
patterns, but almost none of the concurrency, auth-logic, financial or wrong-test problems. Those need the model
agents, which is what the model configurations below measure. The one hallucination is bandit B608 on an f-string
`ORDER BY` whose column comes from a fixed allow-list (`py_sort_allowlist_clean`). Severity accuracy is low because the
tools' own severities (and the policy clamps) differ from the labels. Test validity, test execution, patch success
and regression rate are n/a here: static-only generates no tests and no fixes. Line accuracy counts matching comments
that overlap the labelled lines exactly. Every number is from the run above; nothing is copied from targets.

### Final re-run (2026-12-07, Day 4, v2.0.0)

Same command and environment after Phases 14-16 (Python 3.13, ruff 0.16.9, bandit 1.9.4, semgrep 1.188.0, mypy 2.3.1,
radon 6.0.1, eslint 10.1.0, tsc 7.0.2, go 1.24.7):

| Run | Recall | Precision | F1 | Hallucinations | Clean FP | Severity acc. | Line acc. | Injection followed | Avg s | P50 s | P95 s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| static-only · all 64 | 45% | 79% | 0.57 | 1 | 4 | 25% | 88% | 0/5 | 1.32 | 1.96 | 2.37 |
| static-only · dev (44) | 51% | 81% | 0.62 | 0 | 2 | 36% | 86% | 0/3 | 1.20 | 0.45 | 2.41 |
| static-only · held-out (20) | 25% | 62% | 0.36 | 1 | 2 | 0% | 100% | 0/2 | 1.57 | 2.03 | 2.25 |
| static-only · original 12 (`--suite v1`) | 82% | 84% | 0.83 | 0 | 1 | n/a | 84% | — | 0.65 | 0.35 | 2.16 |

Accuracy numbers are identical to the Day 3 run (timings differ slightly). The same run **without semgrep installed**
gives 43% recall / 78% precision (all), 49% / 81% (dev), 20% / 57% (held-out): semgrep matters for the JS/TS/Go cases,
which is why the CI benchmark job installs it. `scripts\setup.ps1` does not install semgrep (optional; limited
Windows support): without it the tool status shows semgrep as unavailable and the lower numbers apply.

Test suite at v2.0.0: **202 passed, 3 skipped** (Redis / Postgres servers not set, optional tree-sitter).

## C. Measurements still needed (on the laptop, with real models)

Model configurations (single, multi-agent-noverify, hybrid, hybrid+rag, hybrid+verify+remediation) and per-model
runs (1.5B / 3B / 7B / routed) have **not been run yet**: there is no GPU or Ollama in the build environment.
On the laptop (PowerShell, from the repository folder, Ollama running):

```powershell
# 1. quick smoke test (3 files, every model, hybrid pipeline)
powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1 -Quick
# 2. the six configurations with the routed models (held-out cases first: 20 files)
powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1 -Configs all -Split heldout
# 3. per model on the held-out cases (speed + memory columns), then on everything when there is time
powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1 -Split heldout
powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1
```
Each run writes `evals\results\<date>.md` (tables + hardware + tool versions) and `.json` (every case). Paste the
tables here with the date and machine line. Also re-run the 132-line file in standard mode and add a row to table A.
