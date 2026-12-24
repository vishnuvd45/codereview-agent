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

# Reviews of a change

## What changed in the logic

Old and new version of a file are compared as syntax trees (Python with `ast`; JavaScript, TypeScript, Go and Java with tree-sitter, installed with the project).
Every hunk is `semantic`, `cosmetic` or `mixed`. Cosmetic means the program is the same: layout, comments, docstrings, order of imports and functions, names of
local variables. A file that only changed that way gets the tools and the checks between files, but no AI agent reads it. For the other files the agents are told
what changed: parameters, return type, branches and loops, error handling, writes to shared state, endpoints and returned keys, calls.

Doubt means "review it": a comment that tools obey (`noqa`, `type: ignore`, `eslint-disable`) counts as logic, and so does everything in a file that cannot be parsed. Checked on
120 files of Python's standard library: none was called changed after a new layout, and all 449 small changes of the logic were seen. `SEMANTIC_DIFF=off` switches it off.

## Your own rules

`custom_rules` in `.codereview.yml` or files in `.codereview/rules/`. `python cli.py --rules` checks and lists them; a mistake stops the review with its reason.

```yaml
custom_rules:
  - Money is stored in cents                       # plain text: a hint for the agents, as before
  - id: no-raw-sql
    description: All database queries must use the ORM
    pattern: 'execute\(.*(SELECT|INSERT|UPDATE|DELETE)'
    severity: high
    category: security
    fix: Use the session's query methods
  - {id: short-functions, description: Functions have at most 50 lines, check: function_length <= 50, severity: low}
  - id: handle-errors
    description: Endpoints answer errors properly
    scope: "api/**/*.py"
    check: every function decorated with @app.route has a try/except block
    enforce: false
```

| Kind | How | Can block |
| --- | --- | --- |
| `pattern` | regular expression on code, without comments and docstrings | yes |
| `check` with a limit | `function_length`, `class_length`, `file_length`, `parameters`, `complexity` | yes |
| `check` in words | a model, which must quote the line; claims without a real quote are dropped | only with `enforce: true` |

`scope`, `exclude`, `languages` and `include_comments` narrow or widen a rule. For a pull request the rules of the base commit count.

## Security review

```powershell
python cli.py --security                                     # the whole repository, no model needed
python cli.py --security --diff main --report html           # a change, with the security agent
python cli.py --security --cve --report pdf                  # also look the packages up at osv.dev
```

Only security findings, each with CWE, OWASP category and the controls of SOC 2, PCI DSS 4.0.1, HIPAA and the GDPR it belongs to. On top of the usual rules: secrets (20 known
formats, and credentials by name and randomness; a finding never shows the secret), packages with known vulnerabilities, look-alike package names, a second package index, packages from
branches or over http, install scripts that download something. Critical blocks; high means "within the sprint". Reports: `html`, `pdf`, `json`, `md`, `sarif`.

**Nothing leaves your machine unless you say so.** `--cve`, `security: {cve: true}` or `OSV_LOOKUP=on` sends names and versions of packages (no code) to osv.dev. `OSV_DB=<folder>`
uses downloaded OSV records without any network. When the lookup is off or fails, the report says that packages were *not* checked. The controls are a pointer for whoever
prepares an audit, not an audit. `security: {scan: true}` adds secrets and packages to ordinary reviews of a change.

## Triage

`python cli.py --diff main --triage`, and in every review of the GitHub App: a risk from 0 to 100 with its parts, the time a person needs, labels, and who knows the code. The number is a weighted sum of
measured factors (findings, size, missing tests, critical areas, share of repairs in the history), never a model's guess. A factor that cannot be measured is left out and named.

```yaml
triage:
  auto_label: true
  auto_assign: true
  risk_threshold: 70
  team_mapping: {auth: [alice, bob], payments: [charlie]}
  weights: {findings: 35, size: 20, tests: 15, critical: 15, history: 15}
```

Labels: `bug-risk:high|medium|low`, `security`, `needs-tests`, `breaking-change`, `docs-needed`, `senior-review`. The App takes away only labels it set itself. Reviewers come from the team mapping and from
`git blame`; the App has no history on disk and asks GitHub for the commits of a file instead. The weights are a starting point, not fitted to data.

## Several services

`cross_repo` describes the services of a monorepo, or other repositories (`repo:` a folder or an https address). When one changes, everything that depends on it is checked: answers that
lost a key somebody reads, routes that are gone, shared functions with other parameters, columns that must have a value, environment variables no settings file names. These are rules on names and
text, for Python and JavaScript/TypeScript; a client that builds its addresses in an unusual way is not recognised. The GitHub App reads other repositories only when they belong to the same owner.

