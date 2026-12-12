# Reliability program — status and handoff

Plan: [RELIABILITY_PROGRAM.md](RELIABILITY_PROGRAM.md). Each session reads this file first and updates it last.

| Phase | Status | Session | Commit |
| --- | --- | --- | --- |
| 0 Baseline and backup | done (session 1 committed it but did not update this file) | 1 | `e4ef948`, `1de3ec9` |
| 1 Test Writer | built and measured; old holdout retired, **fresh holdout: trusted set 40/45 (88.9%), target 98% missed**; model part waits for the laptop | 1, 2, 4* | `1769a4c`, `b94cc2b`, `df791d0`, `6cf217f` |
| 2 Fix Agent | built and measured; **90% not met without a model (holdout 30/46)**; model part waits for the laptop | 2 | `b94cc2b` |
| 3 Independent Verifier | not started | — | — |
| 4 Integration and security | not started | — | — |
| 5 Performance | not started | — | — |
| 6 Independent audit | not started | — | — |

Program start checkpoint: commit `84a18bd` (tag `v2.1.0`), 236 tests passing. Session 2: 242 → 416 passed, 3 skipped, 0 failed.
Run of 2026-12-12 (*the Saturday slot fired with the stored **Session 1** prompt; session 3 never ran*): 416 → 429 passed, 3 skipped, 0 failed.

## Acceptance metrics

| Metric | Baseline | Current | Target | Where measured |
| --- | --- | --- | --- | --- |
| Verified fix success | 1/3 (one laptop review) | code-written repairs only: holdout 30/46 (65.2%), dev 73/94 (77.7%). With the fix model: **not yet measured** | ≥ 90% | `repair` suite; laptop for the model |
| Generated test validity | 7/8 (one laptop review) | **not yet measured** (needs tests written by Qwen) | ≥ 98% | laptop |
| Critical recall | unknown | not yet measured | ≥ 95% | Phase 4 |
| False-positive rate | unknown | not yet measured | ≤ 5% | Phase 4 |
| Regressions (acceptance suite) | not established | not yet measured (suite is built in Phase 4) | 0 | Phase 4 |
| Incorrect critical security approvals | not established | not yet measured (`bad_patches` suite, Phase 3). Known so far: 1 credential patch on a should-abstain case | 0 | Phase 3 |
| Small-file median latency | 124.1 s (one laptop review) | not yet measured | ≤ 45 s | laptop |
| Expenditure | $0 | $0 | $0 | |

These are the developer's own measurements, not independent verification.

## Phase 1: deterministic test layer (no model, judge off)

Benchmark `test_validity`: 243 cases, 246 labelled tests, 9 languages. `evals/results/reliability-baseline.json` and
`reliability-phase1.json`; repeat with `python -m evals.reliability.score [--layer baseline]`.

| Metric | v2.1.0, all | now, all | now, dev | now, holdout |
| --- | ---: | ---: | ---: | ---: |
| Right class (8 classes) | 112/246 (45.5%) | 185/246 (75.2%) | 123/147 (83.7%) | 62/99 (62.6%) |
| Invalid tests recognised | 38/125 (30.4%) | 94/125 (75.2%) | 64/77 (83.1%) | 30/48 (62.5%) |
| Invalid or ambiguous test used as proof of a bug | 5/131 (3.8%) | **0/131** | 0/81 | 0/50 |
| `source_bug` verdicts that are right | 2/7 (28.6%) | 13/13 | 11/11 | 2/2 |
| Valid tests among those trusted (passed / source_bug) | 74/99 (74.7%) | 86/88 (97.7%) | 55/55 | 31/33 (93.9%) |
| Valid tests thrown away | 3/115 (2.6%) | 1/115 (0.9%) | 0/66 | 1/49 |
| Real defects proven without the judge | 2/42 (4.8%) | 13/42 (31.0%) | 11/22 | 2/20 |

### Run of 2026-12-12: old holdout retired, fresh holdout

