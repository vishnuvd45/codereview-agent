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
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, Callable, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.config import get_settings
from core import (
    cache,
    fixes,
    indexer,
    leads,
    policy,
    prompts,
    quality,
    rag,
    repo_index,
    resources,
    routing,
    rules_agent,
    rules_engine,
    sandbox,
    slop,
    static,
    supervisor,
    testcheck,
    testvalidity,
    testwriter,
    verify,
    windows,
)
from core import observability as obs
from core.agents import clean_findings
from core.code_utils import language_of, line_count, numbered
from core.diff_parser import ChangeContext
from core.llm import LLMClient, LLMError, RoutedClient, TooLongError, get_client, model_for
from core.models import (
    ContextChunk,
    CriticFinding,
    CriticResult,
    Finding,
    Focus,
    Plan,
    RawFinding,
    RemovedFinding,
    Review,
    SpecialistResult,
    TestResult,
    TestSuite,
)
from core.policy import SEV_ORDER
from core.rules_engine import Rule
from core.slop import SlopConfig

log = logging.getLogger(__name__)
Emit = Callable[[dict], None]


class Cancelled(Exception):
    pass


@dataclass
class Options:
    mode: str = "standard"   # fast | standard | deep (see core/supervisor.py)
    use_rag: bool = True
    use_tests: bool = True
    use_critic: bool = True
    use_fixes: bool = True   # standard/deep: patch verified findings and validate the patch (core/fixes.py)
    use_static: bool = True  # deterministic tools + code quality agent (benchmark ablation: False)
    security_only: bool = False  # the security review (core/security_scan.py): of the agents that search, only the security reviewer
    custom: tuple[Rule, ...] = ()  # the project's rules with an id (core/rules_engine.py)
    slop: SlopConfig | None = None  # the slop detector (core/slop.py); None = off, as in the benchmark
    rules: tuple[str, ...] = ()  # the project's own rules in words (.codereview.yml), told to the bug, security and critic agents
    feedback: tuple[str, ...] = ()  # how earlier findings were rated, for the critic (core/feedback.py)
    use_verifier: bool = True  # evidence checks, restore and protect (benchmark ablation: False = raw AI findings)


@dataclass
class Runtime:
    emit: Emit
    client: Callable[[str], LLMClient]
    cancelled: Callable[[], bool]
    options: Options = field(default_factory=Options)
    risk: str = "normal"     # routing risk; static analysis may raise it before the AI agents start


def _merge(a: dict, b: dict) -> dict:
    return {**a, **b}


class State(TypedDict, total=False):
    filename: str
    language: str
    code: str
    repo_dir: str | None
    change: ChangeContext | None     # the diff of this file, when a change is reviewed and not just a file
    context: list[ContextChunk]
    repo: dict
    place: str                       # the file in its repository, in words (core/indexer.py)
    plan: Plan | None
    findings: Annotated[list[Finding], operator.add]
    static_findings: list[Finding]
    static_tools: list[str]
    quality_findings: list[Finding]
    rule_findings: list[Finding]     # violations of the project's own rules
    slop_findings: list[Finding]     # deterministic ones; what the model part claims goes into `findings`
    tool_status: Annotated[dict, _merge]
    test_source: str
    tests: list[TestResult]
    sandbox_mode: str
    sandbox_log: str
    sandbox_stats: dict
    selected: list[str]
    review: Review
    errors: Annotated[list[str], operator.add]
    timings: Annotated[dict, _merge]
    profile: Annotated[dict, _merge]


def _rt(config: RunnableConfig) -> Runtime:
    return config["configurable"]["runtime"]


def _run(config: RunnableConfig, node: str, fn: Callable[[], dict]) -> dict:
    """Wraps a node: checks for cancel, times it, reports start/done/error, never crashes the graph."""
    rt = _rt(config)
    if rt.cancelled():
        raise Cancelled()
    rt.emit({"type": "node", "node": node, "status": "start"})
    t = time.perf_counter()
    with obs.span(f"agent.{node}", agent=node) as sp:
        out = _run_body(rt, node, fn, t, sp)
    return out


def _run_body(rt, node: str, fn: Callable[[], dict], t: float, sp) -> dict:
    try:
        out = fn()
        ms = round((time.perf_counter() - t) * 1000)
        status = out.pop("_status", "done")
        sp.set_attribute("status", status)
        sp.set_attribute("duration_ms", ms)
        if out.get("_profile") and out["_profile"].get("model_name"):
            sp.set_attribute("model", out["_profile"]["model_name"])
        obs.observe_agent(node, status, ms / 1000)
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
        if isinstance(e, LLMError):   # expected operating condition (model server down, model missing): no traceback
            log.warning("node %s failed: %s", node, msg)
        else:
            log.exception("node %s failed", node)
        sp.set_attribute("status", "error")
        sp.record_exception(e)
        obs.observe_agent(node, "error", ms / 1000)
        rt.emit({"type": "node", "node": node, "status": "error", "ms": ms, "note": msg})
        rt.emit({"type": "log", "tag": node, "msg": msg, "level": "error"})
        return {"errors": [f"{node}: {msg}"], "timings": {node: ms}}


def _stats(client) -> dict | None:
    stats = getattr(client, "stats", None)
    return stats.last() if stats else None


def _sum_stats(calls: Sequence[dict | None]) -> dict | None:
    """One profile for a node that made several model calls: times and tokens added up, the rest from the last call."""
    known = [c for c in calls if c]
    if not known:
        return None
    out = dict(known[-1])
    for k in ("wall", "model", "queued", "load", "unload", "turn_wait", "prompt_tokens", "output_tokens"):
        vals = [c[k] for c in known if c.get(k) is not None]
        if vals:
            out[k] = round(sum(vals), 1)
    if len(known) > 1:
        out["calls"] = len(known)
        out["cached"] = all(c.get("cached") for c in known)
    return out


def _log(config: RunnableConfig, tag: str, msg: str, level: str = "info") -> None:
    _rt(config).emit({"type": "log", "tag": tag, "msg": msg, "level": level})


# ---------------- files that are longer than one prompt (core/windows.py) ----------------

CONTEXT_SHARE = 0.4          # of a prompt, at most, for related code of other files
CRITIC_BATCH = 8             # findings per critic call when they do not all fit into one
CRITIC_ROOM = 1500           # tokens of code around them, at least
MAX_SPLITS = 2               # times a part is halved when its answer did not fit


def _answers(config: RunnableConfig, tag: str, cl: LLMClient, code: str, parts: list[windows.Part],
             prompt: Callable[[windows.Part], str], schema: type) -> tuple[list[tuple[windows.Part, object]], list[dict | None], list[str]]:
    """One answer per part of the file, the call profiles, and what went wrong. A part whose prompt or answer does not fit is
    halved. A part that fails does not cost the others, but it is reported: its lines were not reviewed by this agent."""
    rt = _rt(config)
    if len(parts) > 1:
        _log(config, tag, f"{parts[0].lines} lines do not fit into one request: {len(parts)} parts ("
             + ", ".join(f"{p.start}-{p.end}" for p in parts) + ")")
    out, stats, errors = [], [], []
    last: Exception | None = None
    todo = [(p, 0) for p in parts]
    while todo:
        part, depth = todo.pop(0)
        if rt.cancelled():
            raise Cancelled()
        try:
            out.append((part, cl.generate(prompt(part), schema)))
            stats.append(_stats(cl))
            continue
        except TooLongError as e:
            last = e
            smaller = windows.halves(code, part) if depth < MAX_SPLITS else []
            if smaller:
                _log(config, tag, f"lines {part.start}-{part.end}: {str(e)[:140]}; asked again in two halves", "warn")
                todo[:0] = [(p, depth + 1) for p in smaller]
                continue
        except Exception as e:
            last = e
            if not out and ("Cannot reach" in str(e) or "not found" in str(e)):
                raise                                  # no model at all: every part would fail the same way
        errors.append(f"{tag}: lines {part.start}-{part.end} of {part.lines} were not reviewed by this agent: {str(last)[:200]}")
        _log(config, tag, errors[-1], "warn")
    if not out and last is not None:
        raise last
    return out, stats, errors


