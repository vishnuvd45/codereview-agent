# Validation status

What has been checked, and how. "Mock-tested" means automated tests with fake models (no Ollama, no GPU).
"Locally validated" means run on the target laptop with real models. Nothing below is marked validated until it has
been run there and the output saved.

Last updated: 2026-12-24.

## Added on 2026-12-22: what was checked, and what was not

| Feature | Checked | Not checked |
| --- | --- | --- |
| Review of a change (`--diff`, `--staged`, `--pr`) | real `git` repositories in tests (renames, binary files, merges, conflicts); the closed pull request #1 of this repository read from GitHub and reviewed with static tools; stand-in models for the agents | with the real models on the laptop: run `python cli.py --diff HEAD~1`, or `E2E_OLLAMA_URL=http://localhost:11434 pytest -k ollama` |
| Cross-file checks | tests for each kind of problem; 18 package releases, 2,275 changed files, 0 reports (the set was also used for tuning) | how many real problems they find in real pull requests |
| OpenAI and Anthropic with current models | request shapes from the providers' documentation, mocked HTTP | no real API call was made (needs a key, costs money) |
| Cost per review | arithmetic; list prices of 2026-12-22 | against a real bill |
| GitHub App | signed webhooks, queue, real git fetch from a local repository, checks and comments on a stub of GitHub | as an installed App on github.com; the Compose service `github-app` |
| MCP server | official Python SDK 1.29 as the client over stdio, HTTP and SSE | inside Claude Code or Cursor; with a long review in a real client |
| DeepSeek-R1 14B tier | choice of the model, request, `<think>` removal, way back to 7B, all on a stub of Ollama | the real model: that it runs on this laptop, its time, and whether its reviews are better. No accuracy gain is claimed |
| `--fix`, `--watch`, `--quiet`, formats, `.codereview.yml` | tests; the progress line in a Linux terminal | a Windows terminal |
| Chat, slop detector, merge rules, ratings, history, code index | 104 tests; a whole pull request from the first push to the merge with signed webhooks, real git and the real database; the slop rules on 372,000 lines of five libraries | answers of a real model; the model part of the slop detector; an installed App on github.com |
| Semantic diff, own rules, security review, triage, several services, dashboard | tests; semantic diff on 120 files of the standard library; the secret scanner on 1,060 library files (6 false alarms after tuning on them, 9 before); PDF, HTML and dashboard looked at in a browser | osv.dev itself; labels and review requests on github.com; rules in words with a real model |
| VS Code extension | 12 tests inside VS Code (1.117 in a browser; the desktop version in CI), 12 without it; the real server with a real repository, dark and light | a review with a real model from the editor; Windows; installed from a marketplace |
| Fixes on a pull request, conflicts | commits pushed to real git repositories; the project's tests in real Docker containers without network | github.com itself; the quality of conflict suggestions of a real model |
| Tests for a project | pytest, `node --test`, jest, vitest and go test really ran, with coverage; a stand-in wrote the tests | the quality of tests a real model writes; Maven and Gradle (only the files, the command and the report format) |
| Jira and Linear | a local server and stand-ins with the documented requests and answers | the real services |
| Accounts | an identity provider of our own with real signatures (OpenID Connect and SAML), forged, late, repeated and foreign answers; pages looked at in a browser | Google, Entra, Okta or GitHub themselves; a security review by somebody else |
| Marketplace | every pattern rule of the eight packs with bad and good code; refused packs; a pack from a git repository | the checks in words with a real model; a public list |

## At a glance

| | Mock-tested / measured without a model (CI, cloud) | Locally validated on the laptop |
| --- | --- | --- |
| Test suite | **1,359 passed, 7 skipped** (2026-12-24) (`pytest -q`; skips need a Redis/Postgres server or optional tree-sitter) | **validated 2026-12-07: 186 passed, 0 failed, 20 skipped** (Windows, Python 3.12; skips = runtimes not installed / Docker not started). First run had 8 failures, all fixed (PHASE_LOG) |
| Deterministic benchmark | **measured**: static-only 46% recall / 79% precision on 64 cases; 85% / 85% on the original 12 | n/a (same code, no model) |
| Full pipeline with real models (routing, fallback, one call at a time, resource monitor, Docker sandbox, fixes) | stand-in models | **validated: 10 real reviews 2026-12-07 to 2026-12-09** (README "Real reviews on the laptop"; peak VRAM 2.2–3.5 GB of 4 GB; 7B → 3B fallback on low RAM observed and logged) |
| Model accuracy on the labelled dataset (configurations, 1.5B/3B/7B/routed) | stand-in models only | **pending — benchmark not run** |
| Docker sandbox | command and config checked; image built on GitHub Actions | **validated**: generated tests ran in Docker on the laptop (6, 9, 10 and 16 tests in different runs) |
| Compose services | config checked | pending |
| PowerShell scripts | written | **validated**: setup.ps1, check.ps1, run.ps1 used on the laptop (several fixed after the first run) |
| GitHub App on a real repository | fake PyGithub objects | pending |
| Dashboard | headless Chromium, every tab, 0 console errors (stub model, 2026-12-09) | **validated**: real reviews run and read in the dashboard |

