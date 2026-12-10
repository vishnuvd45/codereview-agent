# Reliability benchmarks

Plan and targets: [docs/RELIABILITY_PROGRAM.md](../../docs/RELIABILITY_PROGRAM.md). No model is needed for anything here.

| File | Content |
| --- | --- |
| `schema.py` | `Case` (id, suite, language, split, category, family, code, reference, tests, labels, expected, trusted_tests) and the loader |
| `metrics.py` | the metric formulas; each returns numerator and denominator |
| `families_dev.py`, `families_holdout.py` | source of the test-validity cases: documented functions, one defect each, labelled tests |
| `build_cases.py` | writes `cases/test_validity/{dev,holdout}.jsonl` from the families |
| `check_labels.py` | proves the labels by running the tests against the hidden reference and the defective code |
| `score.py` | runs a suite and prints raw counts; `--layer baseline` repeats the v2.1.0 result |
| `orders_review.py` | the `orders.py` review through the real pipeline with a scripted stand-in model |

```
python -m evals.reliability.check_labels
python -m evals.reliability.score --split dev --errors
```

Rules: a function family is in one split only. Holdout errors are not listed by the scorer and must not be used to tune
rules. Labels are changed only when `check_labels` or the documentation of the function proves them wrong, and the change
is recorded in `docs/PHASE_LOG.md`. `cases/{repair,detection,clean_code,bad_patches}` are filled in Phases 2 to 4.