## Dashboard

`/dashboard` on the server, or alone with `docker compose --profile dashboard up -d` on port 8020: overview, trends, pull requests, rules, team; filters by time, repository, severity, category and developer; every view as CSV and JSON.
It shows the pull requests the GitHub App reviewed. Without `DASHBOARD_PASSWORD` only the same machine may open it. It loads nothing from other servers.

## VS Code

`vscode-extension/` ([its README](../vscode-extension/README.md)): review the file you edit, staged changes or your branch; squiggles, a list in the side bar, verified fixes as quick fixes, questions at a finding, review on save.
It talks to the server on your machine (`/api/editor/*`), which answers only programs on this machine: requests of web pages and of other computers are refused. Not in the marketplaces yet; install the `.vsix` with
*Extensions: Install from VSIX* (build it with `npm install && npm run package`, or take it from the artifacts of a CI run).

## Fixes on a pull request, and merge conflicts

```powershell
python cli.py --pr https://github.com/owner/repo/pull/7 --auto-fix            # shows what would be pushed
python cli.py --pr https://github.com/owner/repo/pull/7 --auto-fix --push     # one commit on the branch (GITHUB_TOKEN)
python cli.py --pr https://github.com/owner/repo/pull/7 --conflicts           # suggestions for merge conflicts
python cli.py --conflicts                                                     # the same during a merge in this folder
```

A fix goes in only when it was verified in the review, the file parses, the analysis tools find nothing new, and **the project's own tests pass** before and after. When all fixes together break a test,
they are tried one by one and the guilty ones are left out. Security fixes, fixes that need a new environment variable and risky ones are listed for a person, never pushed. At most 10 fixes per run.
The commit is pushed without force; when somebody pushed in the meantime, nothing happens. Nothing is ever merged.

```yaml
tests: {command: "python -m pytest -q", setup: "pip install -r requirements.txt", image: "python:3.12"}
auto_fix: {enabled: false, max_fixes: 10}
```

The tests run in a container without network and without anything of your machine (`setup` has network, the tests do not). No Docker, no push; `SANDBOX_MODE=local` runs them here, for your own code. The settings come from
the base branch. The GitHub App pushes only when the server says `ALLOW_AUTO_FIX=true` **and** the repository says `auto_fix: {enabled: true}`; the App then needs write access to contents. It does not push to forks.

Conflicts are calculated without touching a file. Three cases are solved by rules (the same change with other spaces, imports, different functions at the same place); for the others a model says what each side wants and proposes
lines, which are checked: no markers, the file parses, and lines of either side that are missing are named. In a pull request: `/codereview conflicts`.

## Tests for your project

```powershell
python cli.py --qa src/auth.py             # tests for functions no test uses
python cli.py --qa src --coverage          # aims at lines no test reaches; says how much more is reached afterwards
python cli.py --qa --maintain              # after a change of the code: which tests it broke, and a repair as a diff
python cli.py --qa --maintain --write      # writes that diff
python cli.py --pr https://github.com/owner/repo/pull/7 --qa --comment      # or --push: as a commit on the branch
```

A model writes the tests, running them decides. Only tests that pass in the sandbox are written, always into a new file. Tests that fail are listed with their message: the expectation is wrong, or the code is. Tests
that cannot fail, repeat another one or do something unsafe are thrown away. For Python, small mistakes are planted in the functions afterwards, and the report says how many the tests notice.

| Language | Framework | Coverage |
| --- | --- | --- |
| Python | pytest | coverage.py when the image has it, else lines with an own tracer |
| JavaScript, TypeScript | jest or vitest when the project has it, else `node --test` | the same tools |
| Go | go test | go cover |
| Java | JUnit 5 with Maven or Gradle, offline | from a report (JaCoCo) |

`--coverage REPORT` reads coverage.py (JSON, XML), Istanbul, lcov, Go and JaCoCo reports. `--qa` uses the `tests` settings above; a project with packages needs an `image` that has them, or `setup`.

`--maintain` runs the tests that use the changed code with the old and the new version. A new name is followed and tests of deleted functions go, both by rule. Only broken tests can change; the others stay letter by letter.
**A repaired expectation says what the code does now, and that may be the bug**, so nothing is written without `--write`.

## Jira and Linear tickets

