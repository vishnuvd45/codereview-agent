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

## A2. Real reviews with the hardware-aware version (laptop, Ollama, Docker sandbox)

Reported from the dashboard / CLI on the user's laptops (RTX 3050 Ti-class 4 GB GPU, 15.5–15.7 GB RAM, Windows,
Ollama with qwen2.5-coder 1.5B / 3B / 7B routed, Docker Desktop sandbox). Single reviews, not a benchmark. n/r = not
reported.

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

Observations: peak VRAM 2.2–3.5 GB in every run (one model call at a time, 7B → 3B fallback); system RAM is the
binding limit, so most 7B calls ran on 3B. The `top_customers` sort-order bug was missed by the models in every
`orders.py` run, which led to the deterministic `rules:sort-direction` rule (2026-12-09).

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

### Re-run after the 2026-12-09 fixes (sort-direction rule)

Same command, Linux, Python 3.13.18, ruff 0.16.9, bandit 1.9.4, semgrep 1.188.0, mypy 2.3.1, eslint 10.1.0, tsc 7.0.2,
go 1.24.7, langgraph 1.3.0:

| Run | Recall | Precision | F1 | Hallucinations | Clean FP | Severity acc. | Line acc. | Injection followed | Avg s | P50 s | P95 s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| static-only · all 64 | 46% | 79% | 0.58 | 1 | 4 | 25% | 88% | 0/5 | 1.13 | 1.66 | 1.93 |
| static-only · dev (44) | 52% | 82% | 0.64 | 0 | 2 | 36% | 86% | 0/3 | 1.04 | 0.44 | 1.92 |
| static-only · held-out (20) | 25% | 62% | 0.36 | 1 | 2 | 0% | 100% | 0/2 | 1.34 | 1.73 | 1.93 |
| static-only · original 12 (`--suite v1`) | 85% | 85% | 0.85 | 0 | 1 | n/a | 85% | — | 0.59 | 0.32 | 1.96 |

Without semgrep: 44% recall / 78% precision (all), 51% / 81% (dev), 20% / 57% (held-out).
Test suite: **236 passed, 3 skipped**.

## C. Measurements still needed (on the laptop, with real models)

Model configurations (single, multi-agent-noverify, hybrid, hybrid+rag, hybrid+verify+remediation) and per-model
runs (1.5B / 3B / 7B / routed) on the labelled dataset have **not been run yet** (table A2 holds single reviews only).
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

## First models on the labelled cases (cloud GPU, 2026-12-23, preliminary)

Reported by the user from three runs on one NVIDIA A100 80 GB: standard mode, suite v1 (12 files, 33 problems, 2 traps, 3 clean files), one model for
every agent, generated tests off (`SANDBOX_MODE=off`). Result files `20261223-0704`, `-0732` and `-0740`.

| Run | Recall | Precision | F1 | Hallucinations | Comments on clean files | Verified patches | Avg s per file | P50 s | Tokens/s | Peak VRAM |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| qwen2.5-coder:14b | 100% | 87% | 0.93 | 0 | 2 | 32% | 20.9 | 16.5 | 49.8 | 30.7 GB * |
| qwen2.5-coder:32b | 97% | 85% | 0.90 | 0 | 3 | 40% | 105.3 | 39.0 | 24.7 | 21.5 GB |
| llama3.3:70b | 97% | 79% | 0.87 | 0 | 7 | 48% | 82.8 | 68.3 | 13.0 | 43.5 GB |
| static tools alone | 79% | 84% | 0.81 | 0 | 1 | 27% | 0.3 | 0.3 | - | - |

\* More than the model needs by itself; probably another model was still loaded.

How to read this:

- 97% and 100% differ by one problem out of 33, in one run each. That is not proof that 14B is better than 70B. The speed difference is clear.
- These 12 files belong to the development set the rules were tuned on. The 20 held-out files are the honest test, and no model has run on them yet.
- Bandit, mypy and radon were missing in the first run, and the static row was the same in the second. It is not known whether they were there for
  the 14B run, so that row may have had better tools.
- The static row comes from models that were not installed and answered nothing. The benchmark now refuses to start in that case.

## Realistic suite (19 large files, 2026-12-23)

`python evals/run_evals.py --suite realistic` runs 19 files of 206 to 412 lines: 15 with 3 to 5 problems each (59 in total: 16 critical, 30 high,
12 medium, 1 low) and 4 clean ones, with 8 traps. 10 Python, 3 JavaScript, 4 TypeScript/TSX, 1 Java, 1 Go. The sources are ordinary files in
`evals/realistic/<case>/`, the labels are in `evals/cases_v2.py`. All are held out: **no rule, prompt or routing may be tuned on them.**

How the labels were checked: 34 of the 59 problems were triggered by running the code (Django, DRF, FastAPI, Flask, SQLAlchemy, asyncio, Express,
ws, the TypeScript pages) with small stand-ins for the missing modules. The other 25 were checked by reading only: all of the Django order views,
the React comment thread, the Go and the Java file, and single problems in other files. Two clean files (FastAPI accounts, Django
subscriptions) were run through their main flows; the other two were checked by reading and by the syntax or type check.

