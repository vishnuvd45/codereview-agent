"""Supervisor: decides which agents a review needs, from the code itself (no model call).

Review modes
  fast      static analysis + one combined AI reviewer + verifier. No tests, no critic.
  standard  static analysis + only the specialists this code needs + tests (if the sandbox can run them)
            + test judge + critic + verifier. The planner model is skipped; this supervisor plans instead.
  deep      everything: the planner model, all specialists, tests, test judge, critic, verifier.

Skipping agents a file does not need is the largest saving in time and tokens: a file with no SQL,
shell, files, network, crypto or auth code does not need a security model call.
"""
import re
from dataclasses import dataclass, field

from core import sandbox, windows
from core.code_utils import line_count

SECURITY_SIGNALS = re.compile(
    r"(?i)\b(select|insert|update|delete)\b.*\b(from|into|set|where)\b|execute\(|query\(|subprocess|os\.system|"
    r"\beval\(|\bexec\(|pickle|yaml\.load|\bopen\(|fopen|readFile|writeFile|request|http|fetch\(|urllib|socket|"
    r"passw|token|secret|api[_-]?key|auth|jwt|login|session|cookie|crypt|hash|md5|sha1|innerHTML|"
    r"child_process|Runtime\.getRuntime|ProcessBuilder|unserialize|ObjectInputStream|upload|path\.join|"
    r"Statement|PreparedStatement|mysqli|\$_(GET|POST|REQUEST)|params\[|req\.(body|query|params)")
PERFORMANCE_SIGNALS = re.compile(r"(?m)^\s*(for|while)\b|\.forEach\(|\.map\(|\.filter\(|\bfor\s*\(|"
                                 r"execute\(|query\(|\.find\(|readFile|open\(|sorted\(|\.sort\(")
MODES = ("fast", "standard", "deep")
PROMPT_TEXT = 900            # tokens of a specialist's instructions, for the estimate of the number of parts
LOOP = re.compile(r"^\s*(?:for|while|foreach|loop|do)\b|\.(?:forEach|map|filter|reduce|each|times)\s*[({]|\bfor\s*\(")
COSTLY = re.compile(r"execute\(|query\(|\.find\(|\.get\(\s*[\"'`]?https?|fetch\(|requests\.|urlopen|readFile|"
                    r"open\(|fopen|\.read\(|\.write\(|sorted\(|\.sort\(|\.index\(|\.count\(|\bin\s+\w+\s*\)?\s*:?\s*$|"
                    r"\.includes\(|\.indexOf\(|\.contains\(|SELECT|INSERT|UPDATE|re\.compile|new\s+RegExp|sleep\(|"
                    r"\+=\s*(?:str\(|String\(|[\"'`f]|.*\+\s*[\"'`])|\.append\(.*\+|\.copy\(|deepcopy|list\(|\.keys\(\)|\bawait\b|"
                    r"\.join\(")


def performance_reason(code: str) -> str:
    """Why a performance model call is worth it in standard mode, or "" when it is not (Phase 5).

    The performance agent's findings on a small file are about work repeated inside loops (a query, a file read, a
    sort, a membership test on a list, string concatenation) or nested loops. A file without such a loop gives the
    agent nothing to find, and the call costs as much as any other specialist (laptop: 12.2 s generating on orders.py).
    Indentation decides what is inside a loop; it holds for the formatted code of all nine languages."""
    lines = code.split("\n")
    for i, line in enumerate(lines):
        if not LOOP.search(line) or line.lstrip().startswith(("#", "//", "*")):
            continue
        indent = len(line) - len(line.lstrip())
        body = []
        for nxt in lines[i + 1:i + 60]:
            if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= indent and not nxt.strip().startswith(("}", ")", "end")):
                break
            body.append(nxt)
        if len(LOOP.findall(line)) > 1 or len(re.findall(r"\.(?:forEach|map|filter|reduce|some|every|find)\(", line)) > 1:
            return f"nested loop at line {i + 1}"
        stripped = line.lstrip()
        if re.match(r"(?:for|while)\b[^:]*:\s*\S", stripped) and not stripped.startswith(("for (", "for(")):
            rest = stripped.split(":", 1)[1]           # one-line Python loop: `for x in xs: total += x`
        elif stripped.startswith(("for", "while", "foreach", "loop", "do")):
            rest = ""                                  # the loop header itself (`for o in orders:`) is not loop work
        else:
            rest = line[LOOP.search(line).end():]      # `.forEach(x => ...)` written on one line
        for b in [rest] + body:
            if LOOP.search(b):
                return f"nested loop at line {i + 1}"
            if COSTLY.search(b):
                return f"repeated work inside the loop at line {i + 1}"
    return ""


