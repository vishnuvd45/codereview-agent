# Feedback (Phase 12)

Human feedback is **evaluation data**. It is stored with the review, counted in metrics, and can be exported as
candidate benchmark cases. It never changes prompts, rules, routing or models automatically (there is no code path
that reads feedback during a review; `tests/test_feedback.py::test_feedback_does_not_change_the_next_review`).

## Kinds

| Verdict | Where | Meaning | Export |
| --- | --- | --- | --- |
| `accept` | finding ("Correct") | the finding is right | labelled problem, finding's severity |
| `false_positive` | finding | the code is fine here | trap |
| `reject` | finding ("Not useful") | right or wrong, not worth a comment | trap |
| `severity_change` | finding (severity menu) | right problem, wrong severity | labelled problem with the new severity |
| `missed_vulnerability` | "Report missed problem" form | the review did not find this | labelled problem at the given lines |

Each finding verdict keeps a JSON snapshot of the finding (line, severity, title, message, agent, rule), so exports
still work after a re-run. Several verdicts on one finding: the newest wins, and the exported case lists it under
`conflicts` for the labeller.

## API

```
POST /api/reviews/{id}/findings/{finding_id}/feedback   {"verdict": "accept|reject|false_positive|severity_change", "severity": "", "note": ""}
POST /api/reviews/{id}/feedback/missed                  {"line": 12, "end_line": 14, "title": "...", "severity": "high", "category": "security", "note": ""}
GET  /api/reviews/{id}/feedback                         feedback of one review (newest first)
GET  /api/feedback?limit=500                            all feedback
GET  /api/feedback/export[?review_id=...]               candidate eval cases (JSON), audited
```
All are covered by API keys / rate limits like the other `/api` routes and written to the audit log.

## From feedback to benchmark cases

```powershell
python -m evals.feedback_export                      # all reviews with feedback -> evals\candidates\*.json
python evals\run_evals.py --dataset evals\candidates --mode static-only   # score them
```
Candidates have `split: "candidate"` and `needs_human_review: true`. Before a candidate joins the benchmark a person
checks the lines, writes good `keywords` (the exporter only suggests words from the title), confirms the severity,
chooses `dev` or `heldout`, and copies it into `evals/cases_v2.py`. Code from private repositories should not be
committed into the public benchmark; rewrite it as a minimal example first.
