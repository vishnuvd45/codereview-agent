"""Observability: Prometheus metrics, optional OpenTelemetry tracing, structured JSON logs.

Everything here is cheap and local by default:
- Metrics live in this process (prometheus_client) and are served at GET /metrics. No Prometheus server needed;
  scrape it only if you start the optional `monitoring` compose profile.
- Tracing is a no-op unless OTEL_ENABLED=true AND the opentelemetry packages are installed. Exporter:
  OTEL_EXPORTER=otlp (needs opentelemetry-exporter-otlp-proto-http, OTEL_EXPORTER_OTLP_ENDPOINT) | console.
- Logs: LOG_FORMAT=json (default) writes one JSON object per line with a correlation id; LOG_FORMAT=text keeps
  the classic format. Credentials are masked and source code / prompts / patches are never written to logs.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily

# ---------------------------------------------------------------- correlation ids

_CORRELATION: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="")


def new_id() -> str:
    return uuid.uuid4().hex[:16]


def correlation_id() -> str:
    return _CORRELATION.get()


def set_correlation_id(value: str) -> contextvars.Token:
    return _CORRELATION.set(_clean_id(value))


def reset_correlation_id(token: contextvars.Token) -> None:
    _CORRELATION.reset(token)


def _clean_id(value: str) -> str:
    """Accept a caller's X-Request-ID only if it is short and harmless (it ends up in logs and headers)."""
    value = (value or "").strip()
    return value[:64] if re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", value) else new_id()


@contextlib.contextmanager
def correlation(value: str) -> Iterator[str]:
    token = set_correlation_id(value)
    try:
        yield correlation_id()
    finally:
        reset_correlation_id(token)


# ---------------------------------------------------------------- metrics

REGISTRY = CollectorRegistry(auto_describe=True)
_LAT = (0.05, 0.25, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1200)

REVIEW_REQUESTS = Counter("cra_review_requests_total", "Review requests accepted into the queue",
                          ["source", "mode"], registry=REGISTRY)
REVIEW_REJECTED = Counter("cra_review_rejected_total", "Review requests refused (queue full or error on submit)",
                          ["reason"], registry=REGISTRY)
REVIEWS_FINISHED = Counter("cra_reviews_finished_total", "Reviews finished, by final status", ["status"],
                           registry=REGISTRY)
REVIEW_SECONDS = Histogram("cra_review_duration_seconds", "End-to-end review time (pipeline only, without queue)",
                           ["mode"], buckets=_LAT, registry=REGISTRY)
QUEUE_SECONDS = Histogram("cra_review_queue_seconds", "Time a review waited in the queue", buckets=_LAT,
                          registry=REGISTRY)
AGENT_SECONDS = Histogram("cra_agent_duration_seconds", "Time of one agent (graph node) execution",
                          ["agent", "status"], buckets=_LAT, registry=REGISTRY)
AGENT_RUNS = Counter("cra_agent_executions_total", "Agent (graph node) executions", ["agent", "status"],
                     registry=REGISTRY)
LLM_CALLS = Counter("cra_llm_calls_total", "Model calls per agent role and model (model per agent)",
                    ["role", "model", "provider"], registry=REGISTRY)
LLM_TOKENS = Counter("cra_llm_tokens_total", "Tokens used, by model and kind (prompt | output)",
                     ["model", "kind"], registry=REGISTRY)
LLM_FAILURES = Counter("cra_model_failures_total", "Model calls that failed after retries and fallbacks",
                       ["role", "provider"], registry=REGISTRY)
LLM_RETRIES = Counter("cra_llm_retries_total", "Retried model requests (timeouts, 429, 5xx, invalid JSON)",
                      ["provider", "model"], registry=REGISTRY)
FALLBACKS = Counter("cra_model_fallbacks_total", "Fallbacks to a smaller model or another provider",
                    ["role", "kind"], registry=REGISTRY)