@dataclass
class Plan:
    mode: str
    agents: list[str] = field(default_factory=list)   # bug, security, performance, tests, planner, critic, judge, fix
    reasons: dict[str, str] = field(default_factory=dict)
    complexity: str = "small"
    lines: int = 0
    functions: int = 0
    model_calls: int = 0
    estimate_seconds: str = ""


def plan(code: str, language: str, mode: str = "standard", place: str = "") -> Plan:
    """`place`: what the codebase index says about the file (core/indexer.py `brief`)."""
    mode = mode if mode in MODES else "standard"
    lines = line_count(code)
    functions = len(re.findall(r"(?m)^\s*(def |function |func |fn |public |private |protected |static )", code))
    complexity = "small" if lines <= 120 else "medium" if lines <= 400 else "large"
    p = Plan(mode=mode, lines=lines, functions=functions, complexity=complexity)
    can_test = language in sandbox.SUPPORTED and sandbox.mode_for(language) != "off"

    if mode == "fast":
        p.agents = ["bug"]
        p.reasons = {"bug": "one combined reviewer (bugs, security, performance)",
                     "fix": "fast mode does not generate or verify fixes",
                     "tests": "fast mode does not run tests", "critic": "fast mode uses the verifier only"}
    else:
        p.agents = ["bug"]
        p.reasons["bug"] = "always runs"
        entry = "HTTP endpoints:" in place
        if mode == "deep" or entry or SECURITY_SIGNALS.search(code):
            p.agents.append("security")
            p.reasons["security"] = "deep mode" if mode == "deep" else "code touches data, input, files, network or secrets" if SECURITY_SIGNALS.search(code) \
                else "the file answers HTTP requests"
        else:
            p.reasons["security"] = "skipped: no SQL, shell, files, network, crypto or auth code"
        perf = performance_reason(code) if PERFORMANCE_SIGNALS.search(code) else ""
        if mode == "deep" or complexity != "small" and PERFORMANCE_SIGNALS.search(code) or perf:
            p.agents.append("performance")
            p.reasons["performance"] = ("deep mode" if mode == "deep" else perf or
                                        f"{complexity} file with loops or I/O")
        else:
            p.reasons["performance"] = "skipped: no loop that repeats I/O, queries, sorting or nested work"
        if can_test:
            p.agents += ["tests", "judge"]
            p.reasons["tests"] = f"{language} tests can run in the {sandbox.mode_for(language)} sandbox"
        else:
            p.reasons["tests"] = "skipped: " + sandbox.why_off(language)
        p.agents.append("slop")
        p.reasons["slop"] = "checks for code that says or does nothing; a model looks too " + ("in deep mode" if mode == "deep" else "when the checks find several signs")
        p.agents.append("critic")
        p.agents.append("fix")
        p.reasons["fix"] = ("verified findings get a minimal patch, checked in an isolated copy "
                            "(the review's own fix first, the fix model only when needed)")
        if mode == "deep":
            p.agents.append("planner")
            p.reasons["planner"] = "deep mode: a model writes a detailed brief for each specialist"
        else:
            p.reasons["planner"] = "skipped: the supervisor planned this review without a model call"

    # a file that is too long for one request is read in parts (core/windows.py), by each agent that searches it
    parts = len(windows.split(code, windows.capacity(None) - PROMPT_TEXT))
    calls = sum(parts if a in ("bug", "security", "performance", "planner") else 1 for a in p.agents
                if a in ("bug", "security", "performance", "tests", "critic", "planner"))
    # fixes: the review's own replacement is tried first without a model call, so 0 calls is common
    p.model_calls = calls + (1 if "judge" in p.agents else 0)
    lo, hi = {"fast": (10, 40), "standard": (30, 120), "deep": (90, 300)}[mode]
    scale = {"small": 1.0, "medium": 1.6, "large": 2.5}[complexity]
    p.estimate_seconds = f"{int(lo * scale)}–{int(hi * scale)}s on a laptop GPU"
    return p