Nothing in the README or the resume entry claims a laptop result that is not in this file.

## Detail

| Feature | Mock-tested (CI, cloud) | Locally validated (laptop) |
| --- | --- | --- |
| Static analysis (Ruff, Bandit, built-in rules) | yes — real tools, real files | pending |
| Static-only benchmark: 82% recall, 84% precision, 0 hallucinations | **measured** in the cloud (no model needed) | pending |
| Multi-agent pipeline, verifier, critic, policy | yes (FakeLLM, replay of a real bad run) | partly: earlier 7B run by the user (433 s, before optimisation) |
| Test sandbox, 9 languages | yes — real runtimes in the cloud | pending (Docker Desktop) |
| Docker hardening flags | yes (command checked) | pending |
| Sandbox run statistics (duration, collected/executed/passed/failed/skipped) | yes — real local runs; Docker path with a mocked `docker run` | pending (Docker Desktop) |
| Artifact limits (tmpfs size, `--ulimit fsize`, nofile, output cap) | flags checked; output cap tested with a real run | pending — needs a real container to confirm fsize is enforced |
| Seccomp: default profile, custom profile, `unconfined` refused | yes (command checked) | pending |
| Model routing by task and risk | yes (`tests/test_hardware.py`) | pending |
| One call at a time, grouped by model | yes (thread test) | pending |
| Unload on model switch | code path only | pending |
| Out-of-memory fallback 7B → 3B → 1.5B | yes (stubbed OOM) | pending — needs a real OOM |
| Low-RAM / low-VRAM pre-check | yes (stubbed) | pending |
| Context 4096 start, dynamic growth | yes (unit) | pending |
| Long files and diffs in parts, no line left out | yes (stand-in model, all modes) | pending |
| LLM and review caches | yes (unit) | pending |
| Resource monitor (psutil, nvidia-smi, /api/ps) | psutil only (no GPU in cloud) | pending |
| Per-model benchmark (1.5B / 3B / 7B / routed) | harness tested with static-only | **pending — no numbers yet** |
| Anthropic adapter (forced tool call) | yes — mocked HTTP only | pending — no real API call made (needs a key; optional, paid) |
| Gemini adapter (JSON mode, header key) | yes — mocked HTTP only | pending — no real API call made |
| OpenAI-compatible adapter (refactored onto shared retry helper) | yes — mocked HTTP only | pending |
| Retries, 429 Retry-After, timeouts, 5xx, auth errors | yes — mocked HTTP | pending |
| Hosted opt-in (`LLM_PROVIDER`, `ALLOW_HOSTED_CODE=false`) and key redaction | yes | pending |
| Fallback provider (e.g. hosted → Ollama) | yes — mocked HTTP | pending |
| PowerShell scripts | written, not executed (no Windows in cloud) | pending |
| GitHub App webhook | yes (signed payload tests) | pending |
| Fix agent (reviewer fix first, fix model on failure, ≤3 attempts) | yes (stub models; `test_16`, `tests/test_fixes.py`) | pending — real 7B fix quality not measured |
| Regression validation (patched copy, tests + static before/after) | yes — real ruff/bandit/radon and real local test runs | pending (Docker sandbox path) |
| Fix approve / reject API, Fixes card in the UI | API yes (`tests/test_api.py`); UI checked in headless Chromium with stub-model data (renders, approve works, no JS errors) | pending |
| Code quality agent (radon cc/mi, function size, dead code) | yes — real radon on real code | pending |
| mypy / eslint / tsc / go vet with explicit tool status | yes — real tools in the cloud (mypy 2.3.1, eslint 10.1.0, tsc 7.0.2, go 1.24.7) | pending (Windows: tools may be missing and are then reported unavailable) |
| Static-only benchmark after Phase 3 tools: 82% recall, 84% precision, 0 hallucinations | **measured** in the cloud 2026-12-05 (unchanged) | pending |
| Repository index: symbols, imports, call graph, file-hash cache | yes — real files (`test_15`, `tests/test_phase3.py`) | pending — not run on a large real repo |
| tree-sitter parsing (optional) | yes when `tree-sitter-language-pack` is installed; regex path also tested | pending |
| Secret-file deny-list | yes (unit + end-to-end: secrets never reach prompts) | pending |
| Cross-file context in agent prompts (budgeted) | yes (prompt captured with a stub model) | pending — effect on model accuracy not measured |
| SQLAlchemy store, Alembic migrations (fresh DB, legacy DB upgrade, downgrade/upgrade) on SQLite | yes — real SQLite files (`tests/test_backend.py`) | pending (`alembic upgrade head` on the existing `data/reviews.db`) |
| Postgres backend | yes — **real Postgres 16 server in the cloud** (`TEST_DATABASE_URL`), migrations + save/query/metrics/delete; API + worker end-to-end | not needed for local use (SQLite default) |
| In-process job queue: one review at a time, bounded queue (503), cancel while queued, queue time | yes | pending |
| Redis queue + standalone worker (`python -m app.worker`) | yes — fakeredis, plus **real Redis 7 server** in the cloud; API + separate worker + Postgres end-to-end (fast mode, no model) | optional, not needed locally |
| API keys (localhost exempt), rate limits, audit log | yes (TestClient) | pending |
| Findings / tests / agents / approvals / feedback / metrics / probes endpoints | yes (stub model, end-to-end through `run_review`) | pending |
| Quality gate (verified-only), CLI `--static-only --fail-on` | yes — real static tools on real files; gate run on this repository's own changed files (passed) | pending |
| PR bot: changed-lines scope, comment fingerprints, summary upsert, check run → status fallback, never merges | yes — fake PyGithub objects; one test runs the PR file through the real queue + `run_review` (stub model) | pending — needs a real GitHub App installation |
| Webhook duplicate delivery / same-commit dedup | yes (signed payloads) | pending |
| CI workflow jobs | **observed on GitHub Actions** (run 47625900772, commit aa70c0f): lint, security, dependencies, test (Postgres + Redis services, official SARIF schema), docker, benchmark all green; the PR-only quality-gate job has not run yet (no PR) | n/a (runs on GitHub) |
| Docker image build | **built and smoke-tested on GitHub Actions** (liveness + readiness probes answer); not buildable in the cloud sandbox (registry blocked) | pending (`docker build .` on the laptop) |
| Dashboard tabs (Overview, Code Review filters + upload, Security, Tests, Fixes, Agents, History compare/export/re-run/delete) | yes — headless Chromium against the real server and pipeline with the stub model: every tab rendered, approve with note, compare, CSV export, live re-run, upload, keyboard tabs, all controls labelled, no horizontal scroll at 390 px; only console error = Google Fonts blocked by the cloud network | pending (look at it with real reviews) |
| Reports: JSON, Markdown, HTML, SARIF 2.1.0, PDF; counts equal the listed findings | yes — from a full stub-model review and static reviews; SARIF validated against the **official OASIS 2.1.0 schema**; PDF text checked with pypdf; downloads checked in headless Chromium | pending (open a PDF/HTML report of a real review) |
| Prometheus `/metrics` (requests, agent latency, end-to-end latency, tokens, model per agent, failures, retries, fallbacks, model switches, cache hits, queue length, sandbox, tests, fixes, feedback, peak RAM/VRAM) | yes — real app + pipeline with stub models (`tests/test_observability.py`) | pending (peak VRAM needs nvidia-smi on the laptop) |
| OpenTelemetry tracing (review → agent → llm spans, no-op by default) | yes — real opentelemetry-sdk with an in-memory exporter | pending (no collector run with OTLP) |
| JSON logs, correlation ids, redaction of credentials and code | yes (unit + request header tests) | pending |
| `/healthz`, `/readyz` aliases | yes | pending |
| Benchmark v2: 64 cases (Python/JS/TS/Java/Go), dev + held-out split, traps, prompt injection, multi-file, wrong tests | dataset checks + scorer unit tests; **static-only measured** in the cloud 2026-12-07 (45% recall, 79% precision, 1 hallucination, 0/5 injections followed) | pending |
| Six configurations (static-only, single, multi-agent-noverify, hybrid, hybrid+rag, hybrid+verify+remediation) | harness + ablation options tested with stub models; only static-only has real numbers | **pending — no model numbers yet** |
| Feedback: correct / false positive / not useful / severity change / missed problem; stored with the review (Alembic 0003), metrics, audit | yes — API tests + headless Chromium against the real server with stub models (buttons, severity menu, missed-problem form, export download, no horizontal scroll at 390 px, all controls labelled) | pending |
| Feedback export to candidate eval cases (`python -m evals.feedback_export`, `GET /api/feedback/export`), scored with `run_evals.py --dataset` | yes | pending |
| Compose: lightweight default (app only) + profiles full / monitoring / ollama-cpu / ollama-gpu, mem_limit + health check on every service | `docker compose config` passes for every profile (Compose v5.7.1 in the cloud); YAML structure tests; **no container started** (no Docker daemon, image registry blocked) | pending (`scripts\compose.ps1`, then `docker stats --no-stream`) |
| Grafana dashboard + Prometheus scrape config | every PromQL metric name checked against the real registry | pending (open http://127.0.0.1:3000) |
| `requirements.lock` (universal, Python 3.11+) | installed into a fresh Python 3.11 venv; full suite passed | pending (Windows install with `scripts\setup.ps1`) |
| `scripts/backup.py` (SQLite online backup + integrity check, prune; Postgres pg_dump via compose) | SQLite path tested; Postgres path not run | pending |
| Windows `scripts\compose.ps1`, Linux/macOS `scripts/*.sh` | shell scripts: `bash -n` + `compose.sh --config` run; PowerShell written, not executed | pending |

| Public-function type hints (AST-enforced), bounded loop/budget settings, input validation on every endpoint (Phase 15) | yes (`tests/test_standards.py`) | n/a (no hardware dependency) |
| Ruff pinned to 0.16.9 in requirements, lock and CI | yes (test checks lock vs requirements vs CI) | pending (`scripts\setup.ps1` installs the lock) |
| Model server down → review finishes with static findings, one warning line, no traceback | yes — real CLI run with no Ollama (2026-12-07) + unit test | pending |
| Stub-model UI test server + Playwright UI smoke test (`scripts/ui_test_server.py`, `scripts/ui_smoke.py`) | yes — 7 tabs, 5 report downloads, 0 console errors (2026-12-09); no screenshots kept from it | n/a (stub by design) |
| CLI: `--static-only --fail-on`, SARIF report, exit codes 0/1/2 | yes — real run on the Python sample (gate exit 1 on 2 verified high+ findings; `--fail-on none` exit 0; missing file exit 2; SARIF 2.1.0 with 6 results) | pending |
| Static-only benchmark final re-run (v2.0.0) | **measured**: unchanged from Day 3 (45% / 79%; held-out 25% / 62%; v1 82% / 84%) | pending |

| 2026-12-09 fixes: sort-direction rule, test contract check, risk escalation from static facts, unproven-finding settlement, no retry at the output cap, actual model on agent cards | yes (`tests/test_review_quality.py`, 11 tests incl. one end-to-end through the graph and sandbox) | pending (re-run `orders.py` on the laptop) |
| 2026-12-22 fixes: SQL patch rules, split test requests, fixed tool severities, critic dedup, 7B priority, parallel calls by VRAM | yes (`tests/test_orders_followup.py`, simulated Ollama) | pending (re-run `orders.py`, standard and deep) |
| 2026-12-23: fixes are only what was verified; repairs for eval, os.popen, os.system, unused values; `unittest` classes; unflushed temporary files | yes (`tests/test_cloud_run_followup.py` replays the answers of the nine-model run) | pending with real models |
| 2026-12-23: named hosts and local servers, GPU profiles, Ollama on another machine, Ollama cloud guard | yes, stand-in answers and one local stand-in server (`tests/test_model_choice.py`) | **pending: no real host and no profile above the laptop has been run** |
| 2026-12-23: description of a change, checks, commands, team memory, reuse of reviews | yes, stub of GitHub with real git (`tests/test_pr_features.py`) | **pending: not run on github.com** |
| 2026-12-23: GitLab merge requests, `--comment` | yes, stub of the hosts with real git (`tests/test_gitlab.py`) | **pending: not run on gitlab.com** |
| 2026-12-23: ShellCheck, hadolint, actionlint, yamllint | yes, the real programs (`tests/test_linters.py`); cppcheck itself has not been run | works without a model on any machine |

## How to validate on the laptop

```powershell
powershell -ExecutionPolicy Bypass -File scripts\check.ps1
powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1 -Quick
powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1
```
Paste the generated `evals\results\<date>.md` table into `docs/BENCHMARK_BASELINE.md` and mark the rows above.
