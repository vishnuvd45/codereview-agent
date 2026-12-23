# CI/CD and GitHub integration

## Quality gate (`core/gate.py`)

A review blocks a merge only when a **verified** finding reaches the threshold:

| Finding status | Counts toward the gate? | Why |
| --- | --- | --- |
| confirmed (a tool rule matched, or a generated test failed because of the code) | yes | proven |
| supported (the code shows the pattern the claim needs; built-in rules, verifier checks) | yes | evidence in the code |
| unverified (AI claim without independent evidence) | **never** | shown to reviewers, counted separately as "not counted" |
| rejected | no | contradicted by the code |

Threshold: `GATE_SEVERITY` (default `high`) or `--fail-on critical|high|medium|low|info|none` on the CLI. `none` turns
the gate off. Severity comes from the deterministic policy (`core/policy.py`), never from a model.

```bash
# local or CI, no model needed: static tools + code quality + severity policy
python cli.py $(git diff --name-only origin/main) --static-only --fail-on high
echo $?   # 0 passed · 1 blocked · 2 bad input · 3 model error (full reviews only)
```

Precision fixes made while gating this repository with its own tool (2026-12-06): bandit B603/B606/B607 (starting a
process without a shell) are review hints (`process`, info–low), not command injection; the built-in shell / eval /
weak-hash rules ignore patterns inside string literals, and weak-hash ignores `usedforsecurity=False`. The
static-only benchmark stayed at 82% recall / 84% precision / 0 hallucinations.

## GitHub Actions (`.github/workflows/ci.yml`)

| Job | What it runs | Blocks on |
| --- | --- | --- |
| lint | `ruff check .` (rules in `pyproject.toml`) | any lint error |
| security | `bandit -r app core cli.py -ll -ii` | medium+ severity and confidence |
| dependencies | `python scripts/audit_deps.py` (pip-audit) | known vulnerabilities; an exception counts only while no fixed version exists |
| test | `pytest` with Postgres 16 and Redis 7 service containers (`TEST_DATABASE_URL`, `TEST_REDIS_URL`) | any failure |
| docker | `docker build` + liveness/readiness smoke test | build or probe failure |
| benchmark | static-only eval (no model) with `--min-recall 0.80 --min-precision 0.80 --max-hallucinations 0` | a regression |
| quality-gate (PRs) | `cli.py <changed files> --static-only --fail-on $GATE_SEVERITY` | verified findings ≥ threshold |

Model-based evaluation is not run in CI (no GPU); it is run on the laptop (`scripts/benchmark.ps1`).

## Review of a change in GitHub Actions

```yaml
- uses: actions/checkout@v4
  with: { fetch-depth: 0 }
- run: python cli.py --diff "origin/${{ github.base_ref }}...HEAD" --static-only --format github --fail-on high
```
Findings appear as annotations at the lines of the pull request, including what the change breaks in other files.

The same as one comment on the pull request, updated on every run (the job needs `permissions: pull-requests: write`):

```yaml
- run: python cli.py --pr "${{ github.event.pull_request.html_url }}" --static-only --comment
  env: { GITHUB_TOKEN: "${{ github.token }}" }
```

## GitLab

`.gitlab-ci.yml`, with a project access token (scope `api`) as the masked variable `GITLAB_TOKEN`:

```yaml
codereview:
  image: python:3.11
  rules: [{ if: $CI_PIPELINE_SOURCE == "merge_request_event" }]
  script:
    - git clone --depth 1 https://github.com/vishnuvd45/codereview-agent.git /opt/cra && pip install -r /opt/cra/requirements.lock
    - cd /opt/cra && python cli.py --pr "$CI_MERGE_REQUEST_PROJECT_URL/-/merge_requests/$CI_MERGE_REQUEST_IID" --static-only --comment
```

With models, set `OLLAMA_BASE_URL` or `LLM_PROVIDER` and leave `--static-only` out. Set `SANDBOX_MODE=off` there: without Docker the generated tests would run
the code of the merge request next to your token. A server of your own works too (`GITLAB_API_URL` when its API has another address). Tested with a
stand-in for GitLab, not yet against gitlab.com.

## GitHub App (`app/github_bot.py`, `app/pr_queue.py`, `app/api/github.py`)

Setup, hosting and behaviour: [GITHUB_APP.md](GITHUB_APP.md).

```mermaid
sequenceDiagram
    participant GH as GitHub
    participant W as /webhook
    participant Q as review queue
    participant B as bot
    GH->>W: pull_request (X-GitHub-Delivery, signature)
    W->>W: verify HMAC · ignore redelivery · ignore a commit already reviewed
    W->>GH: check run queued
    W->>B: queue of pull requests (5 at a time)
    B->>GH: check run in_progress (or pending status)
    B->>B: fetch head and base commit, diff with git
    B->>Q: one job per changed file (one review at a time)
    Q-->>B: reviews
    B->>B: cross-file checks · keep findings on changed lines · fingerprint · quality gate
    B->>GH: inline comments not already posted
    B->>GH: edit the one summary comment (or create it)
    B->>GH: complete check (success / failure / neutral) or status
```

| Behaviour | How |
| --- | --- |
| Changed lines only | `PR_REVIEW_SCOPE=changed` keeps findings that touch added/changed lines; the count left out is in the summary. `file` reviews the whole changed file. Repository context comes from the fetched head commit. |
| Duplicate deliveries | `X-GitHub-Delivery` ids are stored (`webhook_deliveries`); a redelivery returns "duplicate delivery ignored". A second event for the same head commit (e.g. `opened` then `ready_for_review`) is ignored too. |
| No duplicate comments | each inline comment carries `<!-- cra-fp:<hash> -->` (path + rule + title + code text, stable when lines move); existing fingerprints are skipped. One summary comment (`<!-- codereview-agent -->`) is edited in place. |
| Check runs / commit status | check run when the App has Checks: write; else a commit status (Commit statuses: write); else nothing (logged). Conclusion: failure = gate blocked, neutral = a file could not be reviewed, success otherwise. |
| Never merges | the bot posts `COMMENT` reviews only; no approve, request-changes, merge or push calls (tested). Suggestions are applied by a human. |
| Least privilege | Pull requests: write, Contents: read, optional Checks / Commit statuses: write. |