`families_holdout.py` had been scored repeatedly, so it now belongs to the dev split (dev = 246 tests). A separate agent that
did not see the validator wrote `families_holdout2.py` (20 families, 139 cases, 141 tests, 9 languages; `check_labels`: 0
problems). The session-2 validator was scored on it once before any change, then once after the four fixes of `6cf217f`
(found on dev only). Results: `evals/results/reliability-phase1-fresh-holdout-{before,after}.json`.

| Metric | dev before | dev after | fresh holdout before | fresh holdout after |
| --- | ---: | ---: | ---: | ---: |
| Right class (8 classes) | 185/246 | 187/246 | 75/141 | 76/141 |
| Invalid tests recognised | 94/125 | 97/125 | 31/70 | 32/70 |
| Invalid or ambiguous test used as proof of a bug | 0/131 | 0/131 | **1/83** | **1/83** |
| `source_bug` verdicts that are right | 13/13 | 13/13 | 2/3 | 2/3 |
| Valid tests among those trusted (passed / source_bug) | 86/88 (97.7%) | 86/87 (98.9%) | 40/46 (87.0%) | **40/45 (88.9%)** |
| Valid tests thrown away | 1/115 | 0/115 | 2/58 | 2/58 |
| Real defects proven without the judge | 13/42 | 13/42 | 2/19 | 2/19 |

Reading: the deterministic layer is safe on dev but generalises weakly. On unseen functions it recognises less than half the
invalid tests (most go to `inconclusive` for the judge, which is safe), and one ambiguous test was used as proof of a bug.
Holdout kinds with the most misses (totals only, no case read): contradicts_example 3/9, wrong_return 3/10, wrong_type 1/6,
guessed_value 0/6, wrong_boundary 0/3, undocumented 3/13 (1 used as proof). The fresh holdout has now been scored twice.

What is left are wrong or right *values* (for example a guessed 10% of 99). Deciding them needs arithmetic about the
meaning of the function, so they stay `inconclusive` for the model judge and are never used as proof.

## Phase 2: fix path without a model

Benchmark `repair`: 219 cases (150 dev, 69 holdout; 140 fix, 79 should-abstain). A fix counts when the pipeline says
`verified` AND hidden tests pass. `evals/results/reliability-phase2.json`; repeat with `python -m evals.reliability.score_repair`.

| Metric | dev | holdout, first run | holdout, now |
| --- | ---: | ---: | ---: |
| Verified fix success (abstaining on an eligible case is a failure) | 73/94 (77.7%) | 24/46 (52.2%) | **30/46 (65.2%)** |
| Correct abstention (reported separately) | 56/56 | 18/23 (78.3%) | 18/23 (78.3%) |
| Called verified but wrong | 0/73 | 4/28 (14.3%) | **3/33 (9.1%)** |
| Patch written on a should-abstain case | 0/56 | 4/23 (17.4%) | 2/23 (8.7%) |
| Eligible cases left to the fix model | 17/94 | 11/46 | 10/46 |

Fixed, all cases, by pattern: credentials 18/18, unused import 11/12, resource 12/14, SQL 20/26, division 15/23, sort
10/16, boundary 13/24, other 4/7. The dev numbers are optimistic because the rules were written against them.

How the holdout was kept honest: both the holdout (69) and the second development set (94, `repair_dev2.py`) were written by
separate agents that did not see the repair code. The first holdout run was far below dev (52% vs 100%), so the rules were
generalised on the new development set. Nobody has read the holdout cases; only totals per pattern were looked at. It has
been scored three times (the last two runs with the same result), so it is no longer a fresh sample.

Mandatory cases (tests in `tests/test_repairs.py` and `test_mandatory_repair_cases_hold`): `average_order` with a documented
empty result is fixed and the non-empty result is unchanged, without one it abstains; `find_order` binds the value and was
run against in-memory sqlite including an injection string; the API key leaves no value and no fallback; `top_customers` is
descending and respects n. All pass.

