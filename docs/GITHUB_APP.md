# GitHub App: automatic pull request reviews

What you get: every opened or updated pull request is reviewed, findings appear as inline comments on the changed lines, one
summary comment is kept up to date, and a check shows queued → in progress → passed or failed. After the merge a comment says which
findings were fixed, merged as-is or dismissed. The bot never merges or pushes, and approves only when a repository asks for it.

**State of testing.** The webhook, queue, git fetch, comments and checks are covered by automated tests with a stub in place
of GitHub (`tests/test_github_app.py`, `tests/test_github_ci.py`, `tests/test_merge_flow.py`: one pull request from the first push to the merge). The bot has not yet run as an installed App against
github.com: that needs your GitHub account. Follow the steps below on a small test repository first.

## 1. Create the App

GitHub → your picture → **Settings** → **Developer settings** → **GitHub Apps** → **New GitHub App**.

| Field | Value |
| --- | --- |
| GitHub App name | any free name, for example `yourname-code-review` |
| Homepage URL | the address of your repository |
| Webhook → Active | on |
| Webhook URL | from step 3 (you can fill in `https://example.com` now and change it later) |
| Webhook secret | a long random text: `python -c "import secrets; print(secrets.token_hex(32))"` |

**Repository permissions** (nothing else is needed):

| Permission | Access | Used for |
| --- | --- | --- |
| Contents | Read-only (read and write only if you use `auto_fix`) | fetching the code of the pull request |
| Pull requests | Read and write | comments |
| Checks | Read and write | the check with the result |
| Commit statuses | Read and write | only when you leave Checks out |
| Issues | Read-only (Read and write for `triage: auto_label`) | commands in the conversation of a pull request (GitHub sends them as "Issue comment"); creating labels |

**Subscribe to events:** Pull request, Issue comment, Pull request review comment (the last two are for the commands). **Where can this App be installed:** Only on this account.

After **Create GitHub App**: note the **App ID**, then **Generate a private key**. A `.pem` file is downloaded. Put it next to
`.env` as `private-key.pem`. Never commit it (`*.pem` is git-ignored).

## 2. Configure

In `.env`:

```bash
GITHUB_APP_ID=123456
GITHUB_PRIVATE_KEY_PATH=./private-key.pem
GITHUB_WEBHOOK_SECRET=the-secret-from-step-1
```

The reviews use the model settings of the same file: Ollama by default, or a hosted provider when `LLM_PROVIDER` names one.
Then the code of every pull request goes to that provider.

## 3. Run it where GitHub can reach it

