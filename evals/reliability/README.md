# Reliability benchmarks

Plan and targets: [docs/RELIABILITY_PROGRAM.md](../../docs/RELIABILITY_PROGRAM.md). No model is needed for anything here.

| File | Content |
| --- | --- |
| `schema.py` | `Case` (id, suite, language, split, category, family, code, reference, tests, labels, expected, trusted_tests) and the loader |
| `metrics.py` | the metric formulas; each returns numerator and denominator |
| `families_dev.py`, `families_holdout.py` | source of the test-validity cases: documented functions, one defect each, labelled tests |
| `families_holdout2.py` | fresh test-validity holdout (2026-12-12, separate agent); `families_holdout.py` was retired into dev |
| `build_cases.py` | writes `cases/{test_validity,repair}/{dev,holdout}.jsonl` |
| `check_labels.py` | proves the labels by running the tests against the hidden reference and the defective code |
| `score.py` | runs a suite and prints raw counts; `--layer baseline` repeats the v2.1.0 result |
| `repair_defs.py`, `repair_dev.py`, `repair_dev2.py`, `repair_holdout.py` | the repair cases (fix or abstain) with hidden tests; `repair_dev2` and `repair_holdout` were written by separate authors |
| `score_repair.py` | runs the fix path without a model; `--check-labels` proves the labels |
| `orders_review.py` | the `orders.py` review through the real pipeline with a scripted stand-in model |

```
python -m evals.reliability.check_labels
python -m evals.reliability.score --split dev --errors
python -m evals.reliability.score_repair --split dev --errors --diffs
```

Rules: a function family is in one split only. Holdout errors are not listed by the scorer and must not be used to tune
rules. Labels are changed only when `check_labels` or the documentation of the function proves them wrong, and the change
is recorded in `docs/PHASE_LOG.md`. `cases/{detection,clean_code,bad_patches}` are filled in Phases 3 and 4.