MODEL_SWITCHES = Counter("cra_model_switches_total", "Times a different model had to be loaded", registry=REGISTRY)
CACHE = Counter("cra_cache_total", "Cache lookups", ["cache", "result"], registry=REGISTRY)
TOOL_FAILURES = Counter("cra_tool_failures_total", "Static / quality tools that failed during a review", ["tool"],
                        registry=REGISTRY)
SANDBOX_RUNS = Counter("cra_sandbox_runs_total", "Generated-test sandbox runs, by outcome "
                       "(executed | no_tests_executed | failed | skipped)", ["outcome"], registry=REGISTRY)
TESTS = Counter("cra_tests_total", "Generated tests, by result (collected | executed | passed | failed)",
                ["result"], registry=REGISTRY)
FIXES = Counter("cra_fixes_total", "Fix suggestions, by verification status (verified | failed | unverified)",
                ["status"], registry=REGISTRY)
FEEDBACK = Counter("cra_feedback_total", "Human feedback on findings", ["verdict"], registry=REGISTRY)
PEAK_RAM = Gauge("cra_review_peak_ram_gb", "Peak system RAM used during the last review (GB)", registry=REGISTRY)
PEAK_VRAM = Gauge("cra_review_peak_vram_mb", "Peak GPU memory used during the last review (MB)", registry=REGISTRY)
MAX_RAM = Gauge("cra_peak_ram_gb_max", "Highest review peak RAM since start (GB)", registry=REGISTRY)
MAX_VRAM = Gauge("cra_peak_vram_mb_max", "Highest review peak VRAM since start (MB)", registry=REGISTRY)


class _QueueCollector:
    """Queue length is read at scrape time, so it is never stale."""

    def __init__(self):
        self.source = None  # callable -> dict with queued / running

    def collect(self):
        if self.source is None:
            return
        try:
            st = self.source() or {}
        except Exception:
            return
        g = GaugeMetricFamily("cra_queue_length", "Reviews waiting or running", labels=["state"])
        for state, key in (("queued", "waiting"), ("running", "running")):
            if isinstance(st.get(key), int | float):
                g.add_metric([state], st[key])
        yield g


_QUEUE = _QueueCollector()
REGISTRY.register(_QUEUE)


def set_queue_source(fn: Callable[[], dict]) -> None:
    _QUEUE.source = fn


def metrics_text() -> bytes:
    return generate_latest(REGISTRY)


def _safe(fn, *a, **kw) -> None:
    """Metrics must never break a review."""
    try:
        fn(*a, **kw)
    except Exception:  # pragma: no cover - defensive
        logging.getLogger(__name__).debug("metric update failed", exc_info=True)


def observe_agent(agent: str, status: str, seconds: float) -> None:
    def do():
        AGENT_SECONDS.labels(agent, status).observe(seconds)
        AGENT_RUNS.labels(agent, status).inc()
    _safe(do)


def observe_review(review: Any) -> None:
    """Called once per finished pipeline run (run_review). Reads only counts, never code."""
    def do():
        if getattr(review, "cached", False):
            return  # counted as a review cache hit in run_review; no model work happened
        REVIEW_SECONDS.labels(review.mode or "standard").observe(review.seconds or 0.0)
        for role, u in (review.usage or {}).items():
            model = u.get("model") or "unknown"
            calls = u.get("calls") or 0
            if calls:
                LLM_CALLS.labels(role, model, u.get("provider") or "").inc(calls)
            if u.get("prompt_tokens"):
                LLM_TOKENS.labels(model, "prompt").inc(u["prompt_tokens"])
            if u.get("output_tokens"):
                LLM_TOKENS.labels(model, "output").inc(u["output_tokens"])
            for fb in u.get("fallbacks") or []:
                FALLBACKS.labels(role, "provider" if fb.startswith("provider") else
                                 "skipped" if "skipped" in fb else "oom").inc()
        for tool, st in (review.tool_status or {}).items():
            if str(st).startswith("failed"):
                TOOL_FAILURES.labels(tool).inc()
        _observe_sandbox(review)
        for fx in review.fixes or []:
            FIXES.labels(fx.status).inc()
        res = review.resources or {}
        if res.get("ram_peak_gb") is not None:
            PEAK_RAM.set(res["ram_peak_gb"])
            MAX_RAM.set(max(res["ram_peak_gb"], MAX_RAM._value.get()))
        if res.get("vram_peak_mb") is not None:
            PEAK_VRAM.set(res["vram_peak_mb"])
            MAX_VRAM.set(max(res["vram_peak_mb"], MAX_VRAM._value.get()))
    _safe(do)


