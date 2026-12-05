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

## C. Measurements still needed (on the laptop, with a real model)

```bash
python evals/run_evals.py --compare
```
Record: recall, precision, F1, hallucinations, average seconds per file, tokens; for each mode (fast/standard/deep).
Also re-run the 132-line file in standard mode and fill in a new row in table A.
