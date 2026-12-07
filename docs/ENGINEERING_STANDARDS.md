# Engineering standards audit (Phase 15)

Audit of master prompt section 29 and the Day 4 checklist, run 2026-12-07. Each row says what was checked, what was
found, what was changed, and the test that keeps it from regressing (`tests/test_standards.py` unless noted).

| Standard | Finding | Action | Enforced by |
| --- | --- | --- | --- |
| `ruff check .` clean | clean with the project rules (pyproject.toml) | none | CI lint job |
| Type hints on public functions | 64 public functions in `app/`, `core/`, `cli.py` lacked parameter or return annotations (API endpoints, prompt builders, graph nodes, GitHub bot) | all annotated (LangGraph nodes take `RunnableConfig`; PyGithub objects via `TYPE_CHECKING`) | `test_every_public_function_is_fully_annotated` (AST check) |
| Dependency pinning / lockfile | `requirements.txt` said `ruff>=0.6`, the lock had ruff 0.17.6, CI and the benchmark used 0.16.9 — three different linters | ruff pinned to 0.16.9 in `requirements.txt`; lock regenerated (only the ruff line changed) | `test_requirements_are_pinned_and_satisfied_by_the_lock` (every spec satisfied by the lock; CI ruff == lock ruff) |
| Bounded retries and loop limits | Graph is a DAG; test repair ≤ 2, fix attempts clamped 1–3, retries clamped 0–5 — but `FIX_MAX_FINDINGS`, `SANDBOX_TIMEOUT`, `RAG_TOP_K`, `LLM_MAX_CONCURRENCY`, `LLM_TIMEOUT`, `LLM_RETRY_MAX_WAIT`, context sizes, `JOB_MAX_QUEUE`, `MAX_PR_FILES`, `REPO_CONTEXT_CHARS` accepted any value (e.g. `FIX_MAX_FINDINGS=500` → hundreds of 7B calls) | `_bounded()` clamps in `app/config.py` | `test_loop_and_budget_settings_are_bounded` |
| Input validation on every endpoint | `/api/estimate` had no size limit on `code` and no mode check; path ids (`run_id`, `fix_id`, `finding_id`) and filter strings had no format/length limits; `repo_path` unbounded; `rerun?mode=` unchecked until deep in the call | ids must match `^[A-Za-z0-9_.-]{1,64}$`; filters ≤ 200 chars; estimate code ≤ 60,000 chars; modes are a `Literal`; `repo_path` ≤ 1000 chars | `test_invalid_input_is_rejected_before_any_work` (11 cases → 422) |
| No unsafe defaults | Verified: `SANDBOX_MODE=docker`, `LLM_MAX_CONCURRENCY=1`, `REVIEW_WORKERS=1`, `UNLOAD_ON_SWITCH`, Ollama provider, `ALLOW_HOSTED_CODE=false`, default seccomp, gate `high`; `ollama-env.ps1` sets `NUM_PARALLEL=1`, `MAX_LOADED_MODELS=1`; compose default = app only | none needed | `test_safe_defaults`, `tests/test_deployment.py` |
| No auto-merge; approval required for patches | GitHub bot posts only `event="COMMENT"`; no merge/commit/push calls; fix decision endpoint opens no files | none needed | `test_github_bot_only_comments_never_approves_or_merges`, `test_fix_approval_never_writes_files`, `tests/test_api.py` |
| Secrets never logged | JSON and text formatters redact keys, tokens, private keys and DB/Redis URL passwords; the worker logged `REDIS_URL` raw (redacted only by the formatter) | explicit `redact_text` on the worker's Redis URL | `test_secrets_are_redacted_from_logs` (both formatters + `/api/health`) |
| Structured, validated model output | every agent has a Pydantic schema; invalid JSON / schema errors are retried within the bounded count, then the agent fails without crashing the review | none needed | `tests/test_units.py`, `tests/test_providers.py` |
| Untrusted code not run on the host by default | Docker-only default; without Docker tests are skipped | none needed | `tests/test_regressions.py::test_14*` |
| Security scan | `bandit -ll -ii` on `app core cli.py`: no issues | none | CI security job |

## Known, accepted gaps

- **mypy is not a gate.** `mypy app core cli.py --ignore-missing-imports` reports 45 errors, all type-narrowing
  (string values assigned to `Literal` fields, variables reused with another type, `object` from untyped dicts). None
  is a runtime bug found by the test suite; fixing them means touching working pipeline code for no behaviour change,
  so they are left for a dedicated typing pass.
- Private helpers (`_name`) are not required to be annotated; most are.
- `repo_path` must be a folder on the server. With API keys enabled only authenticated clients can use it, and the
  secret-file deny-list applies; there is no allow-list of folders.