def _observe_sandbox(review: Any) -> None:
    st = review.sandbox_stats or {}
    if not review.test_source and not st:
        return
    if review.sandbox_mode == "off":
        SANDBOX_RUNS.labels("skipped").inc()
        return
    for k in ("collected", "executed", "passed", "failed"):
        if isinstance(st.get(k), int) and st[k]:
            TESTS.labels(k).inc(st[k])
    if st.get("error") or st.get("timed_out"):
        SANDBOX_RUNS.labels("failed").inc()
    elif st.get("executed"):
        SANDBOX_RUNS.labels("executed").inc()
    else:
        SANDBOX_RUNS.labels("no_tests_executed").inc()


def observe_finished(status: str, queue_seconds: float | None = None) -> None:
    def do():
        REVIEWS_FINISHED.labels(status).inc()
        if queue_seconds is not None:
            QUEUE_SECONDS.observe(max(0.0, queue_seconds))
    _safe(do)


def count(metric: Counter, *labels: str, n: float = 1) -> None:
    _safe(lambda: (metric.labels(*labels) if labels else metric).inc(n))


# ---------------------------------------------------------------- tracing (optional, no-op by default)

class _NoSpan:
    def set_attribute(self, *_a, **_k):
        return None

    def set_status(self, *_a, **_k):
        return None

    def record_exception(self, *_a, **_k):
        return None


_TRACER: Any = None
_TRACING_STATE = {"enabled": False, "reason": "OTEL_ENABLED is not set"}


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes")


def setup_tracing(force: bool | None = None, exporter: Any = None) -> dict:
    """Turn tracing on when OTEL_ENABLED=true and opentelemetry-sdk is installed. Returns the state.
    `exporter` lets tests pass an in-memory exporter."""
    global _TRACER
    enabled = _env_flag("OTEL_ENABLED") if force is None else force
    if not enabled:
        _TRACER = None
        _TRACING_STATE.update(enabled=False, reason="OTEL_ENABLED is not set")
        return dict(_TRACING_STATE)
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
    except ImportError:
        _TRACER = None
        _TRACING_STATE.update(enabled=False, reason="opentelemetry-sdk is not installed "
                                                    "(pip install opentelemetry-sdk)")
        return dict(_TRACING_STATE)
    provider = TracerProvider(resource=Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME",
                                                                                     "codereview-agent")}))
    kind = "test"
    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    else:
        kind = os.getenv("OTEL_EXPORTER", "otlp").strip().lower()
        if kind == "console":
            from opentelemetry.sdk.trace.export import ConsoleSpanExporter
            provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
        else:
            try:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            except ImportError:
                _TRACER = None
                _TRACING_STATE.update(enabled=False, reason="OTEL_EXPORTER=otlp needs "
                                                            "opentelemetry-exporter-otlp-proto-http")
                return dict(_TRACING_STATE)
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))  # reads OTEL_EXPORTER_OTLP_*
    _TRACER = provider.get_tracer("codereview-agent")
    try:
        trace.set_tracer_provider(provider)
    except Exception:  # pragma: no cover - a provider may already be set (tests)
        pass
    _TRACING_STATE.update(enabled=True, reason="", exporter=kind)
    return dict(_TRACING_STATE)


def tracing_state() -> dict:
    return dict(_TRACING_STATE)


@contextlib.contextmanager
def span(name: str, **attrs: Any) -> Iterator[Any]:
    """A trace span when tracing is on, otherwise a no-op object. Attributes must be counts / names, never code."""
    if _TRACER is None:
        yield _NoSpan()
        return
    with _TRACER.start_as_current_span(name) as sp:
        cid = correlation_id()
        if cid:
            sp.set_attribute("correlation_id", cid)
        for k, v in attrs.items():
            if v is not None:
                sp.set_attribute(k, v if isinstance(v, str | int | float | bool) else str(v))
        yield sp