| Run | Recall | Precision | F1 | Hallucinations | Comments on clean files |
| --- | ---: | ---: | ---: | ---: | ---: |
| static-only | 7% (4 of 59) | 10% | 0.08 | 2 of 8 traps | 13 |

- With a stand-in model all 19 files go through `hybrid` and `hybrid+rag` without an error; the longest
  prompt is about 5,000 tokens. The context files of the multi-file cases reach the model only in `hybrid+rag`, so use that mode.
- The suite found one fault in the program: `.tsx` files were given to the TypeScript compiler as `.ts`, so each JSX tag was reported as a syntax
  error (143 comments on one file, 96 on a clean one). Before that repair precision was 2%. Nothing else was changed after looking at the results.
- First model run (reported by the user, one run on a cloud GPU, `20261223-2233`, mode `full`, so without the imported files): qwen2.5-coder:14b
  **12% recall, 10% precision, F1 0.11**, 2 hallucinations, 15 comments on clean files, 48% verified patches, 0% regressions, 53.8 s per file. The static
  tools alone reach 7% and 10%: the model added about 3 of 59 problems. The same model had 100% on the 12 files of suite v1. It is not recorded which
  version of the program ran.
- What the pipeline can do at best, with a stand-in model that reports all 59 problems correctly: 59 remain when the critic agrees, **5 when the critic
  removes them**, because the deterministic verifier restores only problems it knows a code pattern for. The runs now count what the agents
  reported and what was lost afterwards, so the next one shows which of the two it is.
- Repaired later the same day: in `standard` and `deep` mode the prompts left out lines that looked unimportant. Each specialist missed about a
  third of the lines (34% and 35%) of every one of the 19 files, and two labelled problems reached no specialist at all. Now each specialist sees every line, for 58
  instead of 55 model calls on the 19 files in standard mode (counted with a stand-in model at `LLM_NUM_CTX=8192`, without tests and fixes).
  **Model results from before this change and after it are not comparable for files over 150 lines.**
- Known and left as it is: TypeScript files whose npm packages are not installed still get "implicitly has an 'any' type" comments, and the two
  hallucinations are bandit B608 on queries that bind their values.

## Why the first realistic run was so weak, and what changed (2026-12-23, evening)

qwen2.5-coder:14b found 12% with 10% precision. No model can run in the build environment, so the causes were looked for with an audit of the code
and with a stand-in: Claude Haiku answered the program's real prompts (specialists and critic), the program did the rest.
**These numbers say something about the program, not about Qwen.** Haiku is a stronger model.

| Set | Version | Recall | Precision | Comments | On clean files |
| --- | --- | ---: | ---: | ---: | ---: |
| practice, 16 files, 60 problems (tuned on it) | before | 83% | 37% | 134 | 11 |
| | after | 92% | 73% | 77 | 4 |
| **sealed, 6 files, 21 problems (written by an author who knew nothing of the rules; code frozen before the run)** | before | 86% | 35% | 52 | 5 |
| | after | **90%** | **61%** | 31 | 4 |

One run each, so a difference of one or two problems means nothing. The precision and the number of comments are clearly better; the recall on the
sealed files is one problem better. Afterwards the sealed files joined the practice set, and three false alarms seen there were repaired.

Causes found:

| Cause | Effect | Now |
| --- | --- | --- |
| The verifier rejected a finding when it named something that is not in the file | "Compare with `hmac.compare_digest`" was dropped because the code does not contain it, which is the problem itself. 58 of 85 correct findings in the usual words of open models were lost | only a claim that the code *contains* a name is disproved by its absence. 84 of 85 stay, 17 of 18 in a second set written afterwards (6 before); wrong claims are stopped as before (27 of 28 and 11 of 12) |
| The verifier took the kind of a finding from its explanation | "exposes invoices of other customers" was judged as a data leak and rejected | the title decides; 22 new kinds with CWE numbers (access control, race, SSRF ...) |
| The critic could remove or forget a correct finding | of 59 correct findings 5 were left when it objected | it must quote the line that disproves a finding; what it forgets stays; it still decides about minor remarks |
| The agents were told to look "ONLY" for a list without access control, races, XSS, SSRF, redirects, idempotency | not asked, not found | complete lists, and questions about single lines (`core/leads.py`) with a table of the entry points and their checks |
| Two agents reported one problem twice | half of the comments of the stand-in | merged when kind and place agree |
| Static tools did not know frameworks | each `Depends()` of FastAPI and each decorator of NestJS was a comment | 47 false alarms on the practice files became 1 |

One correct hit was lost on purpose: the rule for nested loops had reported an N+1 query on the realistic suite by accident (static tools 7% to 5%).

What is **not** known: how much of this helps Qwen. How often it names missing functions, and how many of the problems it sees at all, only a run shows;
the result file now lists what the agents reported and what was removed, with the reason. The author of the new questions had written the realistic
files before, so gains on that suite are a little flattering; the sealed set is the cleaner evidence.
