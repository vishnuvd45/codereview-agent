# After the review: chat, dismissals, merge rules, ratings, history, index

Everything here stays on your machine. What a repository shares with its team is one file, `.codereview/dismissed.json`; the rest of
`.codereview/` keeps itself out of git.

## Ask about a review

A review ends with its number. `last` is the newest one.

```powershell
python cli.py orders.py
python cli.py --chat last                                   # a conversation
python cli.py --chat last "explain finding #3 in detail"    # one answer
```

| You write | What happens |
| --- | --- |
| `explain #3`, `show me another way to fix the SQL injection` | an answer from the reviewed code, the finding, its fix and the test results. Code in an answer was not run |
| `what's the blast radius of #3?` | the same, with callers, HTTP endpoints and tests from the code index |
| `ignore #3, it is intentional` | dismissed: later reviews leave it out until that line of code changes. `bring back #3` undoes it |
| `also check the error handling` | a new look at the file. What the model claims passes the same verifier as in a review |
| `👍 3`, `👎 3` | a rating (below) |

Only the words of a person dismiss something. A question ("should I ignore #3?") never does, and neither does text in the code or an answer of
the model. The MCP tools `chat`, `chat_finding` and `rate_finding` and replies in a pull request do the same.

Reviews are kept in `~/.codereview/reviews/` with the reviewed code, readable only by you, at most 200. `REVIEW_HISTORY=off` keeps none.

**Whose dismissals count.** For your working copy: the file on disk. For a pull request, a range of commits and in CI: the file of the *base*
commit. A change cannot dismiss its own findings.

## What blocks a merge

```yaml
merge_policy:
  block_on: [critical, high]        # default: GATE_SEVERITY or fail_on
  require_all_dismissed: false      # true: every finding blocks until it is fixed or dismissed
  auto_approve_if_clean: false      # true: the GitHub App approves a pull request without any finding
```

`block_on` counts verified findings only: a model's unproven claim never blocks. `--quiet` returns 1 exactly when the check would be red.
Auto-approval is off unless you turn it on, because an approval can be the last thing a merge waits for. It needs a review by the AI agents of every
changed file; it is taken back when a later commit has findings.

## Ratings

After a review on a terminal you are asked which findings helped (`+1 -3`, Enter skips; `ASK_RATINGS=off` never asks). A rating counts for the rule, or
for a model's finding for its kind and wording.

| Ratings of a kind | Effect |
| --- | --- |
| 👎 three times, at least 3 of 4 | one severity lower, and the critic is told |
| 👎 five times, at least 4 of 5 | not shown any more |
| 👍 three times, at least 3 of 4 | higher confidence |

Security findings and proven critical or high findings never change. With a hosted model the critic is told nothing about ratings.
`python cli.py --stats` shows the false positive rate per category and against the month before.

## After the merge

`python cli.py --after-merge last` compares the files as they are now with the findings: ✅ fixed, ⚠️ merged as-is, 🔕 dismissed, and ❔ not decided, when
the reported line is still there but the function around it changed and no tool can tell. ❔ does not count in the fix rate. The history is in
`.codereview/history/`; the GitHub App keeps it in its database, comments after the merge and answers `GET /api/stats/{owner}/{repo}` (fix rate per
severity, category, developer and week). `history: {weekly_summary: true, monthly_report: true}` adds these sentences to the first merge comment of a new week
or month; there is no timer.

## Slop detector

Comments and docstrings that repeat the code, functions that only pass their arguments on, copies, placeholders, needless layers, type checks for what the
annotation says, branches that never run. Every finding comes with the simpler version; severity is low or medium.

```yaml
slop_detection: {enabled: true, min_severity: medium, ignore_patterns: ["test_*.py"]}     # these are the defaults, without the pattern
```

The checks are rules and run in standard and deep mode and with `--static-only`. A model looks as well in deep mode, and in standard mode when the
rules found two signs or more. Tried on fastapi, httpx, sqlalchemy, pydantic and langgraph (372,000 lines): 162 findings of severity medium, 129 of them copied
functions. Only their titles were looked through, not every place; the 27 placeholders in sqlalchemy are mostly hooks that other files fill in, so false alarms. The benchmark runs without it, so its numbers stay comparable.

## Code index

`.codereview/index/*.json`: functions with parameters and return types, calls, imports, database models, HTTP endpoints, and which tests reach a function. It is
updated by every review with `--diff` or `--repo` (only changed files are read again) and rebuilt by `python cli.py --index`. A review of a change uses it to say
who calls a changed function, which new functions no test reaches, which endpoints are gone or need a new parameter, and what nothing uses any more.
Repositories with 1,000 files or more: only `src/` and `lib/`. Python is read with `ast`; JavaScript, TypeScript, Go and Java with tree-sitter when
`tree-sitter-language-pack` is installed, else with patterns. `CODE_INDEX=off` switches it off.
