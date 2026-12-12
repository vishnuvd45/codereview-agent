"""Phase 5 of the reliability program: cache identity and invalidation, routing and memory, fewer model calls,
cold vs warm profiling. No model and no Ollama are needed."""
import json
import os
import time

import pytest
from pydantic import BaseModel

from app.config import get_settings
from core import cache
from core.graph import Options
from core.llm import RoutedClient


@pytest.fixture
def cache_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_CACHE", "true")
    monkeypatch.setenv("REVIEW_CACHE", "true")
    monkeypatch.setenv("CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr("core.resources.too_tight_for", lambda m: None)
    monkeypatch.setattr(cache, "_ollama_digests", lambda base: {})
    cache._DIGESTS.clear()
    get_settings.cache_clear()
    yield tmp_path
    cache._DIGESTS.clear()
    get_settings.cache_clear()


class Out(BaseModel):
    answer: str = "x"


class Out2(BaseModel):   # same class name as Out in a different module would collide under the old key
    answer: str = "x"
    extra: int = 0


class Fake:
    def __init__(self, model):
        from core.llm import Usage, _CallStats
        self.model, self.calls, self.usage, self.stats = model, 0, Usage(), _CallStats()

    def generate(self, prompt, schema):
        self.calls += 1
        self.usage.calls += 1
        return schema()


def _key(**over):
    args = {"filename": "a.py", "code": "x = 1\n", "mode": "standard", "models": {"bug": "m3"}, "repo_dir": None,
            "options": Options()}
    args.update(over)
    return cache.review_key(**args)


def test_review_key_changes_with_code_model_mode_options_and_name(cache_dir):
    base = _key()
    assert base == _key()                                             # stable
    assert base != _key(code="x = 2\n")
    assert base != _key(models={"bug": "m7"})
    assert base != _key(mode="deep")
    assert base != _key(filename="b.py")
    assert base != _key(options=Options(use_tests=False))             # old key ignored the review options
    assert base != _key(options=Options(use_fixes=False))


def test_review_key_changes_when_the_pipeline_source_changes(cache_dir, monkeypatch):
    base = _key()
    monkeypatch.setattr(cache, "pipeline_fingerprint", lambda: "another-version-of-core")
    assert _key() != base


def test_review_key_changes_when_a_tool_version_changes(cache_dir, monkeypatch):
    base = _key()
    tools = dict(cache.tool_versions())
    tools["semgrep"] = "0.0.1-other"
    monkeypatch.setattr(cache, "tool_versions", lambda: tools)
    assert _key() != base


def test_review_key_changes_when_a_setting_that_matters_changes(cache_dir, monkeypatch):
    base = _key()
    monkeypatch.setenv("FIX_MAX_FINDINGS", "1")
    get_settings.cache_clear()
    one = _key()
    assert one != base
    monkeypatch.setenv("SANDBOX_MODE", "off" if get_settings().sandbox_mode != "off" else "local")
    get_settings.cache_clear()
    assert _key() not in (base, one)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://elsewhere:1")   # not a result-changing setting by itself
    get_settings.cache_clear()
    cache._DIGESTS.clear()


def test_review_key_changes_when_the_model_digest_changes(cache_dir, monkeypatch):
    monkeypatch.setattr(cache, "_ollama_digests", lambda base: {"m3": "sha256:aaa"})
    cache._DIGESTS.clear()
    a = _key()
    monkeypatch.setattr(cache, "_ollama_digests", lambda base: {"m3": "sha256:bbb"})   # `ollama pull` of the same tag
    cache._DIGESTS.clear()
    assert _key() != a


def test_review_key_follows_repository_contents_not_only_its_path(cache_dir, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "helper.py").write_text("def f():\n    return 1\n")
    a = _key(repo_dir=str(repo))
    assert a == _key(repo_dir=str(repo))
    (repo / "helper.py").write_text("def f():\n    return 22\n")
    st = os.stat(repo / "helper.py")
    os.utime(repo / "helper.py", ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    assert _key(repo_dir=str(repo)) != a                              # same path, other contents
    (repo / "new.py").write_text("x = 1\n")
    assert len({a, _key(repo_dir=str(repo))}) == 2


def test_llm_key_changes_with_schema_digest_options_and_provider(cache_dir, monkeypatch):
    k = cache.llm_key("ollama", "m", Out, "p", {"temperature": 0.1, "max_output": 100})
    assert k == cache.llm_key("ollama", "m", Out, "p", {"temperature": 0.1, "max_output": 100})
    assert k != cache.llm_key("ollama", "m", Out2, "p", {"temperature": 0.1, "max_output": 100})
    assert k != cache.llm_key("ollama", "m", Out, "p", {"temperature": 0.1, "max_output": 200})
    assert k != cache.llm_key("openai", "m", Out, "p", {"temperature": 0.1, "max_output": 100})
    assert k != cache.llm_key("ollama", "m", Out, "p2", {"temperature": 0.1, "max_output": 100})
    monkeypatch.setattr(cache, "_ollama_digests", lambda base: {"m": "sha256:new"})
    cache._DIGESTS.clear()
    assert k != cache.llm_key("ollama", "m", Out, "p", {"temperature": 0.1, "max_output": 100})


def test_llm_answer_is_not_replayed_after_a_model_repull(cache_dir, monkeypatch):
    f = Fake("m")
    monkeypatch.setattr(cache, "_ollama_digests", lambda base: {"m": "sha256:one"})
    cache._DIGESTS.clear()
    RoutedClient("bug", ["m"], lambda m: f).generate("same", Out)
    RoutedClient("bug", ["m"], lambda m: f).generate("same", Out)
    assert f.calls == 1                                               # warm: cached
    monkeypatch.setattr(cache, "_ollama_digests", lambda base: {"m": "sha256:two"})
    cache._DIGESTS.clear()
    RoutedClient("bug", ["m"], lambda m: f).generate("same", Out)
    assert f.calls == 2                                               # new weights: asked again


def test_llm_answer_is_not_replayed_for_another_role_budget(cache_dir):
    f = Fake("m")
    RoutedClient("bug", ["m"], lambda m: f).generate("same", Out)
    RoutedClient("tests", ["m"], lambda m: f).generate("same", Out)   # other output budget, other key
    assert f.calls == 2


def test_digest_lookup_is_rate_limited(cache_dir, monkeypatch):
    calls = []
    monkeypatch.setattr(cache, "_ollama_digests", lambda base: calls.append(base) or {"m": "d"})
    cache._DIGESTS.clear()
    for _ in range(5):
        assert cache.model_digest("m") == "d"
    assert len(calls) == 1
    assert cache.model_digest("m", "anthropic") == ""                 # hosted: no digest, no lookup
    assert len(calls) == 1


def test_large_repository_is_never_reused(cache_dir, tmp_path, monkeypatch):
    repo = tmp_path / "big"
    repo.mkdir()
    for i in range(5):
        (repo / f"f{i}.py").write_text("x = 1\n")
    monkeypatch.setattr(cache, "REPO_FILE_LIMIT", 3)
    a = cache.repo_fingerprint(str(repo))
    time.sleep(0.001)
    assert a.startswith("uncacheable") and a != cache.repo_fingerprint(str(repo))


def test_review_cache_hit_needs_the_same_identity_end_to_end(cache_dir, monkeypatch):
    """A stored review is reused for the identical request and NOT after a pipeline change."""
    from core import graph
    from core.models import Review
    calls = []

    def fake_invoke(state, config):
        calls.append(1)
        return {"review": Review(filename="a.py", language="python", risk="low", summary="s"), "timings": {},
                "profile": {}, "errors": []}

    class G:
        invoke = staticmethod(fake_invoke)
    monkeypatch.setattr(graph, "_GRAPH", G())
    monkeypatch.setattr("core.llm.check_allowed", lambda p: None)
    r1 = graph.run_review("a.py", "x = 1\n")
    r2 = graph.run_review("a.py", "x = 1\n")
    assert len(calls) == 1 and not r1.cached and r2.cached
    monkeypatch.setattr(cache, "pipeline_fingerprint", lambda: "changed")
    r3 = graph.run_review("a.py", "x = 1\n")
    assert len(calls) == 2 and not r3.cached
    graph.run_review("a.py", "x = 1\n", options=Options(use_tests=False))
    assert len(calls) == 3


def test_stored_review_entry_is_plain_json(cache_dir):
    ident = cache.review_identity("a.py", "x=1\n", "fast", {"bug": "m"}, None, Options())
    json.dumps(ident)   # every part is serialisable (the key is a hash of it)
    assert ident["code"] != "x=1\n"   # the code itself is not stored in the identity, only its hash


# ---------------- routing and memory ----------------

def _ram_case(monkeypatch, ram_free, vram_free, loaded=(), sizes=None, fixed=None):
    from core import resources
    if fixed is None:
        monkeypatch.delenv("MIN_FREE_RAM_GB_LARGE", raising=False)
    else:
        monkeypatch.setenv("MIN_FREE_RAM_GB_LARGE", str(fixed))
    get_settings.cache_clear()
    monkeypatch.setattr(resources, "snapshot", lambda include_ollama=True: {
        "ram_free_gb": ram_free, "gpu": None if vram_free is None else {"vram_free_mb": float(vram_free)}})
    monkeypatch.setattr(resources, "ollama_loaded", lambda: list(loaded))
    monkeypatch.setattr(resources, "ollama_model_sizes", lambda: sizes or {})
    monkeypatch.setattr("core.routing.tier_of", lambda m, p=None: "large" if m == "big" else "medium")
    return resources


def test_auto_ram_check_lets_7b_load_when_only_the_spill_fits(monkeypatch):
    """Laptop facts: 16 GB RAM with Docker Desktop left 0.8-3.0 GB free; the fixed 4 GB threshold skipped 7B every
    time although only ~1.2 GB of a 4.7 GB model spills out of a free 4 GB GPU."""
    r = _ram_case(monkeypatch, ram_free=3.0, vram_free=3900, sizes={"big": 4.7})
    try:
        assert r.too_tight_for("big") is None                       # need 4.7 - 3.4 + 0.8 + 0.75 = 2.85 GB
        need, how = r.ram_needed_gb("big", 3900)
        assert 2.7 < need < 3.0 and "usable VRAM" in how
    finally:
        get_settings.cache_clear()


def test_auto_ram_check_still_refuses_when_ram_is_really_short(monkeypatch):
    r = _ram_case(monkeypatch, ram_free=0.8, vram_free=3900, sizes={"big": 4.7})
    try:
        reason = r.too_tight_for("big")
        assert reason and "only 0.8 GB RAM free" in reason and "model" in reason
    finally:
        get_settings.cache_clear()


def test_auto_ram_check_without_gpu_counts_the_whole_model(monkeypatch):
    r = _ram_case(monkeypatch, ram_free=4.0, vram_free=None, sizes={"big": 4.7})
    try:
        assert "needs 6.25 GB" in r.too_tight_for("big")            # 4.7 + 0.8 + 0.75: CPU only
    finally:
        get_settings.cache_clear()


def test_auto_ram_check_counts_vram_freed_by_unloading_the_3b_model(monkeypatch):
    r = _ram_case(monkeypatch, ram_free=3.0, vram_free=1600, loaded=[{"model": "mid", "size_mb": 2300, "vram_mb": 2300}],
                  sizes={"big": 4.7})
    try:
        assert r.too_tight_for("big") is None                       # 1600 + 2300 MB of VRAM once 3B is unloaded
    finally:
        get_settings.cache_clear()


def test_fixed_ram_threshold_is_still_honoured(monkeypatch):
    r = _ram_case(monkeypatch, ram_free=3.0, vram_free=3900, sizes={"big": 4.7}, fixed=4)
    try:
        assert "needs 4 GB: MIN_FREE_RAM_GB_LARGE" in r.too_tight_for("big")
    finally:
        get_settings.cache_clear()


def test_medium_and_small_models_are_never_checked(monkeypatch):
    r = _ram_case(monkeypatch, ram_free=0.1, vram_free=100)
    try:
        assert r.too_tight_for("mid") is None
    finally:
        get_settings.cache_clear()


def test_standard_mode_routes_the_test_writer_to_3b_and_keeps_security_on_7b_for_risky_code(monkeypatch):
    from core import routing
    for k in ("MODEL_FORCE", "MODEL_TESTS", "MODEL_SECURITY", "ROUTE_STANDARD_TESTS", "ROUTE_STANDARD_SECURITY"):
        monkeypatch.delenv(k, raising=False)
    t = routing.tier_models()
    assert routing.resolve("tests", "standard") == t["medium"]
    assert routing.resolve("security", "standard", "high") == t["large"]
    monkeypatch.setenv("ROUTE_STANDARD_TESTS", "large")
    assert routing.resolve("tests", "standard") == t["large"]


# ---------------- cold vs warm profiling ----------------

def test_phases_split_cold_and_warm_and_the_kinds_of_time():
    from core.graph import phases_of
    profile = {"bug": {"model_name": "m3", "model": 12.0, "load": 2.0, "queued": 0.5, "turn_wait": 0.0},
               "security": {"model_name": "m3", "model": 8.0, "load": 0.0, "queued": 0.0, "turn_wait": 11.0},
               "tests": {"model_name": "m3", "cached": True, "model": 0.0}}
    timings = {"static": 3200, "sandbox": 9100, "fix": 400, "retrieve": 5}
    cold = phases_of(profile, timings, [], {"m3"})
    assert cold["start"] == "cold" and cold["model_load_s"] == 2.0 and cold["generating_s"] == 18.0
    assert cold["turn_wait_s"] == 11.0 and cold["static_s"] == 3.2 and cold["sandbox_s"] == 9.1
    assert cold["model_calls"] == 2 and cold["cached_calls"] == 1
    assert phases_of(profile, timings, [{"model": "m3"}], {"m3"})["start"] == "warm"
    assert phases_of(profile, timings, None, {"m3"})["start"] == "unknown"     # Ollama unreachable / stub models


def test_review_carries_its_phases(monkeypatch):
    from conftest import SAMPLE, FakeLLM

    from core.graph import run_review
    review = run_review("helpers.py", SAMPLE, client=lambda r: FakeLLM(r, delay=0), options=Options(mode="standard"))
    assert review.phases["start"] == "unknown" and "static_s" in review.phases and "turn_wait_s" in review.phases
