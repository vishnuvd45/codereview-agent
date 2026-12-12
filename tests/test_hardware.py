"""Hardware-aware features: routing, one-at-a-time model gate, fallback, caches, compression.
These run without Ollama (stubs). Real speed/memory numbers come only from evals on the laptop."""
import threading
import time

import pytest
from pydantic import BaseModel

from app.config import get_settings
from core import cache, compress, routing
from core.llm import LLMError, ModelGate, ResourceError, RoutedClient


class Out(BaseModel):
    ok: bool = True


def test_routing_defaults_follow_task_complexity(monkeypatch):
    for k in ("MODEL_FORCE", "MODEL_PLANNER", "MODEL_SECURITY", "MODEL_TESTS"):
        monkeypatch.delenv(k, raising=False)
    t = routing.tier_models()
    assert routing.resolve("planner", "standard") == t["small"]
    assert routing.resolve("bug", "standard") == t["medium"]
    assert routing.resolve("security", "standard", "normal") == t["medium"]
    assert routing.resolve("security", "standard", "high") == t["large"]
    assert routing.resolve("tests", "standard") == t["medium"]     # Phase 5: 3B test writer in standard mode
    assert routing.resolve("tests", "deep") == t["large"]
    assert routing.resolve("fix", "standard") == t["large"]
    assert routing.resolve("bug", "deep") == t["large"]
    assert t["large"] not in routing.routing_table("fast", "high").values()


def test_routing_overrides(monkeypatch):
    monkeypatch.setenv("MODEL_SECURITY", "my-model")
    assert routing.resolve("security") == "my-model"
    monkeypatch.setenv("ROUTE_STANDARD_BUG", "small")
    assert routing.resolve("bug", "standard") == routing.tier_models()["small"]
    monkeypatch.setenv("MODEL_FORCE", "only-this")
    assert routing.resolve("planner") == "only-this" and routing.fallback_chain("only-this") == ["only-this"]


def test_risk_detection():
    assert routing.risk_of('cur.execute(f"SELECT * FROM t WHERE id={x}")') == "high"
    assert routing.risk_of("def add(a, b):\n    return a + b\n") == "normal"


def test_fallback_chain_goes_down_only():
    t = routing.tier_models()
    assert routing.fallback_chain(t["large"]) == [t["large"], t["medium"], t["small"]]
    assert routing.fallback_chain(t["small"]) == [t["small"]]


def test_gate_runs_one_call_at_a_time_and_groups_by_model():
    g = ModelGate(1)
    order, active, peak = [], [0], [0]
    lock = threading.Lock()

    def call(model):
        g.acquire(model)
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        order.append(model)
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        g.release(model)

    g.acquire("A")  # hold the gate while others queue up
    threads = [threading.Thread(target=call, args=(m,)) for m in ("B", "A", "B", "A")]
    for t in threads:
        t.start()
        time.sleep(0.02)
    g.release("A")
    for t in threads:
        t.join()
    assert peak[0] == 1
    assert order[:2] == ["A", "A"]  # loaded model served first
    assert g.switches <= 1


class Fake:
    def __init__(self, model, fail=None):
        self.model, self.fail = model, fail
        from core.llm import Usage, _CallStats
        self.usage, self.stats, self.calls = Usage(), _CallStats(), 0

    def generate(self, prompt, schema):
        self.calls += 1
        if self.fail:
            raise self.fail
        return schema()


def test_falls_back_to_smaller_model_on_out_of_memory(monkeypatch):
    monkeypatch.setattr("core.resources.too_tight_for", lambda m: None)
    made = {}

    def make(m):
        made[m] = Fake(m, ResourceError("oom") if m == "big" else None)
        return made[m]
    c = RoutedClient("security", ["big", "mid", "small"], make)
    assert c.generate("p", Out).ok and c.model == "mid"
    assert c.fallbacks == ["big out of memory"]


def test_skips_large_model_when_memory_is_tight(monkeypatch):
    monkeypatch.setattr("core.resources.too_tight_for", lambda m: "only 1 GB RAM free" if m == "big" else None)
    made = {}
    c = RoutedClient("tests", ["big", "mid"], lambda m: made.setdefault(m, Fake(m)))
    c.generate("p", Out)
    assert "big" not in made and c.model == "mid"


def test_other_errors_are_not_hidden_by_fallback(monkeypatch):
    monkeypatch.setattr("core.resources.too_tight_for", lambda m: None)
    c = RoutedClient("bug", ["big", "mid"], lambda m: Fake(m, LLMError("Cannot reach Ollama")))
    with pytest.raises(LLMError, match="reach"):
        c.generate("p", Out)


def test_llm_cache_skips_second_call(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_CACHE", "true")
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    monkeypatch.setattr("core.resources.too_tight_for", lambda m: None)
    get_settings.cache_clear()
    try:
        f = Fake("m")
        RoutedClient("bug", ["m"], lambda m: f).generate("same", Out)
        c2 = RoutedClient("bug", ["m"], lambda m: f)
        c2.generate("same", Out)
        assert f.calls == 1 and c2.stats.last().get("cached")
    finally:
        get_settings.cache_clear()


def test_review_cache_roundtrip(monkeypatch, tmp_path):
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        k = cache.review_key("a.py", "x=1", "fast", {"bug": "m"}, None)
        assert cache.get_review(k) is None
        cache.put_review(k, {"x": 1})
        assert cache.get_review(k) == {"x": 1}
        assert k != cache.review_key("a.py", "x=2", "fast", {"bug": "m"}, None)
    finally:
        get_settings.cache_clear()


def test_compression_keeps_line_numbers():
    code = "import os\n" + "".join(f"def f{i}():\n    x = {i}\n    return x\n" for i in range(80))
    code += "def run(q):\n    os.system(q)\n"
    out = compress.listing(code, compress.focus_for(code, "security"))
    assert "omitted" in out
    n = code.split("\n").index("    os.system(q)") + 1
    assert f"{n:>4}|     os.system(q)" in out
    assert len(out) < len(code) * 1.5
    small = "a = 1\n"
    assert "omitted" not in compress.listing(small, set())


def test_resources_snapshot_never_guesses():
    from core import resources
    snap = resources.snapshot(include_ollama=False)
    assert set(snap) >= {"cpu_pct", "ram_used_gb", "gpu"}
