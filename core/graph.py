"""The multi-agent review graph, built with LangGraph.

    retrieve (RAG) -+-> static analysis (ruff, bandit, semgrep, rules) -------+
                    |                                                          |
                    +-> planner -+-> bug hunter ------------------------------+
                                 +-> security --------------------------------+
                                 +-> performance -----------------------------+--> critic -> verifier -> review
                                 +-> test writer -> sandbox ------------------+

Static analysis and the four AI branches run in parallel. The critic waits for all of them; then a
deterministic verifier rejects claims the code cannot support, and tool/test facts are always kept.
Every node reports progress through an `emit` callback, which the web UI streams live.
"""
import logging
import operator
import re
import time
from dataclasses import dataclass, field
from typing import Annotated, Callable, TypedDict

from langgraph.graph import END, START, StateGraph

from app.config import get_settings
from core import prompts, rag, sandbox, static, verify
from core.agents import clean_findings, overall_risk
from core.code_utils import language_of, line_count
from core.llm import LLMClient, get_client, model_for
from core.models import (ContextChunk, CriticResult, Finding, Plan, RemovedFinding, Review, SpecialistResult,
                         TestResult, TestSuite)

log = logging.getLogger(__name__)
Emit = Callable[[dict], None]


class Cancelled(Exception):
    pass


@dataclass
class Options:
    use_rag: bool = True
    use_tests: bool = True
    use_critic: bool = True


@dataclass
class Runtime:
    emit: Emit
    client: Callable[[str], LLMClient]
    cancelled: Callable[[], bool]
    options: Options = field(default_factory=Options)


def _merge(a: dict, b: dict) -> dict:
    return {**a, **b}


class State(TypedDict, total=False):
    filename: str
    language: str
    code: str
    repo_dir: str | None
    context: list[ContextChunk]
    plan: Plan | None
    findings: Annotated[list[Finding], operator.add]
    static_findings: list[Finding]
    static_tools: list[str]
    test_source: str
    tests: list[TestResult]
    sandbox_mode: str
    sandbox_log: str
    review: Review
    errors: Annotated[list[str], operator.add]
    timings: Annotated[dict, _merge]
    profile: Annotated[dict, _merge]


def _rt(config) -> Runtime:
    return config["configurable"]["runtime"]


def _run(config, node: str, fn: Callable[[], dict]) -> dict:
    """Wraps a node: checks for cancel, times it, reports start/done/error, never crashes the graph."""
    rt = _rt(config)
    if rt.cancelled():
        raise Cancelled()
    rt.emit({"type": "node", "node": node, "status": "start"})
    t = time.perf_counter()
    try:
        out = fn()
        ms = round((time.perf_counter() - t) * 1000)
        status = out.pop("_status", "done")
        prof = out.pop("_profile", None)
        rt.emit({"type": "node", "node": node, "status": status, "ms": ms, "count": out.pop("_count", None),
                 "note": out.pop("_note", None), "profile": prof})
        out.setdefault("timings", {})[node] = ms
        if prof:
            out["profile"] = {node: prof}
            if prof.get("queued") and prof["queued"] > 5:
                rt.emit({"type": "log", "tag": node, "level": "info",
                         "msg": f"generated in {prof['model']}s, waited {prof['queued']}s in the Ollama queue"})
        return out
    except Cancelled:
        raise
    except Exception as e:  # one failing agent must not stop the review
        ms = round((time.perf_counter() - t) * 1000)
        msg = str(e)[:300]
        log.exception("node %s failed", node)
        rt.emit({"type": "node", "node": node, "status": "error", "ms": ms, "note": msg})
        rt.emit({"type": "log", "tag": node, "msg": msg, "level": "error"})
        return {"errors": [f"{node}: {msg}"], "timings": {node: ms}}


def _stats(client) -> dict | None:
    stats = getattr(client, "stats", None)
    return stats.last() if stats else None


def _log(config, tag: str, msg: str, level: str = "info"):
    _rt(config).emit({"type": "log", "tag": tag, "msg": msg, "level": level})