**On your own computer (to try it).** [smee.io](https://smee.io) passes webhooks on to your computer, which stays closed to the
internet. Open smee.io, choose **Start a new channel**, and put its address into the App's Webhook URL. Then:

```powershell
# terminal 1: the server
.venv\Scripts\python -m uvicorn app.main:app --port 8000
# terminal 2: the webhooks (needs Node.js)
npx smee-client --url https://smee.io/YOUR-CHANNEL --target http://127.0.0.1:8000/webhook
```

Anyone who knows the channel address can read the webhook payloads, so use it for tests, not for private work.

**On a server, with Docker Compose.** This starts an instance that answers only `/webhook` and `/health`:

```bash
docker compose --profile github up -d --build github-app
curl http://127.0.0.1:8010/health
```

Put HTTPS in front of port 8010 (a reverse proxy such as Caddy or nginx, or a tunnel) and set the Webhook URL to
`https://your-address/webhook`. Do not publish port 8000: it serves the web page and the API. The key file must be readable
by the container's user; another location is set with `GITHUB_PRIVATE_KEY_FILE`.

**On a server, without Docker Compose.** `WEBHOOK_ONLY=true python -m uvicorn app.main:app --port 8010`

## 4. Install and test

App page → **Install App** → choose the repositories. Open a small pull request. Within seconds the check **CodeReview
Agent** shows "queued"; the result follows when the review is done.

| Nothing happens? | Look here |
| --- | --- |
| No request arrives | App settings → **Advanced** → Recent Deliveries shows what GitHub sent and the answer |
| 401 Invalid signature | the secret in `.env` differs from the one in the App |
| 503 not configured | `GITHUB_APP_ID`, the key or the secret is missing |
| 400 No installation | the webhook was added to a repository instead of the App |
| Comments but no check | the App lacks Checks: write; accept the new permission in the installation |
| "review could not run" | the server's log has the reason |

## Questions and dismissals

Reply to a finding in your own words: "why is this a problem?", "show me another way to fix it", "ignore it, the names come from our own list". No command is
needed there; anywhere else in the conversation name the finding by its id (`CR-1A2B3C`, shown on the check's page). When a finding is dismissed, the check is
worked out again at once, without a new review. The bot stays out of threads between people, and out of replies that start with `@somebody`.
👍 and 👎 on a comment are ratings; GitHub sends no event for them, so they are read before the next review and after the merge.
`PR_CHAT=off` answers commands only. What blocks, ratings and history: [FEATURES.md](FEATURES.md).

A maintainer can always merge anyway: that is decided by GitHub's branch protection ("do not allow bypassing"), not by this App.

## Commands

Write them in a comment, at the start of a line. Only people with write access to the repository (owner, member, collaborator) are heard.

| Comment | What happens |
| --- | --- |
| `/codereview review` | reviews the current commit now |
| `/codereview full review` | reviews every file again, also those that did not change since the last review |
| `/codereview ask <question>` | answers about the change; as a reply to a finding, about that finding. The answer is written by a model and marked as such |
| `/codereview tests` | posts the generated tests that passed |
| `/codereview ignore [reason]` | as a reply to a finding: it is not reported again while the code stays the same |
| `/codereview ignore rule [reason]` | as a reply to a finding: the rule is not reported in this repository any more |
| `/codereview remember <rule>` | a rule in words for every later review, like `custom_rules` |
| `/codereview memory`, `forget <number>` | shows and removes what was ignored or remembered |
| `/codereview pause`, `resume` | stops and restarts automatic reviews of this pull request |

`@codereview-agent` works instead of `/codereview`; set `BOT_NAME` to the name of your App. An ignored finding no longer blocks the merge, so everybody with
write access can take one out of the quality gate. The summary lists every hidden finding with the name and the reason, and the audit log keeps the command.

## How it behaves

| Topic | Behaviour |
| --- | --- |
| Several pull requests | `MAX_PR_REVIEWS` (5) at the same time, the rest wait in order (`PR_QUEUE_MAX`, 100). Each file still goes through the review queue, so one GPU serves one model call at a time |
| A push during a review | the running or waiting review of the old commit is stopped, its check ends as "cancelled", the new commit is reviewed |
| A push to a reviewed pull request | files with the same content, the same change and unchanged dependencies keep their review; the summary says how many |
| Summary | what the change does, by file and function, with a call diagram (both read from the code, no model), 2 to 4 sentences by a model that may only name what is in the change, and the checks of `.codereview.yml` |
| Large pull requests | the first `MAX_PR_FILES` (20) files, riskiest first, get the AI agents; the others get static tools and cross-file checks, and the summary says so |
| What is fetched | two commits without history: the head and the point where the branch started. Not only the changed files, because the cross-file checks need the callers |
| Generated tests | run only in a Docker sandbox (`SANDBOX_MODE=docker`, server started without a container). In the Compose setup they are off: the code of a stranger would run next to your App's key. `PR_TESTS_WITHOUT_DOCKER=true` overrides this for repositories you trust |
| Files to leave out | `.codereviewignore` in the repository, read from the base commit, so a pull request cannot hide its own files |
| Restart of the server | the queue is in memory. A check of an interrupted review stays "in progress" until the next push |
| Separate Redis worker | works, but the worker reviews the files without the diff in the prompts; the App's own process is the better place |