```yaml
integrations:
  jira:
    url: https://mycompany.atlassian.net
    project: CODE
    api_token_env: JIRA_API_TOKEN            # the name of the variable, never the token
    auto_create: {on_merge_unresolved: true, severity: [critical, high]}
    labels: [code-review, ai-detected]
  linear: {api_key_env: LINEAR_API_KEY, team: Engineering, auto_create: {on_merge_unresolved: true, severity: [critical]}}
```

`auto_create` makes a ticket for every finding that was merged unsolved (GitHub App). `python cli.py --tickets last` makes them for a review of yours, `python cli.py --tickets owner/repo --severity high` for everything unsolved in a repository. A finding
gets one ticket, at most 25 per run. When a ticket is closed, its finding counts as solved: the server looks every hour (`TICKET_SYNC_MINUTES`), `--sync-tickets` looks now.

Jira Cloud also needs `JIRA_EMAIL`. A Jira server of your own must be named in `JIRA_URL` too: otherwise the settings file of any repository could have your token sent to a server of its choice.

## Accounts and administration

For a server that several people use. Off by default: without `ACCOUNTS=true` nothing changes.

```bash
export ACCOUNTS=true SECRET_KEY=$(python -c "import secrets; print(secrets.token_urlsafe(48))") PUBLIC_URL=https://review.example.com
python cli.py --create-admin you@example.com
```

Then the web page, the dashboard and the REST API want a signed-in person or a person's token (`X-API-Key`), also from the same machine.

| Role | May |
| --- | --- |
| Viewer | see reviews and the dashboard |
| Developer | also start reviews, dismiss and rate findings |
| Manager | also change the review settings, delete reviews, make tickets |
| Admin | also manage people, repositories and keys, and see the audit log |

`/admin` has settings for every repository (mode, threshold, files that are never reviewed), people, repositories (switch off, make tickets), keys and the audit log (CSV). Keys are encrypted with `SECRET_KEY` and never shown again. Without `SECRET_KEY` the server
makes a key file next to its database: back it up with the database, or the stored keys are lost.

**Single sign-on.** The address to enter at the provider is `PUBLIC_URL/login/oidc/callback`, `/login/github/callback` or `/login/saml/acs`.

| Way | Settings |
| --- | --- |
| OpenID Connect (Google, Entra, Okta, Keycloak) | `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_ROLE_CLAIM` (default `groups`). For Entra use the address of your own tenant, not `common` |
| GitHub | `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET`, `GITHUB_OAUTH_ORG` |
| SAML 2.0 | `SAML_IDP_ENTITY_ID`, `SAML_IDP_SSO_URL`, `SAML_IDP_CERT`, `SAML_ROLE_ATTRIBUTE`; `pip install python3-saml` |

Who gets in: people an admin added, addresses of `SSO_ALLOWED_DOMAINS`, members of the GitHub organisation, `ADMIN_EMAILS` (as admins), and groups named in `SSO_ROLE_MAP=eng-admins=admin,eng=developer`. New people get `SSO_DEFAULT_ROLE` (viewer).

Sessions are in the database (PostgreSQL or SQLite), end after `SESSION_HOURS` (12), and stop at once when a person is blocked. PostgreSQL and the Redis queue: `scripts/compose.sh full`.

## Marketplace

```powershell
python cli.py marketplace search django
python cli.py marketplace install django-rules      # shows everything the pack does, then asks
python cli.py marketplace list
python cli.py marketplace remove django-rules
```

Then `packs: [django-rules]` in `.codereview.yml`: an installed pack does nothing until a project names it. A rule of the project wins over one of a pack with the same id.

These packs come with the tool and need no network: `django-rules`, `fastapi-rules`, `react-rules`, `aws-rules` (patterns, and some checks in words), `accessibility-agent`, `i18n-agent`, `documentation-agent`,
and the report template `management-report` (`--report-template management-report`).

**Nothing in a pack is ever executed.** A pack is `codereview-pack.yml`, `rules/*.yml`, `agents/*.yml` and `templates/*.md` or `*.html`; anything else in it is a reason to refuse it. An agent is a list of checks in words for the
project-rules agent: it has to quote a line, and its word alone never blocks a merge. Templates run in a closed environment without scripts. What you were shown is what is used: a pack that changes after the installation is ignored until it is installed again.

Other packs: `MARKETPLACE_REGISTRY` names a JSON list (a file, or an https address). Its entries name a commit and a checksum, not a branch. There is no public list yet. Your own pack: `marketplace new my-rules`, then `marketplace check my-rules` prints its entry.
