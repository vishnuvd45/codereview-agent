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

from core import sandbox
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


def plan(code: str, language: str, mode: str = "standard") -> Plan:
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
        if mode == "deep" or SECURITY_SIGNALS.search(code):
            p.agents.append("security")
            p.reasons["security"] = "deep mode" if mode == "deep" else "code touches data, input, files, network or secrets"
        else:
            p.reasons["security"] = "skipped: no SQL, shell, files, network, crypto or auth code"
        if mode == "deep" or PERFORMANCE_SIGNALS.search(code) and lines > 15:
            p.agents.append("performance")
            p.reasons["performance"] = "deep mode" if mode == "deep" else "code has loops or I/O"
        else:
            p.reasons["performance"] = "skipped: no loops or I/O worth checking"
        if can_test:
            p.agents += ["tests", "judge"]
            p.reasons["tests"] = f"{language} tests can run in the {sandbox.mode_for(language)} sandbox"
        else:
            p.reasons["tests"] = "skipped: " + sandbox.why_off(language)
        p.agents.append("critic")
        p.agents.append("fix")
        p.reasons["fix"] = ("verified findings get a minimal patch, checked in an isolated copy "
                            "(the review's own fix first, the fix model only when needed)")
        if mode == "deep":
            p.agents.append("planner")
            p.reasons["planner"] = "deep mode: a model writes a detailed brief for each specialist"
        else:
            p.reasons["planner"] = "skipped: the supervisor planned this review without a model call"

    calls = sum(1 for a in p.agents if a in ("bug", "security", "performance", "tests", "critic", "planner"))
    # fixes: the review's own replacement is tried first without a model call, so 0 calls is common
    p.model_calls = calls + (1 if "judge" in p.agents else 0)
    lo, hi = {"fast": (10, 40), "standard": (30, 120), "deep": (90, 300)}[mode]
    scale = {"small": 1.0, "medium": 1.6, "large": 2.5}[complexity]
    p.estimate_seconds = f"{int(lo * scale)}–{int(hi * scale)}s on a laptop GPU"
    return p
