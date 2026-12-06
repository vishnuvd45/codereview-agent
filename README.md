# CodeReview Agent

**A multi-agent AI code reviewer for any language that runs on your own machine.** Static analysis tools (Ruff, Bandit, Semgrep and built-in rules) and four AI specialists review in parallel, AI-written tests run in an isolated sandbox to prove bugs, a critic removes noise, and a deterministic verifier rejects any claim the code does not support. It works three ways: a live web console, a command-line tool, and a GitHub App that reviews pull requests with one-click fix suggestions.

Runs free on local open-source models with [Ollama](https://ollama.com). It can also use any OpenAI-compatible API (Groq, Gemini, OpenRouter).

![CI](https://github.com/YOUR_USERNAME/codereview-agent/actions/workflows/ci.yml/badge.svg)

---

## Documentation

[Architecture](docs/ARCHITECTURE.md) · [Security](docs/SECURITY.md) · [Benchmark baseline](docs/BENCHMARK_BASELINE.md) ·
[Implementation plan](docs/IMPLEMENTATION_PLAN.md) · [Roadmap](docs/DEVELOPMENT_ROADMAP.md) · [Phase log](docs/PHASE_LOG.md) ·
[Hardware profile](docs/HARDWARE_PROFILE.md) · [Validation status](docs/VALIDATION_STATUS.md)

## Windows quick start (PowerShell)

Tuned for a 4 GB GPU + 16 GB RAM laptop. From the repo folder:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1        # venv, packages, models, self-test
powershell -ExecutionPolicy Bypass -File scripts\ollama-env.ps1   # one model in memory, one request at a time; then restart Ollama
powershell -ExecutionPolicy Bypass -File scripts\wsl-config.ps1   # Docker/WSL2 limited to 4 GB RAM (-MemoryGB 6 to change)
powershell -ExecutionPolicy Bypass -File scripts\check.ps1        # GPU, RAM, models, Docker, routing table
powershell -ExecutionPolicy Bypass -File scripts\run.ps1          # http://127.0.0.1:8000  (-Mode fast | standard | deep)
powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1    # 1.5B vs 3B vs 7B vs routed, same labelled files
```
CLI: `.\.venv\Scripts\python.exe cli.py path\to\file.py --mode fast`

## Review modes

| Mode | What runs | Typical model calls |
| --- | --- | --- |
| **Fast** | static analysis + one combined AI reviewer + verifier | 1 |
| **Standard** (default) | static analysis + code quality + only the specialists the file needs + tests + judge + critic + verified fixes | 3–6 (+0–3 fix calls) |
| **Deep** | everything, including a planner model | 6–8 (+0–3 fix calls) |

The supervisor picks agents from the code itself (no model call): a file with no SQL, shell, files, network,
crypto or auth code skips the security agent. The UI shows the agents and an estimate before you start.

## Why this is different from "send the diff to an LLM"

| Problem with single-prompt reviewers | What this project does |
| --- | --- |
| Too many vague or wrong comments | A **critic agent** merges duplicates and removes weak findings, then an **evidence verifier** (code, not AI) rejects claims the cited lines cannot support, for example "SQL injection" on a parameterized query |
| LLMs miss obvious issues | **Static analysis** (Ruff, Bandit, mypy, eslint, tsc, go vet, Semgrep, built-in rules; tools that are not installed are reported as unavailable) finds them deterministically, and the critic is not allowed to drop these facts |
| Claims with no proof | AI-written tests **actually run** in a Docker sandbox in **9 languages**. Failing tests become evidence on the comment |
| Reviews code in isolation | **Repository intelligence**: a symbol index and call graph (Python ast, tree-sitter or regex for JS/TS/Go/Java) give the agents the functions the file calls and the functions that call it, then hybrid RAG fills the rest, within a token budget. Secret files are never indexed |
| Locked to one vendor | **Providers**: Ollama (default, free, local), any OpenAI-compatible API, Anthropic and Gemini share one routing table, with a fallback provider, bounded retries, rate-limit handling and an explicit opt-in before code leaves your machine |
| One model does everything | **Specialists** (bugs, security, performance, tests) run **in parallel** with LangGraph, and each role can use a different model |
| Suggested fixes nobody checked | A **fix agent** writes a minimal patch for each verified finding; a **regression check** applies it to an isolated copy, re-runs the generated tests and static analysis before/after, and marks it **verified** only when the failing test passes and nothing new breaks (≤ 3 attempts, failures fed back). You approve or reject; nothing is written to your repository |
| Noise about style | A deterministic **code-quality agent** (radon complexity and maintainability, function size, dead code) reports only measured facts |
| "It seems to work" | An **eval suite** with planted bugs measures recall, precision and false alarms, and compares against a single-agent baseline |

## Architecture

```mermaid
flowchart LR
    A[PR webhook / Web UI / CLI] --> R[Retrieve<br/>RAG over repo]
    R --> ST[Static analysis<br/>ruff, bandit, semgrep, rules]
    R --> P[Planner]
    P --> B[Bug hunter]
    P --> S[Security]
    P --> F[Performance]
    P --> T[Test writer]
    T --> X[Sandbox<br/>9 languages, no network]
    B --> C[Critic]
    S --> C
    F --> C
    X --> C
    ST --> C
    C --> V[Evidence verifier<br/>rejects unsupported claims]
    V --> O[Review<br/>inline comments + proof + fixes]
```

- **LangGraph** state graph: the four branches fan out from the planner and join at the critic. Findings merge through a reducer.
- **Structured outputs**: every agent must answer in a Pydantic schema (enforced by Ollama's JSON-schema mode), validated and retried on failure.
- **Evidence first**: every final comment carries proof: a tool result (for example `bandit B324`), a failing test, or the code the claim is about. Facts from tools and failing tests can't be removed by the critic, and AI claims the code can't support are rejected with a reason you can see.
- **Fault tolerant**: if one agent fails, the review still finishes. If the critic fails, verified raw findings are shown with a note.
- **Live streaming**: every node reports progress through server-sent events, so the web UI shows the graph working in real time.

## Quick start (about 10 minutes)

### 1. Install the models (one time)
Install Ollama from https://ollama.com, then:
```bash
ollama pull qwen2.5-coder:1.5b
ollama pull qwen2.5-coder:3b
ollama pull qwen2.5-coder:7b
ollama pull nomic-embed-text
```
> Tip: to let the specialists really run at the same time on your GPU, set the environment variable `OLLAMA_NUM_PARALLEL=4` before starting Ollama.

### 2. Get the code
```bash
git clone https://github.com/YOUR_USERNAME/codereview-agent.git
cd codereview-agent
python -m venv venv
# Windows PowerShell:  venv\Scripts\activate
# macOS / Linux / WSL: source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # Windows: copy .env.example .env
```

Ruff and Bandit are installed by `pip install -r requirements.txt`. Semgrep is optional (Linux, macOS or WSL: `pip install semgrep`) and adds rules for JavaScript, TypeScript, Java, Go and PHP.

### 3. Docker for the test sandbox (required to run tests on untrusted code)
By default, generated tests run **only inside Docker**. If Docker is not running, tests are skipped and the review
continues. To run tests on your own code without Docker, set `SANDBOX_MODE=local` in `.env` (not isolated).

Install Docker Desktop and start it, then pull the sandbox images once (about 3 GB in total; pull only the languages you need):
```bash
docker pull python:3.11-slim
docker pull node:22-slim
docker pull eclipse-temurin:21-jdk
docker pull golang:1.23
docker pull ruby:3.3-slim
docker pull php:8.3-cli
docker pull gcc:14
```
Without Docker, tests run with the tools installed on your machine (python, node, javac, go, ruby, php, gcc), with a timeout.

### 4. Run
```bash
uvicorn app.main:app --port 8000
```
Open **http://localhost:8000**. The bar at the top shows the models, the sandbox mode and whether Ollama is ready. If something is missing, it tells you the exact command to fix it.

Press **Run review** on the sample file, or paste your own.

## Languages

Every language is reviewed by the planner, the specialists and the critic. For 9 languages the test writer's tests also **run** in the sandbox:

| Language | Sandbox image | Test style the agent writes |
| --- | --- | --- |
| Python | `python:3.11-slim` | `def test_x(): assert ...` |
| JavaScript | `node:22-slim` | `test("x", () => assert.strictEqual(...))` |
| TypeScript | `node:22-slim` | same as JavaScript (types are stripped) |
| Java | `eclipse-temurin:21-jdk` | `public static void testX()` with `Check.eq(...)` |
| Go | `golang:1.23` | standard `func TestX(t *testing.T)` |
| Ruby | `ruby:3.3-slim` | `test "x" do assert_equal ... end` |
| PHP | `php:8.3-cli` | `test('x', function () { assert_equal(...); })` |
| C | `gcc:14` | `TEST(x) { CHECK_EQ_INT(...); }` |
| C++ | `gcc:14` | `TEST(x) { CHECK(...); }` (exceptions count as failures) |

Other languages (Rust, C#, Kotlin, Swift and more) are still fully reviewed. Only the test run is skipped, and the agent graph shows the reason.

Each test has its own 3-second limit, so an infinite loop fails that test instead of hanging the review. Crashes (division by zero, null access, segfaults, panics) are reported as failures with the line number. Code that needs a library the sandbox doesn't have is labeled "environment problem, not a bug", so the critic does not report it.

## Using it

### Web console
Tabs: **Overview** (totals, severity distribution, times, test pass rate, tokens, fix verification rate, live
resources), **Code Review**, **Security Center** (verified security findings with CWE/OWASP), **Test Center**
(outcomes, stdout/stderr, exit code, duration), **Fix Center** (side-by-side and unified diff, before/after tests,
approve/reject), **Agent Monitoring** (model per agent, time, queue wait, tokens, fallbacks, errors, peak RAM/VRAM)
and **History** (search, filter, compare, export, re-run). Every review exports as **JSON, Markdown, HTML, SARIF 2.1.0
or PDF** (`GET /api/reviews/{id}/report?format=...`).
- Paste or **upload** a file and press **Run review** (Ctrl + Enter). Filter findings by severity and confidence.
- Watch the **agent graph** and the **live trace** as each agent works.
- Each comment shows **evidence** and a **suggested fix**. **Apply fix** edits the code in place. **Re-run on fixed code** reviews it again.
- The **Fixes** card lists each patch as a unified diff with its status (**verified**, **unverified** or
  **failed**), the evidence (which failing test now passes, any new finding or broken test), the regression risk and
  the number of attempts. **Approve** / **Reject** records your decision (API: `GET /api/reviews/{id}/fixes`,
  `POST /api/reviews/{id}/fixes/{fix_id}/approve|reject`). Approval never writes to your repository.
- **Repo folder** (optional): point at a local repo to give the agents related code through RAG.
- **History** keeps every review (SQLite by default, Postgres optional). Reviews are queued and run one at a time
  by default; the full REST API (findings, tests, fixes, approvals, feedback, metrics, readiness) is listed at `/docs`
  and in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#5-backend-and-api).

### Command line
```bash
python cli.py path/to/file.py
python cli.py path/to/file.py --repo .     # with RAG context
python cli.py path/to/file.py --json       # JSON output
python cli.py $(git diff --name-only origin/main) --static-only --fail-on high   # CI quality gate, no model
python cli.py app.py --report pdf --output review.pdf   # report: json | md | html | sarif | pdf
```

Exit code 1 means the quality gate blocked: a **verified** finding (tool- or test-proven) at or above `--fail-on`
(default `GATE_SEVERITY=high`; `none` never blocks). Unverified AI claims never fail the gate.

### GitHub App (reviews every pull request)
1. Expose your local server: go to https://smee.io, start a channel, then run
   `npx smee-client --url https://smee.io/YOUR_CHANNEL --target http://localhost:8000/webhook`
2. GitHub → Settings → Developer settings → GitHub Apps → **New GitHub App**
   - Webhook URL: your smee URL. Webhook secret: a long random string.
   - Repository permissions: **Pull requests: Read & write**, **Contents: Read-only**; optional **Checks: Read & write**
     (check run with the quality gate) or **Commit statuses: Read & write** (fallback). Nothing else is needed.
   - Subscribe to: **Pull request**
3. Create it, **generate a private key** (save as `private-key.pem` in the project folder), and **install** it on a repo.
4. In `.env` set `GITHUB_APP_ID`, `GITHUB_PRIVATE_KEY_PATH=./private-key.pem`, `GITHUB_WEBHOOK_SECRET`, then restart.

Open a PR. The bot fetches the PR commit, queues one review per changed file (up to 5, same queue as the web UI, so
only one review uses the GPU at a time), keeps findings on **changed lines** (`PR_REVIEW_SCOPE=changed`), and posts
inline comments with GitHub **suggestion blocks**. On later pushes it adds only comments that are not already on the PR
and **edits its one summary comment** instead of adding another. Redelivered webhooks (`X-GitHub-Delivery`) and a
second event for the same commit are ignored. A check run (or commit status) reports the quality gate. The bot never
approves, merges or pushes. Details: [docs/CI_AND_GITHUB.md](docs/CI_AND_GITHUB.md).

## Evaluation

`evals/` has 12 files with 33 planted bugs (logic, security, performance, quality), clean files to measure false alarms, and **traps**: correct code that weak reviewers wrongly flag (a parameterized query called "SQL injection", a loop of numbers called "sensitive data"). Hitting a trap counts as a **hallucination**.

```bash
python evals/run_evals.py              # full pipeline
python evals/run_evals.py --compare    # full vs no-critic vs single-agent vs static-only
```
A comment counts as correct only if it is within 2 lines of a planted bug **and** talks about that issue.

Measured without any model (deterministic, reproducible):

| Mode | Recall | Precision | Hallucinations | False alarms on clean files |
| --- | ---: | ---: | ---: | ---: |
| static-only | 79% | 86% | 0 | 1 |

**Run the full pipeline on your machine and add your numbers:**

| Mode | Recall | Precision | F1 | Hallucinations | False alarms on clean files | Avg s/file |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| full | _run it_ | | | | | |
| no-critic | | | | | | |
| single | | | | | | |

The `bank_service` case reproduces a real failed run (10 target issues, 2 traps). A replay of that run, with the AI making the same mistakes, is part of the test suite: the final review finds 10/10 issues with 0 hallucinations, and all 4 failing tests are attached as proof.

## Speed and memory

Each agent gets a model by task difficulty: 1.5B for planning and judging, 3B for everyday analysis, 7B only for test
writing, fixes and security review of risky code (details in [docs/HARDWARE_PROFILE.md](docs/HARDWARE_PROFILE.md)).
By default one model call runs at a time, calls are grouped by model, the previous model is unloaded before another
loads, the context starts at 4096 tokens, and out-of-memory errors fall back to a smaller model (logged, never hidden).
Repeated prompts and unchanged files come from a cache. Live CPU/RAM/GPU/VRAM is shown in the header and saved per review.

On a bigger GPU, raise `LLM_MAX_CONCURRENCY` and `OLLAMA_NUM_PARALLEL` to run agents in parallel.

## Configuration

Everything is in `.env` (see `.env.example`):

| Setting | Default | What it does |
| --- | --- | --- |
| `LLM_PROVIDER` | `ollama` | `ollama` (local, free), `openai` (any OpenAI-compatible API), `anthropic` or `gemini` |
| `ALLOW_HOSTED_CODE` | `false` | Explicit opt-in before code is sent to a hosted provider (reviews refuse to start without it) |
| `LLM_FALLBACK_PROVIDER` | — | Second provider used when the first fails, e.g. `ollama` behind a hosted API |
| `LLM_RETRIES`, `LLM_RETRY_MAX_WAIT` | `2`, `30` | Bounded retries for hosted calls; longest `Retry-After` honoured |
| `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY` | — | Keys (only in `.env`; sent in headers, redacted from logs, never returned by the API) |
| `<PROVIDER>_MODEL_<TIER>` | see `.env.example` | What small / medium / large mean for that provider |
| `MODEL_SMALL`, `MODEL_MEDIUM`, `MODEL_LARGE` | 1.5B, 3B, 7B | What each routing tier means |
| `MODEL_<AGENT>` / `ROUTE_<MODE>_<AGENT>` | — | Pin an agent to a model, or change its tier (agents: planner, single, bug, security, performance, tests, critic, judge, fix) |
| `LLM_MAX_CONCURRENCY` | `1` | Model calls at the same time |
| `LLM_CTX_START`, `LLM_NUM_CTX`, `LLM_NUM_CTX_LARGE` | 4096, 8192, 8192 | Context start and caps |
| `OLLAMA_KEEP_ALIVE`, `OLLAMA_KEEP_ALIVE_LARGE` | `5m`, `2m` | How long models stay loaded |
| `MODEL_FALLBACK`, `MIN_FREE_RAM_GB_LARGE`, `MIN_FREE_VRAM_MB` | on, 4, 300 | Smaller model on OOM or low memory |
| `LLM_CACHE`, `REVIEW_CACHE` | on | Reuse answers / whole reviews |
| `SANDBOX_MODE` | `docker` | `docker` (isolated), `local` (your own trusted code only), `off` |
| `SANDBOX_MEMORY`, `SANDBOX_CPUS` | `512m`, `1` | Test container limits |
| `SANDBOX_TMPFS`, `SANDBOX_MAX_FILE_MB`, `SANDBOX_MAX_OUTPUT_KB` | `256m`, `50`, `200` | Artifact limits: writable /tmp size, largest file, captured output |
| `SANDBOX_SECCOMP` | `default` | Docker's default seccomp profile, or a path to a stricter JSON profile (`unconfined` is refused) |
| `RAG_ENABLED`, `RAG_TOP_K` | `true`, `4` | Repo context retrieval |
| `REPO_CONTEXT_CHARS` | `6000` | Budget for cross-file context in prompts (about 1,500 tokens) |
| `REPO_INDEX_TREE_SITTER` | `true` | Use tree-sitter for JS/TS/Go/Java when `tree-sitter-language-pack` is installed (regex otherwise) |
| `FIX_MAX_FINDINGS`, `FIX_MAX_ITERATIONS` | `3`, `3` | Verified findings that get a patch, and attempts per patch |
| `QUALITY_MAX_CC`, `QUALITY_MIN_MI`, `QUALITY_MAX_FUNC_LINES` | `10`, `20`, `60` | Code-quality thresholds |
| `DB_PATH` / `DATABASE_URL` | `data/reviews.db` / — | SQLite file, or a Postgres URL (`postgresql+psycopg://...`, needs `psycopg[binary]`) |
| `DB_AUTO_MIGRATE` | `true` | Run Alembic migrations on first use (`alembic upgrade head` by hand otherwise) |
| `JOB_BACKEND`, `REVIEW_WORKERS`, `JOB_MAX_QUEUE` | `inprocess`, `1`, `50` | Review queue; `redis` (+ `REDIS_URL`, `python -m app.worker`) is optional |
| `API_KEYS`, `AUTH_LOCALHOST_BYPASS` | —, `true` | Optional API keys (`X-API-Key`); this machine needs none by default |
| `RATE_LIMIT_PER_MINUTE`, `RATE_LIMIT_REVIEWS_PER_MINUTE` | `300`, `20` | Per-client limits (0 = off) |
| `RETENTION_DAYS` | `0` | Delete reviews older than this at startup (0 = keep) |
| `GATE_SEVERITY` | `high` | Quality gate threshold for verified findings (`none` = never block) |
| `PR_REVIEW_SCOPE`, `PR_REVIEW_TIMEOUT`, `GITHUB_CHECK_RUNS` | `changed`, `3600`, `true` | PR bot: changed lines or whole file, wait limit, check run / commit status |

A fast hosted demo with a free tier, for example Groq:
```
LLM_PROVIDER=openai
OPENAI_BASE_URL=https://api.groq.com/openai/v1
OPENAI_API_KEY=...
MODEL_DEFAULT=llama-3.3-70b-versatile   # used for every tier unless MODEL_SMALL/MEDIUM/LARGE are set
RAG_ENABLED=false
```

## Project structure

```
app/            FastAPI server: routers (app/api), job queue, SQLAlchemy store + Alembic (migrations/), auth, GitHub webhook
core/graph.py   LangGraph pipeline (nodes, fan-out/fan-in, cancel, timings)
core/prompts.py Prompts for every agent
core/llm.py     Ollama + OpenAI-compatible clients with schema validation, retries, timing (queue vs generate)
core/static.py  Ruff, Bandit, Semgrep and built-in rules (deterministic findings)
core/verify.py  Evidence verifier, protected facts, test-to-finding linking, verified summary
core/rag.py     AST chunking, embeddings with cache, hybrid retrieval
core/sandbox.py Test runner for 9 languages: Docker or local, limits, timeouts, result parsing
sandbox/        Test harnesses that run inside the sandbox (one per language)
web/            Web console (plain HTML/CSS/JS, no build step)
evals/          Dataset with planted bugs + scoring script
tests/          49 tests: graph, parallelism, sandbox in 9 languages, static analysis, verifier, bad-run replay, RAG, API, webhook, evals
cli.py          Command-line reviewer
```

## Tests

```bash
pytest -q
```
Tests use a stand-in model, so they run in seconds without Ollama. CI runs them on every push.

## Security notes
- The webhook checks GitHub's HMAC signature. The app token is read-only for code.
- AI-written tests run in a container with **no network**, limited memory, CPU and processes, and a read-only file system.
- Secrets are never committed (`.env` and `*.pem` are git-ignored), and secret-like environment variables are not passed to local test runs.

## Troubleshooting

| Message | Fix |
| --- | --- |
| "Ollama is not reachable" | Open the Ollama app, or run `ollama serve` |
| "Missing models" | Run the `ollama pull ...` command shown in the bar |
| Reviews are slow | Use a smaller model for planner/tests (`MODEL_PLANNER=qwen2.5-coder:3b`), set `OLLAMA_NUM_PARALLEL=4`, or use a hosted provider |
| Sandbox shows `local` | Start Docker Desktop to get the isolated sandbox |
| "No tests for go, c, ..." | Start Docker Desktop (and pull the images above), or install that language's tools |
| Tests show "load file: ModuleNotFoundError" | The file imports a package that isn't in the sandbox image; the critic treats this as an environment issue, not a bug |

## License
MIT