# ---------------------------------------------------------------- logging

_SECRET_PATTERNS = [
    re.compile(r"(?i)\b(api[_-]?key|x-api-key|x-goog-api-key|authorization|token|secret|password|passwd|"
               r"private[_-]?key|access[_-]?key|client[_-]?secret)(\"?\s*[:=]\s*\"?)([^\s\"',;]{4,})"),
    re.compile(r"\b(sk-(?:ant-|proj-)?[A-Za-z0-9_\-]{8,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
               r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_\-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|$)", re.S),
    re.compile(r"(?i)(postgres(?:ql)?(?:\+\w+)?|redis|rediss|mysql|amqp)://([^:/@\s]*):([^@\s]+)@"),
    re.compile(r"(?i)\b(bearer|basic|token)\s+([A-Za-z0-9._~+/\-]{12,}=*)"),
]
CODE_FIELDS = {"code", "source", "prompt", "patch", "diff", "tests", "test_source", "replacement", "original",
               "content", "body", "snippet"}
MAX_MESSAGE = 2000


def redact_text(text: str) -> str:
    """Mask credentials in free text (keys, tokens, passwords, private keys, passwords in database URLs)."""
    if not text:
        return text
    try:
        from core.llm import redact as _configured
        text = _configured(text)  # exact configured key values
    except Exception:
        pass
    text = _SECRET_PATTERNS[0].sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)
    text = _SECRET_PATTERNS[1].sub("***", text)
    text = _SECRET_PATTERNS[2].sub("[private key redacted]", text)
    text = _SECRET_PATTERNS[3].sub(lambda m: f"{m.group(1)}://{m.group(2)}:***@", text)
    text = _SECRET_PATTERNS[4].sub(lambda m: f"{m.group(1)} ***", text)
    return text


def redact_fields(data: dict) -> dict:
    """Code-like fields are replaced by their size, everything else is credential-masked."""
    out = {}
    for k, v in data.items():
        if k.lower() in CODE_FIELDS and isinstance(v, str):
            out[k] = f"[redacted {len(v)} chars]"
        elif isinstance(v, str):
            out[k] = redact_text(v)[:MAX_MESSAGE]
        elif isinstance(v, dict):
            out[k] = redact_fields(v)
        else:
            out[k] = v
    return out


_STD = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "taskName"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        msg = record.getMessage()
        doc: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": redact_text(msg)[:MAX_MESSAGE],
        }
        cid = getattr(record, "correlation_id", "") or correlation_id()
        if cid:
            doc["correlation_id"] = cid
        extra = {k: v for k, v in record.__dict__.items() if k not in _STD and k != "correlation_id"}
        if extra:
            doc.update(redact_fields({k: v if isinstance(v, str | int | float | bool | dict | type(None)) else str(v)
                                      for k, v in extra.items()}))
        if record.exc_info:
            doc["exc"] = redact_text(self.formatException(record.exc_info))[-4000:]
        return json.dumps(doc, ensure_ascii=False, default=str)


class RedactingTextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        cid = correlation_id()
        out = redact_text(super().format(record))
        return f"{out} [cid={cid}]" if cid else out


def setup_logging(fmt: str | None = None, level: str | None = None) -> str:
    """Configure the root logger once (idempotent). Returns the format in use."""
    fmt = (fmt or os.getenv("LOG_FORMAT", "json")).strip().lower()
    level = (level or os.getenv("LOG_LEVEL", "INFO")).upper()
    handler = logging.StreamHandler()
    handler.set_name("cra")
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        fmt = "text"
        handler.setFormatter(RedactingTextFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    for h in list(root.handlers):
        # ours from an earlier call, or a plain basicConfig handler; test-framework handlers (subclasses) stay
        if h.get_name() == "cra" or type(h) is logging.StreamHandler:
            root.removeHandler(h)
    root.addHandler(handler)
    root.setLevel(getattr(logging, level, logging.INFO))
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    return fmt
