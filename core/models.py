"""Data shapes shared by every agent.

Each agent must answer with JSON that matches one of these schemas.
Ollama enforces the schema while generating; Pydantic validates it afterwards.
"""
import re
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, computed_field, field_validator, model_validator

Severity = Literal["critical", "high", "medium", "low", "info"]
Confidence = Literal["high", "medium", "low"]
# confirmed: proven by a tool rule or a failing test | supported: the code shows the pattern the claim needs
# unverified: an AI claim with no independent evidence | rejected: the code contradicts the claim
Status = Literal["confirmed", "supported", "unverified", "rejected"]


# ---------- what the LLM returns ----------

class Focus(BaseModel):
    bug: str = Field(default="", description="What the bug hunter should check")
    security: str = Field(default="", description="What the security agent should check")
    performance: str = Field(default="", description="What the performance agent should check")
    tests: str = Field(default="", description="Functions and edge cases the test writer should cover")


class Plan(BaseModel):
    purpose: str = Field(description="One sentence: what this code does")
    risk_areas: list[str] = Field(default_factory=list, description="Up to 5 short phrases")
    focus: Focus = Field(default_factory=Focus)


SEVERITY_WORDS = {"severe": "critical", "major": "high", "moderate": "medium", "warning": "medium", "minor": "low", "informational": "info", "information": "info", "none": "info"}


def _tidy(row: object) -> object:
    """A model's finding with small slips repaired ("High", line "14-16", null for no fix), so that one slip does not cost the
    whole answer. Models without an enforced schema make them."""
    if not isinstance(row, dict):
        return row
    out = {k: "" if v is None and k in ("quote", "title", "message", "fix", "agent", "evidence", "id") else v for k, v in row.items()}
    sev = str(out.get("severity") or "medium").strip().lower()
    out["severity"] = SEVERITY_WORDS.get(sev, sev)
    numbers = [int(n) for n in re.findall(r"\d+", str(out.get("line", "")))]
    if numbers:
        out["line"] = numbers[0]
        end = [int(n) for n in re.findall(r"\d+", str(out.get("end_line", "")))]
        out["end_line"] = end[-1] if end else numbers[-1]
    return out


def _usable(model: type[BaseModel], rows: object) -> object:
    """The rows of a list that fit, each repaired first; a row that does not is dropped, not the whole answer."""
    if not isinstance(rows, list):
        return [] if rows is None else rows
    out = []
    for row in rows:
        try:
            out.append(row if isinstance(row, BaseModel) else model.model_validate(row))
        except ValidationError:
            continue
    if rows and not out:
        raise ValueError("no row of the list fits the schema")
    return out