# ---------------- nodes ----------------

def retrieve_node(state: State, config) -> dict:
    def work():
        rt = _rt(config)
        repo = state.get("repo_dir")
        if not (repo and rt.options.use_rag and get_settings().rag_enabled):
            return {"context": [], "_status": "skip", "_note": "no repository given"}
        chunks = rag.chunk_repo(repo)
        found = rag.retrieve(state["code"], state["filename"], chunks, k=get_settings().rag_top_k)
        _log(config, "rag", f"indexed {len(chunks)} chunks · using {len(found)}: "
             + ", ".join(f"{c.path}:{c.start}" for c in found))
        return {"context": found, "_count": f"{len(found)} chunks"}
    return _run(config, "retrieve", work)


def static_node(state: State, config) -> dict:
    def work():
        found, used = static.analyze(state["filename"], state["language"], state["code"])
        _log(config, "static", f"{', '.join(used)}: " + (" · ".join(f"L{f.line} {f.title}" for f in found) or "no issues"))
        return {"static_findings": found, "static_tools": used,
                "_count": f"{len(found)} finding{'s' if len(found) != 1 else ''}", "_note": " + ".join(used)}
    out = _run(config, "static", work)
    out.setdefault("static_findings", [])
    out.setdefault("static_tools", [])
    return out


def planner_node(state: State, config) -> dict:
    def work():
        p = prompts.planner_prompt(state["filename"], state["language"], state["code"], state.get("context"))
        cl = _rt(config).client("planner")
        plan = cl.generate(p, Plan)
        _log(config, "planner", plan.purpose)
        if plan.risk_areas:
            _log(config, "planner", "risk areas: " + ", ".join(plan.risk_areas[:5]))
        return {"plan": plan, "_count": f"{len(plan.risk_areas[:5])} areas", "_profile": _stats(cl)}
    out = _run(config, "planner", work)
    out.setdefault("plan", None)
    return out


def make_specialist(kind: str):
    name = prompts.ROLES[kind][0]

    def node(state: State, config) -> dict:
        def work():
            p = prompts.specialist_prompt(kind, state["filename"], state["language"], state["code"],
                                          state.get("plan"), state.get("context"))
            cl = _rt(config).client("specialist")
            res = cl.generate(p, SpecialistResult)
            found = clean_findings(res.findings, state["code"], agent=name)
            _log(config, kind, " · ".join(f"L{f.line} {f.title}" for f in found) or "no findings")
            return {"findings": found, "_count": f"{len(found)} finding{'s' if len(found) != 1 else ''}",
                    "_profile": _stats(cl)}
        return _run(config, kind, work)
    return node


def test_writer_node(state: State, config) -> dict:
    def work():
        rt = _rt(config)
        lang = state["language"]
        if not rt.options.use_tests:
            return {"test_source": "", "_status": "skip", "_note": "tests disabled"}
        if lang not in sandbox.SUPPORTED or sandbox.mode_for(lang) == "off":
            return {"test_source": "", "_status": "skip", "_note": sandbox.why_off(lang)}
        cl = rt.client("tests")
        suite = cl.generate(
            prompts.test_writer_prompt(state["filename"], lang, state["code"], state.get("plan")), TestSuite)
        n = sandbox.count_tests(suite.tests, lang)
        _log(config, "tests", f"wrote {n} {lang} tests")
        return {"test_source": suite.tests, "_count": f"{n} tests", "_profile": _stats(cl)}
    out = _run(config, "tests", work)
    out.setdefault("test_source", "")
    return out


