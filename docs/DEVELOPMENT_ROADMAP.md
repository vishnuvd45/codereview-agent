# Development roadmap

Schedule: 4 automated runs, one per day. Each run implements its phases in order, runs the full test suite,
commits each phase separately, pushes, and appends results to [PHASE_LOG.md](PHASE_LOG.md).
A phase is marked done only when its tests pass. Blockers (no Docker daemon, no GPU, no external service) are
written down and the run continues with independent work.

| Day | Phases | Scope (what "done" means) |
| --- | --- | --- |
| 0 (done) | 1 | P0 reliability: evidence, tests, severity, sandbox, modes (see IMPLEMENTATION_PLAN.md) |
| 1 (done) | 2, 3, 4, 5 | **2** Fix agent + regression validation (patch in a copy, re-run tests + static, verified/failed, ≤3 iterations), Code Quality agent (radon complexity, dead code), test generation improvements. **3** Static engine per language (mypy, radon, go vet, eslint/tsc when installed; tools reported unavailable otherwise), common schema; repository intelligence: tree-sitter or AST symbol index, imports, call graph, incremental file-hash cache, secret-file deny-list, cross-file retrieval. **4** Sandbox: run captured stats (duration, counts), seccomp default documented, artifact limits, sandbox threat model doc. **5** Providers: Anthropic + Gemini adapters next to Ollama/OpenAI-compatible, per-agent routing table, fallbacks, retries, rate-limit handling, explicit opt-in before sending code to hosted providers |
| 2 (done) | 6, 7, 8, 9 | **6** Backend: services split, background job queue (in-process with optional Redis), Postgres via SQLAlchemy with SQLite default, Alembic migrations, API key auth + rate limiting, endpoints for findings/tests/fixes/approve/metrics. **7** GitHub: changed-lines-only review, duplicate delivery handling, no duplicate comments, check runs, commit status; CI: lint, security scan, tests, Docker build, benchmark job, quality gate on verified findings only. **8** Dashboard: Overview, Code Review, Security Center, Test Center, Fix Center (diff + approve/reject), Agent Monitoring, History (search, filter, export, re-run). **9** Reports: JSON, Markdown, HTML, SARIF, PDF |
| 3 (done) | 10, 11, 12, 13 | **10** OpenTelemetry traces, Prometheus metrics endpoint, structured JSON logs with correlation ids and redaction, readiness endpoint. **11** Benchmark: ≥50 labelled cases (Python, JS, TS, Java, Go; SQL, auth, financial, perf, concurrency, leaks, multi-file, prompt injection), dev/held-out split, comparison of 6 configurations, P50/P95 latency, tokens. **12** Feedback: accept/reject/false positive/severity change stored and shown; used in evals, not for automatic retraining. **13** Docker Compose (backend, worker, Postgres, Redis, Ollama, Prometheus, Grafana), CPU and GPU profiles, health checks, setup scripts, backup and cloud deployment docs |
| 4 (done) | 14, 15, 16 + final | **14** README rewrite with real results, Mermaid diagrams, screenshots list, demo script (3–5 min), resume description, interview preparation. **15/16** Standards audit: type hints, ruff clean, dependency pinning, bounded retries, no unsafe defaults; final full regression, update every doc with measured results and remaining limitations |

## Expected blockers in automated runs

- No Docker daemon in the build environment: Docker-dependent tests are skipped there and must be run on the laptop.
- No GPU / no Ollama: model quality and latency must be measured on the laptop (`python evals/run_evals.py --compare`).
- Postgres/Redis may not be installable: SQLite and in-process queue remain the default; the Postgres path is tested
  only if a server is available.
