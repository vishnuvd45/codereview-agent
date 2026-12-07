"""Phase 10: Prometheus metrics, optional OpenTelemetry traces, JSON logs with correlation ids and redaction, probes."""
import io
import json
import logging
import re
import time

import pytest
from conftest import SAMPLE, FakeLLM
from fastapi.testclient import TestClient

import core.graph as graph
from app import main
from core import observability as obs
from core.llm import ModelGate

client = TestClient(main.app)


def metric(text: str, name: str, **labels) -> float:
    """Sum of all samples of `name` whose labels include `labels`."""
    total = 0.0
    for line in text.splitlines():
        if not line.startswith(name + "{") and not line.startswith(name + " "):
            continue
        if all(f'{k}="{v}"' in line for k, v in labels.items()):
            total += float(line.rsplit(" ", 1)[1])
    return total


def wait_done(run_id, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        r = client.get(f"/api/reviews/{run_id}").json()
        if r["status"] not in ("queued", "running"):
            return r
        time.sleep(0.1)
    raise AssertionError("review did not finish")


class TokenLLM(FakeLLM):
    def generate(self, prompt, schema):
        out = super().generate(prompt, schema)
        self.usage.calls += 1
        self.usage.prompt_tokens += 100
        self.usage.output_tokens += 20
        return out


def test_metrics_endpoint_counts_a_review(monkeypatch, fake):
    before = client.get("/metrics").text
    monkeypatch.setattr(graph, "get_client", lambda r, *a: TokenLLM(r, delay=0))
    rid = client.post("/api/reviews", json={"filename": "helpers.py", "code": SAMPLE}).json()["id"]
    assert wait_done(rid)["status"] == "done"
    r = client.get("/metrics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    after = r.text
    for name in ("cra_review_requests_total", "cra_agent_duration_seconds_count", "cra_llm_tokens_total",
                 "cra_review_duration_seconds_count", "cra_reviews_finished_total", "cra_llm_calls_total"):
        assert metric(after, name) > metric(before, name), name
    assert metric(after, "cra_reviews_finished_total", status="done") >= 1
    assert metric(after, "cra_agent_executions_total", agent="critic") >= 1
    assert metric(after, "cra_llm_calls_total", role="critic", model="fake-critic") >= 1   # model per agent
    assert metric(after, "cra_llm_tokens_total", kind="prompt") - metric(before, "cra_llm_tokens_total",
                                                                          kind="prompt") >= 100
    assert "cra_queue_length" in after and "cra_sandbox_runs_total" in after
    assert SAMPLE.splitlines()[1].strip() not in after   # never any code in metrics


def test_review_metrics_from_review_object():
    from core.models import Fix, Review
    before = obs.metrics_text().decode()
    rv = Review(filename="a.py", language="python", risk="low", summary="", mode="fast", seconds=1.5,
                usage={"bug": {"model": "m3b", "calls": 2, "prompt_tokens": 10, "output_tokens": 5,
                               "fallbacks": ["qwen:7b out of memory", "provider anthropic failed (x); used ollama"]}},
                tool_status={"mypy": "failed: crashed", "ruff": "ran"}, test_source="def test_x(): pass",
                sandbox_mode="local", sandbox_stats={"collected": 3, "executed": 3, "passed": 2, "failed": 1},
                fixes=[Fix(id="f", finding_id="x", finding_title="t", line=1, end_line=1, original="a",
                           replacement="b", diff="", status="verified")],
                resources={"ram_peak_gb": 7.5, "vram_peak_mb": 3100})
    obs.observe_review(rv)
    after = obs.metrics_text().decode()
    d = lambda name, **lb: metric(after, name, **lb) - metric(before, name, **lb)  # noqa: E731
    assert d("cra_model_fallbacks_total", role="bug", kind="oom") == 1
    assert d("cra_model_fallbacks_total", role="bug", kind="provider") == 1
    assert d("cra_tool_failures_total", tool="mypy") == 1 and d("cra_tool_failures_total", tool="ruff") == 0
    assert d("cra_sandbox_runs_total", outcome="executed") == 1
    assert d("cra_tests_total", result="failed") == 1
    assert d("cra_fixes_total", status="verified") == 1
    assert metric(after, "cra_review_peak_vram_mb") == 3100 and metric(after, "cra_review_peak_ram_gb") == 7.5


def test_model_switch_and_retry_and_cache_counters(monkeypatch):
    before = obs.metrics_text().decode()
    g = ModelGate(1)
    g.acquire("a")
    g.release("a")
    g.acquire("b")
    g.release("b")
    obs.count(obs.LLM_RETRIES, "ollama", "m")
    after = obs.metrics_text().decode()
    assert metric(after, "cra_model_switches_total") - metric(before, "cra_model_switches_total") == 1
    assert metric(after, "cra_llm_retries_total", provider="ollama") - metric(before, "cra_llm_retries_total",
                                                                              provider="ollama") == 1


def test_feedback_is_counted(monkeypatch, fake):
    monkeypatch.setattr(graph, "get_client", lambda r, *a: FakeLLM(r, delay=0))
    rid = client.post("/api/reviews", json={"filename": "helpers.py", "code": SAMPLE}).json()["id"]
    f = wait_done(rid)["review"]["findings"][0]
    before = metric(client.get("/metrics").text, "cra_feedback_total", verdict="false_positive")
    assert client.post(f"/api/reviews/{rid}/findings/{f['id']}/feedback",
                       json={"verdict": "false_positive"}).status_code == 200
    assert metric(client.get("/metrics").text, "cra_feedback_total", verdict="false_positive") == before + 1


def test_probes_and_correlation_header():
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").status_code == 200
    r = client.get("/api/healthz", headers={"X-Request-ID": "abc-123"})
    assert r.headers["x-request-id"] == "abc-123"
    r = client.get("/api/healthz", headers={"X-Request-ID": "bad id\nwith newline<script>"})
    assert re.fullmatch(r"[0-9a-f]{16}", r.headers["x-request-id"])   # unsafe ids are replaced
    assert client.get("/api/health").json()["observability"]["metrics"] == "/metrics"


def test_metrics_can_be_disabled(monkeypatch):
    monkeypatch.setenv("METRICS_ENABLED", "false")
    assert client.get("/metrics").status_code == 404


def _capture(fmt="json"):
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(obs.JsonFormatter() if fmt == "json" else obs.RedactingTextFormatter("%(message)s"))
    lg = logging.getLogger("test.obs")
    lg.handlers, lg.propagate = [h], False
    lg.setLevel(logging.INFO)
    return lg, buf


def test_json_logs_have_correlation_id_and_redact_secrets_and_code():
    lg, buf = _capture()
    with obs.correlation("req-42"):
        lg.info("calling api_key=sk-live-abcdef1234567890 with Authorization: Bearer abcdefghijklmnop12345",
                extra={"code": "def secret():\n    return 1\n", "review_id": "r1",
                       "db": "postgresql+psycopg://user:hunter2pass@db:5432/x"})
        try:
            raise ValueError("token=ghp_abcdefghijklmnopqrstuvwxyz0123")
        except ValueError:
            lg.exception("failed")
    lines = [json.loads(x) for x in buf.getvalue().splitlines()]
    first, second = lines
    assert first["correlation_id"] == "req-42" and first["level"] == "info" and first["review_id"] == "r1"
    assert "sk-live-abcdef1234567890" not in first["msg"] and "abcdefghijklmnop12345" not in first["msg"]
    assert first["code"] == "[redacted 27 chars]"
    assert "hunter2pass" not in first["db"] and "user:***@" in first["db"]
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123" not in second["exc"]
    assert obs.correlation_id() == ""   # reset after the block


def test_text_logs_are_redacted_too():
    lg, buf = _capture("text")
    lg.warning("-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY----- password: s3cr3tpass")
    out = buf.getvalue()
    assert "MIIEow" not in out and "s3cr3tpass" not in out


def test_redaction_keeps_ordinary_text():
    assert obs.redact_text("15021 tokens in 433 s; secret files denied: 2") == \
        "15021 tokens in 433 s; secret files denied: 2"


def test_setup_logging_json_is_idempotent():
    root = logging.getLogger()
    keep = list(root.handlers)
    try:
        assert obs.setup_logging("json") == "json"
        assert obs.setup_logging("json") == "json"
        assert sum(1 for h in root.handlers if h.get_name() == "cra") == 1
        assert obs.setup_logging("text") == "text"
    finally:
        for h in list(root.handlers):
            if h.get_name() == "cra":
                root.removeHandler(h)
        for h in keep:
            if h not in root.handlers:
                root.addHandler(h)


def test_tracing_is_noop_by_default():
    assert obs.setup_tracing(force=False)["enabled"] is False
    with obs.span("anything", a=1) as sp:
        sp.set_attribute("x", 1)   # no error, no exporter


def test_tracing_records_review_and_agent_spans(monkeypatch):
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    exp = InMemorySpanExporter()
    try:
        assert obs.setup_tracing(force=True, exporter=exp)["enabled"] is True
        with obs.correlation("rev-1"):
            graph.run_review("helpers.py", SAMPLE, client=lambda r: FakeLLM(r, delay=0))
    finally:
        obs.setup_tracing(force=False)
    spans = exp.get_finished_spans()
    names = {s.name for s in spans}
    assert "review" in names and {"agent.critic", "agent.static", "agent.planner"} <= names
    review = next(s for s in spans if s.name == "review")
    agent = next(s for s in spans if s.name == "agent.critic")
    assert agent.context.trace_id == review.context.trace_id   # agents are children of the review trace
    assert review.attributes["correlation_id"] == "rev-1" and review.attributes["findings"] >= 1
    for s in spans:   # no code in span attributes
        assert not any(SAMPLE.splitlines()[1].strip() in str(v) for v in s.attributes.values())