class RawFinding(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def _repair(cls, row: object) -> object:
        return _tidy(row)

    quote: str = Field(default="", description="The exact code of the problem line, copied from the listing WITHOUT the line number")
    line: int = Field(description="First line of the problem, from the numbered listing")
    end_line: int = Field(description="Last line of the problem (same as line for one line)")
    severity: Severity
    title: str = Field(description="At most 8 words")
    message: str = Field(description="1-2 sentences: what is wrong and the impact")
    fix: str = Field(default="", description="Replacement code for lines line..end_line with exact indentation, or empty")


class FunctionCheck(BaseModel):
    """One row of the checklist a specialist fills in BEFORE its findings (see SpecialistResult)."""
    function: str = Field(description="Function or method name")
    promise: str = Field(description="What its name, docstring or comments promise, in a few words")
    verdict: Literal["ok", "problem"] = Field(description="problem when the code does not keep the promise or "
                                                          "breaks on a realistic input in your area")
    why: str = Field(default="", description="For a problem: the exact input or line that breaks it")

    @field_validator("verdict", mode="before")
    @classmethod
    def _word(cls, v: object) -> object:
        return "ok" if str(v).strip().lower() in ("ok", "okay", "fine", "no problem", "safe") else "problem" if isinstance(v, str) else v


def _require_checklist(schema: dict) -> None:
    # Ollama writes the JSON in schema order, so the checklist comes first and acts as the model's reasoning space.
    # With findings alone, small models answered {"findings": []} within a second (laptop runs, qwen2.5-coder:3b).
    schema["required"] = ["checks", "findings"]
    schema["properties"]["checks"]["minItems"] = 1


class SpecialistResult(BaseModel):
    model_config = {"json_schema_extra": _require_checklist}
    checks: list[FunctionCheck] = Field(default_factory=list,
                                        description="One row per function in your area, in file order, BEFORE findings")
    findings: list[RawFinding] = Field(default_factory=list)

    @field_validator("findings", mode="before")
    @classmethod
    def _findings(cls, rows: object) -> object:
        return _usable(RawFinding, rows)

    @field_validator("checks", mode="before")
    @classmethod
    def _checks(cls, rows: object) -> object:
        try:
            return _usable(FunctionCheck, rows)
        except ValueError:
            return []                                  # the check list is only scratch paper


class TestSuite(BaseModel):
    __test__ = False  # not a pytest test class
    tests: str = Field(description="Python source code with test_ functions")


class CriticFinding(RawFinding):
    id: str = Field(default="", description="The id of the raw finding, for example F1")
    agent: str = Field(description="Bug hunter, Security, Performance or Test runner")
    evidence: str = Field(default="", description="Concrete proof: code fragment, failing test, data flow")


class RemovedFinding(BaseModel):
    id: str = Field(default="", description="The id of the raw finding, for example F3")
    agent: str = ""
    title: str
    reason: str
    proof: str = Field(default="", description="The exact line of code that shows the finding is wrong, copied from the listing")


class CriticResult(BaseModel):
    risk: Severity
    summary: str = Field(description="2-3 sentences for the PR author")
    kept: list[CriticFinding] = Field(default_factory=list)
    removed: list[RemovedFinding] = Field(default_factory=list)


# ---------- what the system produces ----------

class Finding(BaseModel):
    agent: str
    line: int
    end_line: int
    severity: Severity
    title: str
    message: str
    evidence: str = ""
    fix: str = ""                                        # a replacement that passed the checks of the fix step (once it has run)
    idea: str = ""                                       # a suggestion nobody checked, or that is only one of several options
    patch: str = ""                                      # the verified fix as a diff of the whole file (it may add an import)
    fix_note: str = ""                                   # what proved the fix, or why there is none
    id: str = ""
    category: str = "other"
    confidence: Confidence = "medium"
    status: Status = "unverified"
    rule_id: str = ""
    cwe: str = ""
    owasp: str = ""
    controls: list[str] = Field(default_factory=list)    # controls of SOC 2, PCI DSS, HIPAA and GDPR it touches (core/compliance.py, --security)
    quote: str = ""
    # only in reviews of a change (core/pr_reviewer.py)
    diff: str = ""                                       # the change around the finding: lines with "-", "+" or " " in front
    related: list[str] = Field(default_factory=list)     # other places of the same problem, "path:line"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def description(self) -> str:
        """The same text as `message`, under the name many API clients look for."""
        return self.message


class TestResult(BaseModel):
    __test__ = False
    name: str
    ok: bool
    error: str = ""
    # passed | source_bug | invalid_test | ambiguous_spec | environment | dependency | timeout | flaky | skipped | inconclusive
    # suspected_bug = only a model says the code is wrong (never used as proof)
    outcome: str = ""
    reason: str = ""
    # structured facts about the test (core/testvalidity.py)
    target: str = ""        # functions of the reviewed file it calls
    expects: str = ""       # value | exception | mixed
    basis: str = ""         # documented | undocumented | not decided | rejected before running


class FixSuggestion(BaseModel):
    """What the fix agent returns for one finding."""
    replacement: str = Field(description="Replacement code for lines line..end_line, with exact indentation")
    explanation: str = Field(description="1-3 sentences: what changed and why it fixes the problem")
    regression_risk: Literal["low", "medium", "high"] = Field(default="medium",
                                                             description="Chance the change breaks other behaviour")


class FixCheck(BaseModel):
    """Evidence from one regression-validation attempt (patched copy, tests and static analysis before/after)."""
    iteration: int
    source: str = ""                      # "rule" (standard repair written by code) | "reviewer" | "fix agent"
    patch_applies: bool = True
    syntax_ok: bool = True
    tests_before: dict[str, int] = Field(default_factory=dict)   # passed / failed counts on the original code
    tests_after: dict[str, int] = Field(default_factory=dict)
    fixed_tests: list[str] = Field(default_factory=list)         # failed before, pass after
    broken_tests: list[str] = Field(default_factory=list)        # passed before, fail after
    target_resolved: bool | None = None   # static rule behind the finding no longer fires (None: not a tool finding)
    proof: str = ""                       # what a check of the patched file established when no rule and no test covers it
    new_findings: list[str] = Field(default_factory=list)        # static findings present only after the patch
    rejected: list[str] = Field(default_factory=list)            # patch-rejection rules it broke (core/patchrules.py)
    errors: list[str] = Field(default_factory=list)
    verdict: str = ""                     # verified | failed | unverified


class FixEdit(BaseModel):
    """Lines line..end_line become `replacement`; end_line = line - 1 inserts in front of `line`."""
    line: int
    end_line: int
    replacement: str


class Fix(BaseModel):
    id: str
    finding_id: str
    finding_title: str
    line: int
    end_line: int
    original: str
    replacement: str
    diff: str
    explanation: str = ""
    regression_risk: Literal["low", "medium", "high"] = "medium"
    # verified: a failing test now passes (or the tool rule no longer fires) and nothing new appeared
    # failed: every attempt broke a test, introduced a finding or did not compile
    # unverified: the patch looks fine but nothing could prove it (no test and no tool rule)
    # abstained: no patch was written on purpose (undocumented behaviour, unsafe context); `reason` says why
    status: Literal["verified", "failed", "unverified", "abstained"] = "unverified"
    reason: str = ""                                             # why abstained / unresolved
    analysis: str = ""                                           # root cause, expected and existing behaviour, impact
    edits: list[FixEdit] = Field(default_factory=list)           # every changed place (a repair may also need an import)
    requires_env: list[str] = Field(default_factory=list)        # environment variables the patched file needs
    verified_by: str = ""
    iterations: int = 0
    checks: list[FixCheck] = Field(default_factory=list)
    model: str = ""
    # human decision; approving never writes to any repository, it only records the decision
    approval: Literal["pending", "approved", "rejected"] = "pending"


class ContextChunk(BaseModel):
    path: str
    start: int
    end: int
    name: str
    text: str
    score: float = 0.0
    reason: str = ""          # why it was retrieved: called by / calls / similar code


class Review(BaseModel):
    filename: str
    language: str
    risk: Severity
    summary: str
    findings: list[Finding] = Field(default_factory=list)
    removed: list[RemovedFinding] = Field(default_factory=list)
    # what the AI agents reported before critic and verifier; for the benchmark, never stored or sent
    ai_findings: list[Finding] = Field(default_factory=list, exclude=True)
    raw_count: int = 0
    tests: list[TestResult] = Field(default_factory=list)
    test_source: str = ""
    sandbox_mode: str = "off"
    sandbox_log: str = ""
    sandbox_stats: dict = Field(default_factory=dict)
    fixes: list[Fix] = Field(default_factory=list)
    tool_status: dict[str, str] = Field(default_factory=dict)
    mode: str = "standard"
    cached: bool = False
    routing: dict[str, str] = Field(default_factory=dict)
    resources: dict = Field(default_factory=dict)
    model_switches: int = 0
    agents_run: list[str] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)
    static_tools: list[str] = Field(default_factory=list)
    profile: dict[str, dict] = Field(default_factory=dict)
    # where the time went (Phase 5): cold start or warm, model load, generating, waiting for a turn, tools, sandbox
    phases: dict = Field(default_factory=dict)
    context: list[ContextChunk] = Field(default_factory=list)
    repo: dict = Field(default_factory=dict)   # repository index stats: files, symbols, edges, parsed/cached, denied
    timings: dict[str, float] = Field(default_factory=dict)
    models: dict[str, str] = Field(default_factory=dict)
    # per agent role: model, calls, prompt/output tokens, model seconds, fallbacks (empty for stub clients)
    usage: dict[str, dict] = Field(default_factory=dict)
    tokens: int = 0
    cost_usd: float | None = 0.0   # estimate from list prices; 0 for local models, None when a hosted model's price is unknown
    queue_seconds: float = 0.0   # time the job waited in the review queue before it started
    errors: list[str] = Field(default_factory=list)
    seconds: float = 0.0
