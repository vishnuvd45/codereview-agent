# Observability

Everything runs inside the app process. Nothing extra has to be installed or started for local use; Prometheus,
Grafana and an OpenTelemetry collector are optional (see [DEPLOYMENT.md](DEPLOYMENT.md), `monitoring` profile).

Code: `core/observability.py`. Hooks: `core/graph.py` (review and agent spans, agent latency, review metrics),
`core/llm.py` (model calls, retries, fallbacks, model switches, LLM cache), `app/runs.py` (requests, queue time,
final status, correlation id per review), `app/main.py` (`/metrics`, request correlation id), `app/api/reviews.py`
(feedback).

## Endpoints

| Path | What |
| --- | --- |
| `GET /metrics` | Prometheus text format. `METRICS_ENABLED=false` turns it off (404). Open like the probes (no API key); it contains counts and model names only, never code. |
| `GET /healthz`, `GET /api/healthz` | Liveness: the process answers. |
| `GET /readyz`, `GET /api/ready` | Readiness: database at the latest migration and job queue usable (503 otherwise). The model server is reported but does not fail readiness: static analysis works without it. |
| `GET /api/health` | Configuration, model availability, and `observability` (metrics path, tracing state, log format). |

## Metrics

| Metric | Labels | Meaning |
| --- | --- | --- |
| `cra_review_requests_total` | source, mode | reviews accepted into the queue |
| `cra_review_rejected_total` | reason | queue full / submit error |
| `cra_reviews_finished_total` | status | done / error / cancelled |
| `cra_review_duration_seconds` | mode | end-to-end pipeline time (histogram; P50/P95 via `histogram_quantile`) |
| `cra_review_queue_seconds` | | time waiting in the queue |
| `cra_agent_duration_seconds`, `cra_agent_executions_total` | agent, status | latency and count per agent (graph node) |
| `cra_llm_calls_total` | role, model, provider | **model used per agent** |
| `cra_llm_tokens_total` | model, kind | prompt / output tokens |
| `cra_model_failures_total` | role, provider | model calls that failed after retries and fallbacks |
| `cra_llm_retries_total` | provider, model | retried requests (timeouts, 429, 5xx, invalid JSON) |
| `cra_model_fallbacks_total` | role, kind | oom (7B → 3B → 1.5B), skipped (low RAM/VRAM pre-check), provider |
| `cra_model_switches_total` | | a different model had to be loaded (each one costs a reload on a 4 GB GPU) |
| `cra_cache_total` | cache (llm, review), result (hit, miss) | cache hits and misses |
| `cra_tool_failures_total` | tool | static / quality tools that failed |
| `cra_sandbox_runs_total` | outcome | executed / no_tests_executed / failed / skipped (test execution rate = executed ÷ all) |
| `cra_tests_total` | result | collected / executed / passed / failed generated tests |
| `cra_fixes_total` | status | verified / failed / unverified (fix success rate = verified ÷ all) |
| `cra_feedback_total` | verdict | human feedback on findings |
| `cra_queue_length` | state | queued / running (read at scrape time) |
| `cra_review_peak_ram_gb`, `cra_review_peak_vram_mb` | | peaks of the last review, from `core/resources.py` (absent until measured; no GPU → never set) |
| `cra_peak_ram_gb_max`, `cra_peak_vram_mb_max` | | highest review peak since start |

Example PromQL: `histogram_quantile(0.95, sum by (le) (rate(cra_review_duration_seconds_bucket[1h])))`,
`sum(rate(cra_cache_total{result="hit"}[1h])) / sum(rate(cra_cache_total[1h]))`.

## Logs

`LOG_FORMAT=json` (default) writes one JSON object per line: `ts`, `level`, `logger`, `msg`, `correlation_id`, extra
fields (for example `review_id`, `status`, `seconds`). `LOG_FORMAT=text` keeps the classic one-line format (also
redacted, correlation id appended).

- Correlation id: each HTTP request uses the caller's `X-Request-ID` (or `X-Correlation-ID`) when it is a short safe
  token, otherwise a new id; it is returned in the `X-Request-ID` response header. A review job uses its review id, so
  every log line and span of that review (worker threads included) carries it.
- Redaction: configured API keys and webhook secret (exact values), `key=value` credentials (api_key, token,
  password, secret, authorization...), bearer/basic tokens, well-known key formats (`sk-...`, `ghp_...`, `AKIA...`,
  `AIza...`, Slack tokens), PEM private keys, passwords in database / Redis URLs. Fields that hold code (`code`,
  `prompt`, `patch`, `diff`, `tests`, `replacement`, ...) are replaced by `[redacted N chars]`. Messages are capped at
  2000 characters. The pipeline never logs prompts or source code.

## Tracing (optional)

Off by default (no-op objects, no dependency). To turn it on:

```powershell
pip install opentelemetry-sdk opentelemetry-exporter-otlp-proto-http
$env:OTEL_ENABLED="true"; $env:OTEL_EXPORTER_OTLP_ENDPOINT="http://localhost:4318"
# or, without a collector: $env:OTEL_EXPORTER="console"
```

Spans: `review` (mode, language, lines, findings, tokens, cached, model switches) → `agent.<node>` (status,
duration, model) → `llm.generate` (role, provider, model requested and used, cached, tokens). Span attributes hold
names and counts only, never code.

## Cost

`/metrics` and the JSON formatter run in the app process (one small pure-Python dependency, `prometheus-client`);
tracing is a no-op unless enabled. No extra container or memory budget is needed for the default deployment. The
memory cost of the optional Prometheus / Grafana containers is listed in [DEPLOYMENT.md](DEPLOYMENT.md).