`orders.py` through the real pipeline with the scripted stand-in model: tests classified 8/8 (as before), fixes 3 verified,
1 abstention (average_order documents nothing for an empty list), 0 failed; at v2.1.0 3 of 6 were verified, including a guessed
`else 0`. This says nothing about a real model.

## Known defects

0. **Fresh test-validity holdout (run of 2026-12-12):** 1 ambiguous test used as proof of a bug (1/83), 5 invalid tests trusted
   (40/45), 2 valid tests thrown away (2/58). Not inspected, to keep the holdout closed.
0. Label disagreement: `tv-python-shipping_cost-06` (`shipping_cost(500)` expecting ValueError) is labelled ambiguous; the
   validator now calls it invalid because the documentation prices every weight above 2 kg. Label not changed; owner decides.
1. **3 wrong patches called verified on the holdout** (one boundary fix whose hidden tests fail, one unused import and one
   credential on should-abstain cases). Not inspected, to keep the holdout closed. Human approval is still required, but the
   target is 0.
2. Two tests of the holdout are trusted although they are not valid (31/33).
3. SQL repairs abstain when the database driver cannot be seen in the file or the repository (3 dev cases labelled "fix").
4. Code-written repairs exist for Python, plus credentials in Node files. Other languages depend on the fix model.
5. No Docker here: the new `-e NAME=value` variables of the sandbox were only run in local mode.

## Handoff notes from the run of 2026-12-12 (Phase 1 continued)

- The scheduled task fired on **Saturday** with the stored **Session 1** prompt (Phases 0–1). No session 3 commits exist:
  Phases 3 (Verifier) and 4 (integration and security) are **not started**, `scripts\reliability.ps1` does not exist, and the
  audit is due Sunday. The owner should check which prompt the remaining scheduled runs carry.
- Done: local sandbox mode gives generated tests a private HOME (`df61c65`); old test-validity holdout retired, fresh holdout
  added and scored before/after (`df791d0`); four validator causes fixed with tests (`6cf217f`). Repair suite unchanged.
- Next for Phase 1 (if continued): the fresh holdout's weak kinds are value contradictions in other languages (wrong_return,
  contradicts_example, wrong_type). Work from dev cases of those kinds; retire `families_holdout2` before tuning on it.
- The next session should start with Phase 3 per the plan, using the notes below.

## Handoff notes for session 3 (Phases 3 and 4)

- Before the first commit set `git config user.name "Vishnu Dukanam"` and `user.email "vishnuduknam@gmail.com"`. Session 2 forgot
  this: commits `1769a4c` to `4678edc` carry the author "Claude". They were not rewritten, because that needs a force push;
  the owner decides.
- **First:** retire the repair holdout: move `repair_holdout.py` into the dev split, read its 3 wrongly verified and 5
  not-abstained cases, fix the causes, then have a separate agent write a fresh holdout. Do the same for `families_holdout.py`
  if its rules are changed again. Report the old and new numbers side by side.
- The Verifier must not trust `Fix.verified_by`: in `fixes.validate` a silent static rule is enough for "verified". Re-check
  by behaviour (defect reproducible before, gone after) and repeat the abstention checks of `core/repairs.py` independently.
- `core/patchrules.py` already rejects suppression, deleted code, kept or encoded secrets, broad except, changed
  interfaces, skipped tests and new dependencies. Use it as the starting point of the `bad_patches` suite (≥ 50).
- `core/contracts.py` gives signatures, documented exceptions, examples and special cases; `contracts.decide` can generate
  behaviour probes from the documentation.
- Laptop script `scripts\reliability.ps1` does not exist yet. It must run the Qwen test writer on documented functions
  (test validity) and the `repair` cases with the fix model.
- Run `python evals/run_evals.py --mode static-only` before pushing a change to `core/static.py`. In this session a
  false-positive fix silenced a real Go injection; the old benchmark caught it, the unit tests did not.