def sandbox_node(state: State, config) -> dict:
    def work():
        if not state.get("test_source"):
            return {"tests": [], "sandbox_mode": "off", "sandbox_log": "", "_status": "skip", "_note": "no tests to run"}
        module = state["filename"].replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
        report = sandbox.run_tests_report(state["code"], state["test_source"], state.get("repo_dir"), module,
                                          language=state["language"])
        results = report.results
        ran = [r for r in results if r.name not in sandbox.PHASES]
        failed = [r for r in ran if not r.ok]
        phase_errors = [r for r in results if r.name in sandbox.PHASES]
        if report.log:
            _log(config, "sandbox", "output: " + " | ".join(report.log.splitlines()[-4:])[:300])
        _log(config, "sandbox", f"[{report.mode}] {report.written} written · {len(ran)} ran · "
             f"{len(ran) - len(failed)} passed · {len(failed)} failed · exit code {report.exit_code}",
             "warn" if failed or phase_errors else "info")
        for r in phase_errors + failed:
            _log(config, "sandbox", f"{r.name}: {r.error}", "warn")
        return {"tests": results, "sandbox_mode": report.mode, "sandbox_log": report.log,
                "_count": f"{len(ran) - len(failed)}/{len(ran)} passed", "_note": f"{report.mode} sandbox"}
    out = _run(config, "sandbox", work)
    out.setdefault("tests", [])
    out.setdefault("sandbox_mode", "off")
    out.setdefault("sandbox_log", "")
    return out


def critic_node(state: State, config) -> dict:
    raw = state.get("findings", [])
    facts = state.get("static_findings", [])
    tests = state.get("tests", [])
    code = state["code"]
    rejected: list[RemovedFinding] = []

    def finalize(kept: list[Finding]) -> list[Finding]:
        checked, dropped = verify.verify(kept, code)
        rejected.extend(dropped)
        return verify.protect(checked, facts, tests, code, state.get("test_source", ""))[:15]

    def work():
        rt = _rt(config)
        failing = [t for t in tests if not t.ok]
        if not raw and not failing:
            final = finalize([])
            summary = ("No problems found." if not final else
                       f"The static analysis tools found {len(final)} issue(s); the AI specialists found none.")
            if tests:
                summary += f" All {len(tests)} generated tests passed."
            return {"_result": (overall_risk(final) if final else "low", summary, final, []), "_count": f"0 → {len(final)}"}
        if not rt.options.use_critic:
            final = finalize(raw)
            return {"_result": (overall_risk(final), "Critic disabled: showing verified raw findings.", final, []),
                    "_status": "skip", "_note": "disabled"}
        note = f"{state.get('sandbox_mode', 'off')} sandbox"
        cl = rt.client("critic")
        res = cl.generate(
            prompts.critic_prompt(state["filename"], state["language"], code, raw, tests,
                                  state.get("test_source", ""), note, facts), CriticResult)
        final = finalize(clean_findings(res.kept, code))
        _log(config, "critic", f"{len(raw)} AI findings → {len(res.kept)} kept by critic · "
             f"{len(rejected)} rejected by verifier · {len(final)} final (with {len(facts)} tool facts)")
        for r in rejected:
            _log(config, "verifier", f"rejected '{r.title}': {r.reason[10:]}", "warn")
        summary = res.summary if not rejected and len(final) == len(res.kept) else \
            verify.summarize(final, len(rejected), tests)
        return {"_result": (overall_risk(final) if final else res.risk, summary, final, list(res.removed)),
                "_count": f"{len(raw) + len(facts)} → {len(final)}", "_profile": _stats(cl)}

    out = _run(config, "critic", work)
    result = out.pop("_result", None)
    if result is None:  # critic failed: verified raw findings + facts
        final = finalize(raw)
        result = (overall_risk(final), "The critic failed, so verified raw findings are shown without filtering.", final, [])
    risk, summary, kept, removed = result
    review = Review(
        filename=state["filename"], language=state["language"], risk=risk, summary=summary,
        findings=kept, removed=[r if isinstance(r, RemovedFinding) else RemovedFinding(**r) for r in removed] + rejected,
        raw_count=len(raw) + len(facts), tests=tests, test_source=state.get("test_source", ""),
        sandbox_mode=state.get("sandbox_mode", "off"), sandbox_log=state.get("sandbox_log", ""),
        context=state.get("context", []), static_tools=state.get("static_tools", []),
    )
    out["review"] = review
    return out