def _context_for(config: RunnableConfig, tag: str, cl: LLMClient, chunks: list[ContextChunk] | None) -> list[ContextChunk]:
    """Related code of other files, less of it when it would push the reviewed file out of the prompt."""
    keep, limit = list(chunks or []), windows.capacity(cl) * CONTEXT_SHARE
    while keep and windows.tokens(prompts.context_block(keep)) > limit:
        keep.pop()
    if len(keep) < len(chunks or []):
        _log(config, tag, f"{len(keep)} of {len(chunks or [])} pieces of related code used, to leave room for the reviewed file")
    return keep


def _listing(cl: LLMClient, code: str, names: set[str], prompt: Callable[[str], str]) -> str | None:
    """None when the whole file fits into the prompt, otherwise the named functions and what fits around them."""
    room = windows.capacity(cl) - windows.tokens(prompt(""))
    text = windows.around(code, windows.function_lines(code, names), room)
    return None if text == numbered(code) else text


def max_comments(code: str) -> int:
    """20 comments per 400 lines: a long file is reviewed in parts, and the last ones must not be cut off at the end."""
    return 20 * max(1, -(-line_count(code) // 400))


# ---------------- nodes ----------------

def retrieve_node(state: State, config: RunnableConfig) -> dict:
    def work():
        rt = _rt(config)
        repo = state.get("repo_dir")
        if not (repo and rt.options.use_rag and get_settings().rag_enabled):
            return {"context": [], "_status": "skip", "_note": "no repository given"}
        s = get_settings()
        rel = repo_index.relative_name(state["filename"], repo)
        index = repo_index.build(repo, extra={rel: state["code"]})
        chunks = rag.chunk_repo(repo)
        similar = rag.retrieve(state["code"], rel, chunks, k=s.rag_top_k)
        found = repo_index.related(index, rel, s.repo_context_chars, similar)
        st = index.stats
        _log(config, "repo", f"{st['files']} files · {st['symbols']} symbols · {st['edges']} call edges · "
             f"parsed {st['parsed']}, cached {st['cached']} · {st['denied']} secret files skipped · "
             f"parsers {st['parsers']}")
        _log(config, "rag", f"using {len(found)} chunks ({sum(len(c.text) for c in found)}/{s.repo_context_chars} chars): "
             + ", ".join(f"{c.path}:{c.start} ({c.reason})" for c in found))
        stats = {**st, "callees": len(index.callees_of(rel)), "callers": len(index.callers_of(rel))}
        place = indexer.brief(indexer.of_repo_index(index), rel)
        return {"context": found, "repo": stats, "place": place, "_count": f"{len(found)} chunks"}
    return _run(config, "retrieve", work)


def static_node(state: State, config: RunnableConfig) -> dict:
    def work():
        if not _rt(config).options.use_static:
            return {"static_findings": [], "static_tools": [], "_status": "skip", "_note": "off (ablation)"}
        found, used, status = static.analyze_with_status(state["filename"], state["language"], state["code"])
        _log(config, "static", f"{', '.join(used)}: " + (" · ".join(f"L{f.line} {f.title}" for f in found) or "no issues"))
        rt = _rt(config)
        # LangGraph runs static analysis in the same step as the planner, so every AI agent starts after this line:
        # a raised risk reaches the security agent's model choice without a race.
        risk, why = routing.escalated_risk(rt.risk, found)
        if risk != rt.risk:
            rt.risk = risk
            _log(config, "routing", f"risk raised to {risk}: {why} · security={routing.resolve('security', rt.options.mode, risk)}")
        missing = {t: v for t, v in status.items() if v != "ran"}
        if missing:
            _log(config, "static", "not run: " + " · ".join(f"{t} {v}" for t, v in missing.items()), "warn")
        return {"static_findings": found, "static_tools": used, "tool_status": status,
                "_count": f"{len(found)} finding{'s' if len(found) != 1 else ''}", "_note": " + ".join(used)}
    out = _run(config, "static", work)
    out.setdefault("static_findings", [])
    out.setdefault("static_tools", [])
    return out


def quality_node(state: State, config: RunnableConfig) -> dict:
    """Code Quality agent: radon complexity / maintainability, function size, dead code. Deterministic."""
    def work():
        if not _rt(config).options.use_static:
            return {"quality_findings": [], "_status": "skip", "_note": "off (ablation)"}
        found, status = quality.analyze(state["code"], state["language"])
        ran = [k for k, v in status.items() if v == "ran"]
        _log(config, "quality", (" · ".join(f"L{f.line} {f.title}" for f in found) or "no issues")
             + f" ({', '.join(f'{k}: {v}' for k, v in status.items())})")
        return {"quality_findings": found, "tool_status": status,
                "_count": f"{len(found)} finding{'s' if len(found) != 1 else ''}",
                "_note": " + ".join(ran) or "no checks for this language",
                "_status": "done" if ran else "skip"}
    out = _run(config, "quality", work)
    out.setdefault("quality_findings", [])
    return out


def slop_node(state: State, config: RunnableConfig) -> dict:
    """Slop detector: code that says or does nothing (core/slop.py). Deterministic checks always; a model only in deep mode or
    when the checks found enough signs."""
    def work():
        rt = _rt(config)
        cfg = rt.options.slop
        if cfg is None or "slop" not in state.get("selected", []) or not cfg.applies(state["filename"]):
            return {"slop_findings": [], "_status": "skip", "_note": "off for this file"}
        code = state["code"]
        signs = slop.structural(state["filename"], code, state["language"])
        shown = [f for f in signs if cfg.shown(f.severity)]
        _log(config, "slop", " · ".join(f"L{f.line} {f.title}" for f in signs) or "no signs")
        out: dict = {"slop_findings": shown, "_count": f"{len(shown)} finding{'s' if len(shown) != 1 else ''}"}
        if rt.options.mode != "deep" and len(signs) < slop.SIGNS_FOR_MODEL:
            return {**out, "_note": "checks without a model"}
        cl = rt.client("slop")

        def prompt(part: windows.Part) -> str:
            return slop.prompt(state["filename"], state["language"], code, signs, part)
        got, stats, errors = _answers(config, "slop", cl, code, windows.in_parts(code, cl, prompt, state.get("change")), prompt, SpecialistResult)
        claims = clean_findings([f for _, res in got for f in res.findings], code, agent=slop.MODEL_AGENT)
        for f in claims:
            f.severity = "medium" if f.severity in ("critical", "high", "medium") else "low"
        claims = [f for f in claims if cfg.shown(f.severity) and verify._covered(f, signs) is None]
        return {**out, "findings": claims, "_count": f"{len(shown) + len(claims)} finding(s)", "_profile": _sum_stats(stats), **({"errors": errors} if errors else {})}
    out = _run(config, "slop", work)
    out.setdefault("slop_findings", [])
    return out


def rules_node(state: State, config: RunnableConfig) -> dict:
    """The project's own rules: patterns and limits without a model, rules in words with one (core/rules_engine.py, core/rules_agent.py)."""
    def work():
        rt = _rt(config)
        path, code, mine = state["filename"], state["code"], [r for r in rt.options.custom if r.applies(state["filename"])]
        if not mine:
            return {"rule_findings": [], "_status": "skip", "_note": "no rule for this file"}
        found = rules_engine.check(path, code, mine)
        words = rules_engine.in_words(path, mine)
        out: dict = {"_note": f"{len(mine)} rule(s)"}
        if words:
            cl, stats, errors = rt.client("rules"), [], []

            def generate(prompt: Callable[[windows.Part], str]) -> list:
                got, more, bad = _answers(config, "rules", cl, code, windows.in_parts(code, cl, prompt, state.get("change")), prompt, rules_agent.Verdict)
                stats.extend(more)
                errors.extend(bad)
                return [a for _, a in got]
            try:
                claims, dropped = rules_agent.ask(path, state["language"], code, words, generate)
                found = found + claims
                if dropped:
                    _log(config, "rules", f"{dropped} claim(s) dropped: no line of the file was quoted", "warn")
            except Cancelled:
                raise
            except Exception as e:                 # what the patterns found stays
                errors.append(f"rules: {len(words)} rule(s) in words were not checked: {str(e)[:200]}")
            out.update(_profile=_sum_stats(stats), **({"errors": errors} if errors else {}))
        _log(config, "rules", " · ".join(f"L{f.line} {f.rule_id[7:]}" for f in found) or "every rule is followed")
        return {**out, "rule_findings": found, "_count": f"{len(found)} violation{'s' if len(found) != 1 else ''}"}
    out = _run(config, "rules", work)
    out.setdefault("rule_findings", [])
    return out


def planner_node(state: State, config: RunnableConfig) -> dict:
    """Supervisor: chooses the agents for this review; in deep mode also asks the planner model for a brief."""
    def work():
        rt = _rt(config)
        sp = supervisor.plan(state["code"], state["language"], rt.options.mode, state.get("place", ""))
        if rt.options.security_only:
            sp.agents = ["security", "critic", "fix"] + (["planner"] if "planner" in sp.agents else [])
        if not rt.options.use_tests:
            sp.agents = [a for a in sp.agents if a not in ("tests", "judge")]
        if not rt.options.use_critic:
            sp.agents = [a for a in sp.agents if a != "critic"]
        _log(config, "supervisor", f"{sp.mode} mode · {sp.complexity} file ({sp.lines} lines) · agents: "
             f"{', '.join(a for a in sp.agents if a != 'judge')} · ~{sp.model_calls} model calls")
        for agent, why in sp.reasons.items():
            if why.startswith("skipped"):
                _log(config, "supervisor", f"{agent}: {why}")
        out = {"selected": sp.agents, "plan": None, "_count": f"{len(sp.agents)} agents"}
        if "planner" in sp.agents:
            try:
                cl = rt.client("planner")
                code, chunks = state["code"], _context_for(config, "planner", cl, state.get("context"))

                def prompt(part: windows.Part) -> str:
                    return prompts.planner_prompt(state["filename"], state["language"], code, chunks, part, state.get("place", ""))
                got, stats, errors = _answers(config, "planner", cl, code, windows.in_parts(code, cl, prompt), prompt, Plan)
                out["plan"] = _one_plan(got)
                if errors:
                    out["errors"] = errors
                _log(config, "planner", out["plan"].purpose)
                out["_profile"] = _sum_stats(stats)
            except Exception as e:   # the brief is optional: the chosen agents (security, tests, fix) still run
                out["errors"] = [f"planner: {str(e)[:300]}"]
                out["_note"] = "planner model failed; planned without it"
                _log(config, "planner", f"planner model failed ({str(e)[:150]}); the agents run without its notes", "warn")
        else:
            out["_note"] = f"{sp.mode} mode · planned without a model call"
        return out
    out = _run(config, "planner", work)
    out.setdefault("plan", None)
    out.setdefault("selected", ["bug", "critic"])
    return out


def _one_plan(plans: list[tuple[windows.Part, Plan]]) -> Plan:
    """The briefs for the parts of a long file as one: each instruction names the lines it is about."""
    if len(plans) == 1:
        return plans[0][1]

    def joined(field_name: str) -> str:
        notes = [(p, getattr(plan.focus, field_name).strip()) for p, plan in plans]
        return " ".join(f"(lines {p.start}-{p.end}) {text}" for p, text in notes if text)
    return Plan(purpose=plans[0][1].purpose, risk_areas=list(dict.fromkeys(r for _, plan in plans for r in plan.risk_areas))[:8],
                focus=Focus(**{f: joined(f) for f in Focus.model_fields}))


def _answered_yes(asked: list[leads.Lead], res: SpecialistResult, code: str) -> list[RawFinding]:
    """Questions the model answered with "problem" without writing a finding for them (small models forget the second list)."""
    lines, out = code.split("\n"), []
    for row in res.checks:
        m = re.match(r"\s*Q\s*(\d+)", row.function)
        why = row.why.strip()
        if not m or row.verdict != "problem" or len(why) < 25 or not 1 <= int(m.group(1)) <= len(asked):
            continue
        lead = asked[int(m.group(1)) - 1]
        said = next((int(n) for n in re.findall(r"(?i)\blines? (\d+)", why) if 0 < int(n) <= len(lines) and lines[int(n) - 1].strip()), 0)
        line = said if said and abs(said - lead.line) <= 40 else lead.line        # the answer names the line that decides it
        known = [*res.findings, *out]
        if any(abs(f.line - n) <= 5 or f.line <= n <= f.end_line for f in known for n in (line, lead.line)) or any(f.title == lead.title for f in out):
            continue
        probe = Finding(agent="", line=line, end_line=line, severity="medium", title=why, message="")
        kind, told = verify.category(probe.model_copy(update={"title": lead.title})), verify.category(probe)
        title = lead.title if told in (kind, "other") else re.split(r"(?<=[a-z)])[.;:,] ", re.sub(r"(?i)^lines? [\d-]+:?\s*", "", why))[0][:90]
        out.append(RawFinding(quote=lines[line - 1].strip(), line=line, end_line=line, severity="high" if lead.role == "security" else "medium",
                              title=title, message=why[:400]))
    return out


def make_specialist(kind: str) -> Callable[[State, RunnableConfig], dict]:
    name = prompts.ROLES[kind][0]

    def node(state: State, config: RunnableConfig) -> dict:
        def work():
            rt = _rt(config)
            if kind not in state.get("selected", []):
                return {"_status": "skip", "_note": "not needed for this file (supervisor)"}
            combined = rt.options.mode == "fast" and kind == "bug"
            cl = rt.client("single" if combined else kind)
            code, change = state["code"], state.get("change")
            chunks = [] if combined else _context_for(config, kind, cl, state.get("context"))
            every = leads.find(code, state["language"], "\n".join(c.text for c in chunks))
            entries = leads.entry_points(code) if kind == "security" else ""

            def ask(part: windows.Part) -> list[leads.Lead]:
                if combined:
                    return []
                return leads.for_role(every, kind) if part.whole or not part.start else leads.for_role(every, kind, part.start, part.end)

            def prompt(part: windows.Part) -> str:
                if combined:
                    return prompts.single_agent_prompt(state["filename"], state["language"], code, change, rt.options.rules, part)
                return prompts.specialist_prompt(kind, state["filename"], state["language"], code, state.get("plan"), chunks, change,
                                                 rt.options.rules if kind != "performance" else (), part, ask(part), entries)
            parts = windows.in_parts(code, cl, prompt, change)
            got, stats, errors = _answers(config, kind, cl, code, parts, prompt, SpecialistResult)
            # overlapping parts may report the same problem twice: cleaned together, it counts once
            reported = [f for part, res in got for f in [*res.findings, *_answered_yes(ask(part), res, code)]]
            found = clean_findings(reported, code, agent="Reviewer" if combined else name)
            _log(config, kind, " · ".join(f"L{f.line} {f.title}" for f in found) or "no findings")
            out = {"findings": found, "_count": f"{len(found)} finding{'s' if len(found) != 1 else ''}", "_profile": _sum_stats(stats)}
            if len(parts) > 1:
                out["_note"] = f"{len(parts)} parts" + (f", {len(errors)} failed" if errors else "")
            return {**out, "errors": errors} if errors else out
        return _run(config, kind, work)
    return node


def test_writer_node(state: State, config: RunnableConfig) -> dict:
    def work():
        rt = _rt(config)
        lang = state["language"]
        if lang not in sandbox.SUPPORTED or sandbox.mode_for(lang) == "off":
            return {"test_source": "", "_status": "skip", "_note": sandbox.why_off(lang)}
        if "tests" not in state.get("selected", []):
            return {"test_source": "", "_status": "skip", "_note": "not run in this mode"}
        calls: list[dict | None] = []

        def request(role: str, mode: str) -> Callable[[Sequence[str], str], str]:
            def ask(only: Sequence[str], level: str) -> str:
                cl = rt.client(role)
                planned = routing.tier_of(routing.resolve("tests", mode, rt.risk))

                def text(actual: str, listing: str | None) -> str:
                    return prompts.test_writer_prompt(state["filename"], lang, state["code"], state.get("plan"), only,
                                                      testwriter.how_many(len(only), planned, actual), listing)
                listing = _listing(cl, state["code"], set(only), lambda shown: text(planned, shown))
                if listing:
                    _log(config, "tests", "the file does not fit into one request: tests are written for "
                         + ("the functions of this group that are shown" if only else "the functions at its start"), "warn")

                def prompt(actual: str) -> str:
                    return text(actual, listing)
                start = planned if level == "full" else routing.next_tier(planned)   # a retry asks for fewer tests
                if isinstance(cl, RoutedClient):
                    return cl.generate(prompt(start), TestSuite,
                                       prompt_for=lambda m: prompt(routing.lower_tier(start, routing.tier_of(m))),
                                       budget=testwriter.budget(level, lang)).tests
                return cl.generate(prompt(start), TestSuite).tests

            def timed(only: Sequence[str], level: str) -> str:
                tests = ask(only, level)
                calls.append(_stats(rt.client(role)))
                return tests
            return timed
        source = testwriter.write(request("tests", rt.options.mode), request("tests_retry", "standard"), state["code"], lang,
                                  lambda m, lvl: _log(config, "tests", m, lvl))
        n = sandbox.count_tests(source, lang)
        _log(config, "tests", f"wrote {n} {lang} tests")
        return {"test_source": source, "_count": f"{n} tests", "_profile": _sum_stats(calls)}
    out = _run(config, "tests", work)
    out.setdefault("test_source", "")
    return out


MAX_TEST_REPAIRS = 2


def sandbox_node(state: State, config: RunnableConfig) -> dict:
    """Validate the generated tests, run them, repair broken tests (max 2 tries), classify every failure."""
    def work():
        rt = _rt(config)
        tests_src = state.get("test_source") or ""
        if not tests_src:
            return {"tests": [], "sandbox_mode": "off", "sandbox_log": "", "_status": "skip", "_note": "no tests to run"}
        lang, code = state["language"], state["code"]
        module = state["filename"].replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
        log_parts, attempts = [], 0
        while True:
            run = testvalidity.run_validated(code, tests_src, lang, state.get("repo_dir"), module,
                                             fixes.sort_direction_repair(code, lang))
            log_parts.append(f"--- attempt {attempts + 1} (exit code {run.report.exit_code if run.report else 'none'})\n"
                             f"{run.report.log if run.report else 'no test was run'}")
            errors = run.repair_reasons
            if not errors or attempts >= MAX_TEST_REPAIRS:
                break
            attempts += 1
            _log(config, "tests", f"no usable generated test ({'; '.join(errors)[:200]}): repair {attempts}/{MAX_TEST_REPAIRS}", "warn")
            cl = rt.client("tests")

            def repair(listing: str | None, tests: str = tests_src, errors: list[str] = errors) -> str:
                return prompts.test_repair_prompt(state["filename"], lang, code, tests, errors, listing)
            called = windows.defined_names(code) & set(windows.NAMES.findall(tests_src))
            fixed = cl.generate(repair(_listing(cl, code, called, repair)), TestSuite)
            tests_src = fixed.tests
        tests_src, results = run.tests, run.results
        report = run.report or sandbox.SandboxReport([], sandbox.mode_for(lang), stats={"mode": sandbox.mode_for(lang)})
        if run.rejected:
            _log(config, "tests", f"{run.rejected} generated test(s) rejected as invalid: "
                 + "; ".join(f"{i.name} ({i.problem})" for i in run.infos if i.problem)[:300], "warn")
        unsure = [r for r in results if r.outcome == "inconclusive"]
        if unsure and "judge" in state.get("selected", []):
            items = [(r, verify._test_body(tests_src, r.name)) for r in unsure]
            try:
                cl = rt.client("judge")
                room = windows.capacity(cl) - CRITIC_ROOM

                def fits(some: Sequence[tuple[TestResult, str]]) -> bool:
                    whole = testcheck.judge_prompt(state["filename"], code, list(some))
                    return windows.tokens(whole) <= windows.capacity(cl) or \
                        windows.tokens(testcheck.judge_prompt(state["filename"], code, list(some), "")) <= room
                for some in windows.batches(items, fits):
                    def judge(listing: str | None, some: list[tuple[TestResult, str]] = some) -> str:
                        return testcheck.judge_prompt(state["filename"], code, some, listing)
                    called = windows.defined_names(code) & set(windows.NAMES.findall("\n".join(body for _, body in some)))
                    testcheck.apply_verdicts(results, cl.generate(judge(_listing(cl, code, called, judge)), testcheck.Verdicts))
            except Exception as e:  # the judge is optional; failures stay inconclusive
                _log(config, "judge", f"test judge failed: {str(e)[:150]}", "warn")
        counts = testcheck.outcome_counts(results)
        early = {i.name for i in run.infos if i.problem}
        ran = [r for r in results if r.name not in sandbox.PHASES and r.name not in early]
        passed = sum(r.ok for r in ran)
        _log(config, "sandbox", f"[{report.mode}] {sandbox.count_tests(tests_src, lang) + len(early)} written · {len(early)} rejected · {len(ran)} ran · "
             f"{passed} passed · outcomes {counts} · exit code {report.exit_code}"
             + (f" · {attempts} repair(s)" if attempts else ""), "warn" if passed < len(ran) else "info")
        for r in results:
            if not r.ok:
                _log(config, "sandbox", f"{r.name} [{r.outcome}]: {r.error[:160]} — {r.reason}", "warn")
        stats = {**report.stats, "repairs": attempts, "outcomes": counts, "rejected": len(early)}
        _log(config, "sandbox", f"run stats: {stats.get('duration_s')}s · collected {stats.get('collected')} · executed "
             f"{stats.get('executed')} · passed {stats.get('passed')} · failed {stats.get('failed')} · skipped "
             f"{stats.get('skipped')}" + (" · output truncated" if stats.get("output_truncated") else ""))
        return {"tests": results, "sandbox_mode": report.mode, "sandbox_log": "\n".join(log_parts)[-4000:],
                "test_source": tests_src, "sandbox_stats": stats,
                "_count": f"{passed}/{len(ran)} passed", "_note": f"{report.mode} sandbox"
                + (f" · {attempts} repair(s)" if attempts else "")}
    out = _run(config, "sandbox", work)
    out.setdefault("tests", [])
    out.setdefault("sandbox_mode", "off")
    out.setdefault("sandbox_log", "")
    return out


def _critique(state: State, config: RunnableConfig, cl: LLMClient, raw: list[Finding], facts: list[Finding],
              tests: list[TestResult]) -> tuple[CriticResult, list[dict | None], list[Finding], list[str]]:
    """The critic's answer. When the file and its findings do not fit into one prompt, the findings are judged in groups, each
    with the code around them. Returns the answer, the call profiles, the findings of groups that got no answer, and the errors."""
    rt, code = _rt(config), state["code"]
    limit = windows.capacity(cl)

    ids = {id(f): f"F{i}" for i, f in enumerate(raw, 1)}

    def prompt(some: Sequence[Finding], tools: Sequence[Finding], listing: str | None) -> str:
        return prompts.critic_prompt(state["filename"], state["language"], code, some, tests, "", state.get("sandbox_mode", "off"),
                                     tools, rt.options.rules, listing, [ids[id(f)] for f in some], rt.options.feedback)
    whole = prompt(raw, facts, None)
    if windows.tokens(whole) <= limit and len(raw) <= 2 * CRITIC_BATCH:
        return cl.generate(whole, CriticResult), [_stats(cl)], [], []

    def near(some: Sequence[Finding]) -> list[Finding]:
        return [t for t in facts if not some or any(abs(t.line - f.line) <= 40 for f in some)][:30]

    def fits(some: Sequence[Finding]) -> bool:
        return len(some) <= CRITIC_BATCH and windows.tokens(prompt(some, near(some), "")) + CRITIC_ROOM <= limit
    groups = windows.batches(sorted(raw, key=lambda f: f.line), fits) or [[]]
    if len(groups) > 1:
        _log(config, "critic", f"{len(raw)} findings do not fit into one request with their code: {len(groups)} groups")
    done: list[CriticResult] = []
    stats, unjudged, errors = [], [], []
    last: Exception | None = None
    for some in groups:
        if rt.cancelled():
            raise Cancelled()
        focus = [n for f in some for n in range(f.line, f.end_line + 1)] or \
            windows.function_lines(code, {n for t in tests if not t.ok for n in windows.NAMES.findall(t.target)})
        listing = windows.around(code, focus, limit - windows.tokens(prompt(some, near(some), "")))
        try:
            done.append(cl.generate(prompt(some, near(some), listing), CriticResult))
            stats.append(_stats(cl))
        except Exception as e:
            last = e
            unjudged += some
            errors.append(f"critic: {len(some)} finding(s) from line {some[0].line if some else 1} on were not judged: {str(e)[:200]}")
    if not done and last is not None:
        raise last
    if len(done) == 1 and not unjudged:
        return done[0], stats, [], errors
    merged = CriticResult(risk=min((d.risk for d in done), key=SEV_ORDER.__getitem__), summary="",
                          kept=[f for d in done for f in d.kept], removed=[r for d in done for r in d.removed])
    return merged, stats, unjudged, errors


def _apply_verdicts(res: CriticResult, judged: list[Finding], facts: list[Finding], tests: list[TestResult], code: str,
                    strict: bool = True, unjudged: Sequence[Finding] = ()) -> tuple[list[Finding], list[RemovedFinding], list[str], list[Finding]]:
    """What the critic's answer does to the findings. Their place and words stay as the agents wrote them; the critic may set the
    severity, add evidence and a fix, and remove a finding when it shows why (verify.may_remove). A finding it forgets stays.
    Returns the kept findings, the removed ones, the titles it wanted to remove without a reason that counts, and findings it
    made up. `strict=False` (the benchmark without a verifier): the critic decides alone."""
    names = {f"F{i}": f for i, f in enumerate(judged, 1)}

    def named(row: CriticFinding | RemovedFinding) -> Finding | None:
        found = names.get(row.id.strip().upper())
        title = row.title.strip().lower()
        if found is not None and (isinstance(row, RemovedFinding) or abs(found.line - row.line) <= 6 or found.title.strip().lower() == title):
            return found
        return next((f for f in judged if f.title.strip().lower() == title), None)
    confirmed: dict[int, Finding] = {}
    others: list[CriticFinding] = []
    for row in res.kept:
        f = named(row)
        if f is None or id(f) in confirmed:
            others.append(row)
            continue
        confirmed[id(f)] = f
        f.severity = row.severity
        if row.evidence.strip() and row.evidence not in f.evidence:
            f.evidence = f"{f.evidence}; {row.evidence}" if f.evidence else row.evidence
        if not f.fix.strip() and row.fix.strip() and (row.line, row.end_line) == (f.line, f.end_line):
            f.fix = clean_findings([row], code)[0].fix
    left = [f for f in judged if id(f) not in confirmed]
    for c in verify.disown(clean_findings(others, code)):          # without an id: the same place and subject as a raw finding
        f = verify._covered(c, left)
        if f is not None and id(f) not in confirmed:
            confirmed[id(f)] = f
            f.severity, f.evidence, f.fix = c.severity, f.evidence or c.evidence, f.fix or (c.fix if (c.line, c.end_line) == (f.line, f.end_line) else "")
    extra = [c for c in verify.disown(clean_findings(others, code)) if verify._covered(c, judged) is None]
    own = verify.not_reported(extra, [], facts, tests) if strict else []
    removed, doubted, gone = [], [], set()
    for row in res.removed:
        f = named(row)
        if f is None or id(f) in confirmed or id(f) in gone:
            continue
        rest = [g for g in judged if g is not f and id(g) not in gone]
        ground = verify.may_remove(f, rest, row.proof, code) if strict else "critic"
        if ground:
            gone.add(id(f))
            removed.append(RemovedFinding(agent=f.agent, title=f.title, reason=row.reason + (f" ({ground})" if strict else ""), proof=row.proof))
        else:
            doubted.append(f.title)
            note = f"the critic doubted this: {row.reason.strip()[:200]}"
            f.evidence = f"{f.evidence}; {note}" if f.evidence else note
    silent = {id(f) for f in unjudged}                 # the critic did not answer for these
    kept = []
    for f in judged:
        if id(f) in gone:
            continue
        if id(f) in confirmed or strict and (f.severity not in ("low", "info") or id(f) in silent):
            kept.append(f)
        else:
            removed.append(RemovedFinding(agent=f.agent, title=f.title, reason="the critic did not keep this minor remark" if strict else "not kept by the critic"))
    return kept + [c for c in extra if not any(c is o for o in own)], removed, doubted, own


def critic_node(state: State, config: RunnableConfig) -> dict:
    raw = state.get("findings", [])
    facts = state.get("static_findings", []) + state.get("quality_findings", []) + state.get("slop_findings", [])
    tests = state.get("tests", [])
    code, filename = state["code"], state["filename"]
    rejected: list[RemovedFinding] = []
    verifying = _rt(config).options.use_verifier
    # verify the AI findings BEFORE the critic: findings the code supports may not be removed by it
    if verifying:
        raw_checked, raw_rejected = verify.verify([f.model_copy() for f in raw], code)
        raw_checked = verify.same_problem(raw_checked, code)
    else:  # benchmark ablation "multi-agent without verification": raw findings pass unchecked
        raw_checked, raw_rejected = [f.model_copy() for f in raw], []
    supported = [f for f in raw_checked if f.status in ("supported", "confirmed")] if verifying else []
    restored: list[Finding] = []
    added: list[RemovedFinding] = []                   # the critic's own inventions, dropped

    def finalize(kept: list[Finding]) -> list[Finding]:
        if not verifying:
            return policy.apply(list(kept) + list(facts), filename, code)[:max_comments(code)]
        checked, dropped = verify.verify(kept, code)
        rejected.extend(d for d in dropped if d.title not in {r.title for r in rejected})
        for f in supported:
            if verify._covered(f, checked) is None:
                f.evidence = (f.evidence + "; " if f.evidence else "") + "restored: the code shows the pattern this claim needs"
                checked.append(f)
                restored.append(f)
        final = verify.protect(checked, facts, tests, code, state.get("test_source", ""))
        final, unproven = verify.settle_unproven(verify.dedupe(policy.apply(final, filename, code)), tests,
                                                 state.get("test_source", ""), code)
        rejected.extend(unproven)
        final = sorted(final + policy.apply([f.model_copy() for f in state.get("rule_findings", [])], filename, code), key=lambda f: (SEV_ORDER[f.severity], f.line))
        limit = max_comments(code)
        if len(final) > limit:
            _log(config, "critic", f"{len(final) - limit} of {len(final)} findings left out: a file of this length gets at most {limit}", "warn")
        return final[:limit]

    def before(final: list[Finding]) -> int:
        return len(raw) + len(facts) + len(state.get("rule_findings", [])) + sum(f.rule_id == "sandbox-test" for f in final)

    def work():
        rt = _rt(config)
        source_bugs = [t for t in tests if t.outcome == "source_bug"]
        if not raw and not source_bugs:                     # opinions about tests alone do not need the critic
            final = finalize([])
            return {"_result": (policy.overall_risk(final), verify.summarize(final, 0, tests), final, []),
                    "_count": f"{before(final)} → {len(final)}", "_status": "done" if "critic" in state.get("selected", []) else "skip"}
        if "critic" not in state.get("selected", []):
            rejected.extend(raw_rejected)
            final = finalize(raw_checked)
            return {"_result": (policy.overall_risk(final), verify.summarize(final, len(rejected), tests), final, []),
                    "_status": "skip", "_note": "verifier only in this mode"}
        if verifying and raw_checked and all(f.status in ("supported", "confirmed") for f in raw_checked):
            # Phase 5: the critic may not remove a finding the code supports (finalize restores it), so with every
            # remaining AI finding supported or confirmed its call could not change the result. Rejected ones are
            # already gone (deterministic verifier).
            rejected.extend(raw_rejected)
            final = finalize(raw_checked)
            return {"_result": (policy.overall_risk(final), verify.summarize(final, len(rejected), tests), final, []),
                    "_status": "skip", "_count": f"{before(final)} → {len(final)}",
                    "_note": "every AI finding is supported by the code: nothing for the critic to remove"}
        cl = rt.client("critic")
        res, stats, unjudged, problems = _critique(state, config, cl, raw_checked, facts, tests)
        rejected.extend(raw_rejected)
        kept_by_critic, removed, doubted, own = _apply_verdicts(res, raw_checked, facts, tests, code, verifying, unjudged)
        added.extend(RemovedFinding(agent=verify.CRITIC, title=f.title,
                                    reason="Verifier: added by the critic; no agent, tool or test reported it") for f in own
                     if f.title.strip().lower() not in {r.title.strip().lower() for r in raw_rejected})
        final = finalize(kept_by_critic)
        # A finding is never in both lists: what finalize put back (tool facts, claims the code supports) was not removed
        # (laptop: unused imports "removed: pure style" yet still in the review).
        final_titles = {f.title.strip().lower() for f in final}
        removed = [r for r in removed if r.title.strip().lower() not in final_titles]
        if doubted:
            _log(config, "verifier", f"kept {len(doubted)} finding(s) the critic wanted to remove without proof in the code: "
                 + ", ".join(doubted)[:200], "info")
        _log(config, "critic", f"{len(raw)} AI findings → {len(res.kept)} kept by critic · {len(rejected)} rejected by "
             f"verifier · {len(restored)} restored · {len(final)} final (with {len(facts)} tool facts)")
        for r in added:
            _log(config, "verifier", f"dropped '{r.title}': {r.reason[10:]}", "warn")
        for r in rejected:
            _log(config, "verifier", f"rejected '{r.title}': {r.reason[10:]}", "warn")
        for f in restored:
            _log(config, "verifier", f"restored '{f.title}': the critic removed it, but the code supports it", "warn")
        summary = res.summary if res.summary and not rejected and not restored and not added and len(final) == len(res.kept) \
            and all(f.status != "unverified" for f in final) else \
            verify.summarize(final, len(rejected), tests)
        return {"_result": (policy.overall_risk(final), summary, final, removed),
                "_count": f"{before(final)} → {len(final)}", "_profile": _sum_stats(stats), **({"errors": problems} if problems else {})}

    out = _run(config, "critic", work)
    result = out.pop("_result", None)
    if result is None:  # critic failed: verified raw findings + facts
        final = finalize(raw_checked)
        rejected.extend(raw_rejected)
        result = (policy.overall_risk(final), "The critic failed, so verified raw findings are shown without filtering.", final, [])
    risk, summary, kept, removed = result
    removed = [r if isinstance(r, RemovedFinding) else RemovedFinding(**r) for r in removed]
    # a failing test that proves a bug nobody reported is a finding of its own, so it belongs to the "before" side too:
    # the final number can never be higher than the raw one
    total_raw = before(kept)
    from_tests = total_raw - len(raw) - len(facts) - len(state.get("rule_findings", []))
    counts = {
        "static": len(facts), "ai_raw": len(raw), "from_tests": from_tests, "total_raw": total_raw,
        "rejected_by_verifier": len(rejected), "removed_by_critic": len(removed), "restored": len(restored),
        "final": len(kept),
    }
    counts["merged_duplicates"] = max(0, counts["total_raw"] - counts["final"] - counts["rejected_by_verifier"]
                                      - counts["removed_by_critic"] + counts["restored"])
    review = Review(
        filename=filename, language=state["language"], risk=risk, summary=summary,
        findings=kept, removed=removed + rejected + added, raw_count=total_raw, tests=tests,
        ai_findings=[f.model_copy() for f in raw],
        test_source=state.get("test_source", ""), sandbox_mode=state.get("sandbox_mode", "off"),
        sandbox_log=state.get("sandbox_log", ""), sandbox_stats=state.get("sandbox_stats", {}), context=state.get("context", []), repo=state.get("repo", {}),
        static_tools=state.get("static_tools", []), agents_run=state.get("selected", []), counts=counts,
        tool_status=state.get("tool_status", {}),
    )
    out["review"] = review
    return out


def fix_node(state: State, config: RunnableConfig) -> dict:
    """Fix agent + regression validation for verified findings (see core/fixes.py)."""
    review: Review | None = state.get("review")

    def work():
        rt = _rt(config)
        if review is None:
            return {"_status": "skip", "_note": "no review"}
        def settle(made: list, before: list[Finding] | None = None) -> None:
            if before is None:                         # what the tools said about this file is already known in this review
                before = state.get("static_findings", []) + state.get("quality_findings", [])
            fixes.settle_suggestions(review.findings, made, state["filename"], state["language"], state["code"] if rt.options.use_fixes else "", before)
        if "fix" not in state.get("selected", []) or not rt.options.use_fixes:
            settle([])
            return {"_status": "skip", "_note": "not run in this mode"}
        s = get_settings()
        change = state.get("change")               # a review of a change does not spend fix time on code it did not touch
        wanted = [f for f in review.findings if f.category != "slop" and not f.rule_id.startswith("custom:") and (change is None or change.in_scope(f.line, f.end_line))]
        todo = fixes.candidates(wanted, review.tests, s.fix_max_findings, state["code"], state["filename"],
                                state["language"], state.get("repo_dir"))
        if not todo:
            settle([])
            return {"_status": "skip", "_note": "no verified finding with a local fix"}
        code, filename, lang = state["code"], state["filename"], state["language"]
        before = fixes.facts(filename, lang, code)
        made = []

        def fix_client(f: Finding) -> LLMClient:
            need = routing.fix_need(f.severity, f.category)
            return rt.client(f"fix_{need}" if need else "fix")
        for f in todo:
            if rt.cancelled():
                raise Cancelled()
            fx = fixes.propose(filename=filename, language=lang, code=code, finding=f, tests=review.tests,
                               test_source=review.test_source, repo_dir=state.get("repo_dir"), before_facts=before,
                               client=lambda f=f: fix_client(f), max_iterations=s.fix_max_iterations,
                               log_fn=lambda m, lvl: _log(config, "fix", m, lvl))
            made.append(fx)
        review.fixes = made
        settle(made, before)
        n_ok = sum(x.status == "verified" for x in made)
        return {"review": review, "_count": f"{n_ok}/{len(made)} verified",
                "_note": ", ".join(f"{x.id} {x.status}" for x in made)}
    out = _run(config, "fix", work)
    if review is not None:
        out["review"] = review
    return out


# ---------------- build + run ----------------

def build_graph() -> CompiledStateGraph:
    g = StateGraph(State)
    g.add_node("retrieve", retrieve_node)
    g.add_node("planner", planner_node)
    g.add_node("static", static_node)
    for kind in ("bug", "security", "performance"):
        g.add_node(kind, make_specialist(kind))
    g.add_node("test_writer", test_writer_node)
    g.add_node("sandbox", sandbox_node)
    g.add_node("critic", critic_node)
    g.add_node("quality", quality_node)
    g.add_node("slop", slop_node)
    g.add_node("rules", rules_node)
    g.add_node("fix", fix_node)
    g.add_edge(START, "retrieve")
    g.add_edge("retrieve", "planner")
    g.add_edge("retrieve", "static")
    g.add_edge("retrieve", "quality")
    for branch in ("bug", "security", "performance", "test_writer"):
        g.add_edge("planner", branch)
    g.add_edge("test_writer", "sandbox")
    g.add_edge("planner", "slop")
    g.add_edge("planner", "rules")
    g.add_edge(["bug", "security", "performance", "slop", "rules", "sandbox", "static", "quality"], "critic")
    g.add_edge("critic", "fix")
    g.add_edge("fix", END)
    return g.compile()


_GRAPH = None


# clients that share an agent role but need another model or priority: name -> (role, mode, need)
VARIANTS = {"tests_retry": ("tests", "standard", ""),        # the second chance of the test writer: standard mode's model
            "fix_priority": ("fix", "", "priority"), "fix_minor": ("fix", "", "minor")}


def run_review(filename: str, code: str, repo_dir: str | None = None, emit: Emit | None = None,
               cancelled: Callable[[], bool] | None = None, client: Callable[[str], LLMClient] | None = None,
               options: Options | None = None, change: ChangeContext | None = None) -> Review:
    """The single pipeline entry point. `change`: the diff of the file, when a change is reviewed (core/pr_reviewer.py);
    without it the whole file is reviewed. Traced as one `review` span with one child span per agent; metrics are
    recorded when it returns (core/observability.py)."""
    opts = options or Options()
    with obs.span("review", mode=opts.mode, language=language_of(filename), lines=line_count(code)) as sp:
        review = _run_review(filename, code, repo_dir, emit, cancelled, client, opts, change)
        sp.set_attribute("findings", len(review.findings))
        sp.set_attribute("tokens", review.tokens)
        sp.set_attribute("cached", review.cached)
        sp.set_attribute("model_switches", review.model_switches)
    obs.observe_review(review)
    return review


def _run_review(filename: str, code: str, repo_dir: str | None, emit: Emit | None,
                cancelled: Callable[[], bool] | None, client: Callable[[str], LLMClient] | None,
                options: Options, change: ChangeContext | None = None) -> Review:
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = build_graph()
    code = code.replace("\r\n", "\n").rstrip() + "\n"
    emit = emit or (lambda e: None)
    clients: dict[str, LLMClient] = {}

    def get(role: str) -> LLMClient:  # one client per role per run, so usage is counted per role
        if role not in clients:
            base, mode, need = VARIANTS.get(role, (role, "", ""))
            clients[role] = cl = client(base) if client else get_client(base, mode or opts.mode, rt.risk, need)
            if isinstance(cl, RoutedClient):
                cl.on_event = lambda msg, lvl: emit({"type": "log", "tag": "model", "msg": f"{role}: {msg}", "level": lvl})
        return clients[role]

    opts = options or Options()
    language = language_of(filename)
    risk = routing.risk_of(code)
    routes = routing.routing_table(opts.mode, risk)
    rt = Runtime(emit=emit, client=get, cancelled=cancelled or (lambda: False), options=opts, risk=risk)
    start = time.perf_counter()
    emit({"type": "log", "tag": "review", "msg": f"{filename} · {line_count(code)} lines · {language} · {opts.mode} mode"
          f" · risk {risk}", "level": "info"})
    if client is None:
        from core.llm import check_allowed
        check_allowed(get_settings().llm_provider)  # no code leaves the machine unless LLM_PROVIDER says so
        if get_settings().llm_fallback_provider:
            check_allowed(get_settings().llm_fallback_provider)
        emit({"type": "log", "tag": "routing", "level": "info",
              "msg": " · ".join(f"{r}={m}" for r, m in routes.items() if r in ("planner", "single", "bug", "security",
                                                                              "performance", "tests", "critic", "judge"))
              + f" · max {get_settings().llm_max_concurrency} model call(s) at a time"})
        _tell_where_code_goes(emit, routes)
        ckey = cache.review_key(filename, code, opts.mode, routes, repo_dir, opts)
        if change is not None:
            ckey = cache.key(ckey, change.digest())
        if get_settings().review_cache:
            hit = cache.get_review(ckey)
            obs.count(obs.CACHE, "review", "hit" if hit else "miss")
            if hit:
                review = Review.model_validate(hit)
                review.cached = True
                emit({"type": "log", "tag": "cache", "level": "info",
                      "msg": "same file and settings were reviewed before: returning the cached review (no model calls)"})
                return review
    loaded_at_start = resources.ollama_loaded() if client is None else None
    with resources.Monitor() as mon:
        final = _GRAPH.invoke(
            {"filename": filename, "language": language, "code": code, "repo_dir": repo_dir, "change": change,
             "findings": [], "errors": [], "timings": {}, "profile": {}, "static_findings": [],
             "quality_findings": [], "tool_status": {}},
            config={"configurable": {"runtime": rt}, "max_concurrency": 4},
        )
    review: Review = final["review"]
    review.resources = mon.summary()
    if rt.risk != risk:
        routes = routing.routing_table(opts.mode, rt.risk)
    review.routing = {r: routes[r] for r in review.agents_run if r in routes} if client is None else {}
    review.timings = final.get("timings", {})
    review.profile = final.get("profile", {})
    queued = sum((p or {}).get("queued") or 0 for p in review.profile.values())
    generating = sum((p or {}).get("model") or 0 for p in review.profile.values())
    limit = get_settings().llm_max_concurrency
    if limit > 1 and queued > 20 and queued > generating:   # with a limit of 1 a queue inside Ollama has another cause
        emit({"type": "log", "tag": "speed", "level": "warn",
              "msg": f"agents waited {queued:.0f}s in the Ollama queue vs {generating:.0f}s generating: Ollama is "
                     f"answering one request at a time. Run scripts/ollama-env.ps1 -Parallel {limit} and restart Ollama."})
    review.errors = final.get("errors", [])
    review.mode = rt.options.mode
    review.phases = phases_of(review.profile, review.timings, loaded_at_start, set(routes.values()) if client is None else set())
    review.seconds = round(time.perf_counter() - start, 2)
    review.models = {VARIANTS.get(role, (role,))[0]: getattr(c, "model", "") for role, c in clients.items()}
    from core.llm import gate
    review.model_switches = gate().switches if client is None else 0
    fallbacks = [f"{role}: {fb}" for role, c in clients.items() for fb in getattr(c, "fallbacks", [])]
    if fallbacks:
        emit({"type": "log", "tag": "fallback", "level": "warn", "msg": "; ".join(fallbacks)})
        review.errors += [f"fallback {f}" for f in fallbacks]
    review.usage = _usage_by_role(clients)
    tokens = sum(u["prompt_tokens"] + u["output_tokens"] for u in review.usage.values())
    review.tokens = tokens
    review.cost_usd = cost_of(review.usage)
    if client is None and get_settings().review_cache and not review.errors:
        cache.put_review(ckey, review.model_dump())
    n = len(review.findings)
    emit({"type": "log", "tag": "done", "msg": f"{n} comment{'s' if n != 1 else ''} · risk {review.risk} · "
          f"{review.seconds}s · {tokens} tokens", "level": "info"})
    return review


TOOL_NODES = ("retrieve", "static", "quality", "sandbox", "fix")


def phases_of(profile: dict, timings: dict, loaded_at_start: list | None, models: set[str]) -> dict:
    """Where the time of one review went (Phase 5 profiling). `model_load_s`, `generating_s` and `ollama_queue_s` come
    from Ollama's own durations; `turn_wait_s` is the time agents waited for their turn at the one-call-at-a-time gate;
    tool, sandbox and fix times are the node times (the sandbox and fix nodes include their model calls, listed
    separately in `profile`). `start` is "cold" when none of the review's models was loaded when it began, "warm" when
    one was, "unknown" without Ollama information (stub models, hosted providers)."""
    p = [v or {} for v in profile.values()]
    loaded = {m.get("model") for m in loaded_at_start or []}
    start = "unknown" if loaded_at_start is None or not models else ("warm" if loaded & models else "cold")
    load = sum(x.get("load") or 0 for x in p)
    model = sum(x.get("model") or 0 for x in p)
    return {"start": start, "model_calls": sum(x.get("calls", 1) for x in p if x.get("model_name") and not x.get("cached")),
            "cached_calls": sum(1 for x in p if x.get("cached")),
            "model_load_s": round(load, 1), "model_unload_s": round(sum(x.get("unload") or 0 for x in p), 1), "generating_s": round(max(0.0, model - load), 1),
            "ollama_queue_s": round(sum(x.get("queued") or 0 for x in p), 1),
            "turn_wait_s": round(sum(x.get("turn_wait") or 0 for x in p), 1),
            **{f"{n}_s": round((timings.get(n) or 0) / 1000, 1) for n in TOOL_NODES}}


def run_static_review(filename: str, code: str, slop_config: SlopConfig | None = None, custom: Sequence[Rule] = ()) -> Review:
    """Deterministic review without any model: static tools + code quality + severity policy, and the slop checks when asked for.
    Used by CI quality gates (`cli.py --static-only`) where no model server is available."""
    code = code.replace("\r\n", "\n").rstrip() + "\n"
    start = time.perf_counter()
    language = language_of(filename)
    found, used, status = static.analyze_with_status(filename, language, code)
    qfound, qstatus = quality.analyze(code, language)
    if slop_config is not None and slop_config.applies(filename):
        qfound = qfound + [f for f in slop.structural(filename, code, language) if slop_config.shown(f.severity)]
    qfound = qfound + rules_engine.check(filename, code, custom)
    if words := rules_engine.in_words(filename, custom):
        qstatus["rules in words"] = f"not run ({len(words)} need a model)"
    findings = policy.apply(found + qfound, filename, code)
    return Review(filename=filename, language=language, risk=policy.overall_risk(findings),
                  summary=verify.summarize(findings, 0, []), findings=findings, raw_count=len(findings),
                  tool_status={**status, **qstatus}, static_tools=used, mode="static", agents_run=["static", "quality"],
                  counts={"static": len(findings), "ai_raw": 0, "total_raw": len(found) + len(qfound),
                          "rejected_by_verifier": 0, "removed_by_critic": 0, "restored": 0, "final": len(findings),
                          "merged_duplicates": max(0, len(found) + len(qfound) - len(findings))},
                  seconds=round(time.perf_counter() - start, 2))


def _usage_by_role(clients: dict[str, LLMClient]) -> dict[str, dict]:
    """Usage per agent role; clients that share a role (VARIANTS) are added up and their models listed."""
    out: dict[str, dict] = {}
    for name, c in clients.items():
        role, u = VARIANTS.get(name, (name,))[0], _usage_of(c)
        if role not in out:
            out[role] = u
            continue
        have = out[role]
        for k in ("calls", "prompt_tokens", "output_tokens", "seconds", "unpriced"):
            have[k] = round(have[k] + u[k], 2)
        have["cost_usd"] = round(have["cost_usd"] + u["cost_usd"], 6)
        have["model"] = ", ".join(dict.fromkeys(x for x in [*have["model"].split(", "), u["model"]] if x))
        have["fallbacks"] += u["fallbacks"]
    return out


def _usage_of(c) -> dict:
    u = getattr(c, "usage", None)
    return {"model": getattr(c, "model", ""), "calls": getattr(u, "calls", 0) or 0,
            "prompt_tokens": getattr(u, "prompt_tokens", 0) or 0, "output_tokens": getattr(u, "output_tokens", 0) or 0,
            "seconds": round(getattr(u, "seconds", 0.0) or 0.0, 2), "fallbacks": list(getattr(c, "fallbacks", []) or []),
            "provider": getattr(c, "provider", "") or "", "cost_usd": round(getattr(u, "cost", 0.0) or 0.0, 6),
            "unpriced": getattr(u, "unpriced", 0) or 0}


def cost_of(usage: dict[str, dict]) -> float | None:
    """Estimated dollars of one review; None when some call went to a hosted model without a known price."""
    if any(u.get("unpriced") for u in usage.values()):
        return None
    return round(sum(u.get("cost_usd") or 0.0 for u in usage.values()), 6)


def _tell_where_code_goes(emit: Emit, routes: dict[str, str]) -> None:
    """Says so when code leaves this machine, and warns about models their provider is about to switch off."""
    from core.llm import is_hosted
    from core.providers.base import RETIRING
    provider = get_settings().llm_provider
    if not is_hosted(provider):
        return
    models = sorted(set(routes.values()))
    emit({"type": "log", "tag": "provider", "level": "warn",
          "msg": f"code is sent to {provider} ({', '.join(models)}); LLM_PROVIDER=ollama keeps it on this machine"})
    for m in models:
        if m in RETIRING:
            emit({"type": "log", "tag": "provider", "level": "warn",
                  "msg": f"{m} is switched off by its provider on {RETIRING[m][0]}; its replacement is {RETIRING[m][1]}"})


def run_single_agent(filename: str, code: str, client: Callable[[str], LLMClient] | None = None) -> Review:
    """Baseline for evals: one prompt (one per part when the file is too long for it), no planner, tests or critic."""
    code = code.replace("\r\n", "\n").rstrip() + "\n"
    start = time.perf_counter()
    language = language_of(filename)
    cl = (client or get_client)("single")

    def prompt(part: windows.Part) -> str:
        return prompts.single_agent_prompt(filename, language, code, part=part)
    raw = [f for part in windows.in_parts(code, cl, prompt) for f in cl.generate(prompt(part), SpecialistResult).findings]
    found, _ = verify.verify(clean_findings(raw, code, agent="Single agent"), code)
    found = policy.apply(found, filename, code)
    return Review(filename=filename, language=language, risk=policy.overall_risk(found), summary="single-agent baseline",
                  findings=found, raw_count=len(found), seconds=round(time.perf_counter() - start, 2),
                  models={"single": model_for("single")})
