# Implementation plan

This plan follows the master prompt's order of priority (P0 → P4) and its rule: small, tested steps; nothing is
claimed complete without tests; blocked work is reported, not faked.

## Phase 1 assessment (2026-12-04)

**Existing functionality (kept):** LangGraph pipeline; Ollama/OpenAI-compatible clients with schema-enforced JSON;
planner + bug/security/performance specialists + test writer + critic; RAG; Ruff/Bandit/Semgrep/rules; evidence
verifier; 9-language sandbox; live trace UI; history; GitHub App bot; evals; CLI; CI.

**Critical problems found (from the 132-line benchmark and code inspection):** see the 16 problems in
[BENCHMARK_BASELINE.md](BENCHMARK_BASELINE.md). Technical debt: graph module mixing orchestration and policy (now split
into `policy.py`, `supervisor.py`, `testcheck.py`); no severity policy; local execution fallback; tests could not
patch module state; failing tests treated as proof.

**Phase 1 delivered (P0):**

| Change | Files |
| --- | --- |
| Finding schema: id, category, confidence, status, rule id, CWE, OWASP, quote | `core/models.py` |
| Quote-based line anchoring; missing quotes rejected | `core/agents.py`, `core/verify.py` |
| Severity policy (critical…info), CWE/OWASP table, merge risk from confirmed/supported only | `core/policy.py` |
| Static fixes: no secret FP in SQL; UNIQUE constraints; quadratic loops | `core/static.py` |
| Test validation, repair loop (≤2), outcome classes, judge | `core/testcheck.py`, `core/graph.py`, `core/prompts.py` |
| Non-zero exit codes; pytest shim | `sandbox/*` |
| Supervisor + fast/standard/deep modes; `/api/estimate` | `core/supervisor.py`, `app/main.py` |
| Critic restore of supported findings; counts breakdown | `core/graph.py` |
| Docker-only default; hardened containers; bounded output | `core/sandbox.py` |
| UI: mode picker + estimate, severity/status/CWE badges, test outcomes, counts | `web/` |
| 14 regression tests (2 planned skips) | `tests/test_regressions.py` |

**Remaining limitations after Phase 1:** inference time and tokens need a new laptop measurement; repo-level
reasoning and fix verification are not built; no auth on the API.

## Next phases

See [DEVELOPMENT_ROADMAP.md](DEVELOPMENT_ROADMAP.md). Progress is logged per run in [PHASE_LOG.md](PHASE_LOG.md).