# ---------------- build + run ----------------

def build_graph():
    g = StateGraph(State)
    g.add_node("retrieve", retrieve_node)
    g.add_node("planner", planner_node)
    g.add_node("static", static_node)
    for kind in ("bug", "security", "performance"):
        g.add_node(kind, make_specialist(kind))
    g.add_node("test_writer", test_writer_node)
    g.add_node("sandbox", sandbox_node)
    g.add_node("critic", critic_node)
    g.add_edge(START, "retrieve")
    g.add_edge("retrieve", "planner")
    g.add_edge("retrieve", "static")
    for branch in ("bug", "security", "performance", "test_writer"):
        g.add_edge("planner", branch)
    g.add_edge("test_writer", "sandbox")
    g.add_edge(["bug", "security", "performance", "sandbox", "static"], "critic")
    g.add_edge("critic", END)
    return g.compile()


_GRAPH = None


def run_review(filename: str, code: str, repo_dir: str | None = None, emit: Emit | None = None,
               cancelled: Callable[[], bool] | None = None, client: Callable[[str], LLMClient] | None = None,
               options: Options | None = None) -> Review:
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = build_graph()
    code = code.replace("\r\n", "\n").rstrip() + "\n"
    emit = emit or (lambda e: None)
    clients: dict[str, LLMClient] = {}

    def get(role: str) -> LLMClient:  # one client per role per run, so usage is counted per role
        if role not in clients:
            clients[role] = (client or get_client)(role)
        return clients[role]

    rt = Runtime(emit=emit, client=get, cancelled=cancelled or (lambda: False), options=options or Options())
    start = time.perf_counter()
    language = language_of(filename)
    emit({"type": "log", "tag": "review", "msg": f"{filename} · {line_count(code)} lines · {language}", "level": "info"})
    final = _GRAPH.invoke(
        {"filename": filename, "language": language, "code": code, "repo_dir": repo_dir,
         "findings": [], "errors": [], "timings": {}, "profile": {}, "static_findings": []},
        config={"configurable": {"runtime": rt}, "max_concurrency": 4},
    )
    review: Review = final["review"]
    review.timings = final.get("timings", {})
    review.profile = final.get("profile", {})
    queued = sum((p or {}).get("queued") or 0 for p in review.profile.values())
    generating = sum((p or {}).get("model") or 0 for p in review.profile.values())
    if queued > 20 and queued > generating:
        emit({"type": "log", "tag": "speed", "level": "warn",
              "msg": f"agents waited {queued:.0f}s in the Ollama queue vs {generating:.0f}s generating: Ollama is "
                     "answering one request at a time. Set OLLAMA_NUM_PARALLEL=4 and restart Ollama."})
    review.errors = final.get("errors", [])
    review.seconds = round(time.perf_counter() - start, 2)
    review.models = {role: getattr(c, "model", "") for role, c in clients.items()}
    tokens = sum(c.usage.prompt_tokens + c.usage.output_tokens for c in clients.values() if hasattr(c, "usage"))
    n = len(review.findings)
    emit({"type": "log", "tag": "done", "msg": f"{n} comment{'s' if n != 1 else ''} · risk {review.risk} · "
          f"{review.seconds}s · {tokens} tokens", "level": "info"})
    return review


def run_single_agent(filename: str, code: str, client: Callable[[str], LLMClient] | None = None) -> Review:
    """Baseline for evals: one prompt, one model call, no planner, tests or critic."""
    code = code.replace("\r\n", "\n").rstrip() + "\n"
    start = time.perf_counter()
    language = language_of(filename)
    res = (client or get_client)("specialist").generate(prompts.single_agent_prompt(filename, language, code),
                                                         SpecialistResult)
    found = clean_findings(res.findings, code, agent="Single agent")
    return Review(filename=filename, language=language, risk=overall_risk(found), summary="single-agent baseline",
                  findings=found, raw_count=len(found), seconds=round(time.perf_counter() - start, 2),
                  models={"specialist": model_for("specialist")})
