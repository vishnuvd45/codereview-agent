"""Data shapes shared by every agent.

Each agent must answer with JSON that matches one of these schemas.
Ollama enforces the schema while generating; Pydantic validates it afterwards.
"""
from typing import Literal

from pydantic import BaseModel, Field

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


class RawFinding(BaseModel):
    quote: str = Field(default="", description="The exact code of the problem line, copied from the listing WITHOUT the line number")
    line: int = Field(description="First line of the problem, from the numbered listing")
    end_line: int = Field(description="Last line of the problem (same as line for one line)")
    severity: Severity
    title: str = Field(description="At most 8 words")
    message: str = Field(description="1-2 sentences: what is wrong and the impact")
    fix: str = Field(default="", description="Replacement code for lines line..end_line with exact indentation, or empty")


class SpecialistResult(BaseModel):
    findings: list[RawFinding] = Field(default_factory=list)


class TestSuite(BaseModel):
    __test__ = False  # not a pytest test class
    tests: str = Field(description="Python source code with test_ functions")


class CriticFinding(RawFinding):
    agent: str = Field(description="Bug hunter, Security, Performance or Test runner")
    evidence: str = Field(default="", description="Concrete proof: code fragment, failing test, data flow")


class RemovedFinding(BaseModel):
    agent: str = ""
    title: str
    reason: str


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
    fix: str = ""
    id: str = ""
    category: str = "other"
    confidence: Confidence = "medium"
    status: Status = "unverified"
    rule_id: str = ""
    cwe: str = ""
    owasp: str = ""
    quote: str = ""


class TestResult(BaseModel):
    __test__ = False
    name: str
    ok: bool
    error: str = ""
    # passed | source_bug | invalid_test | environment | dependency | timeout | skipped | inconclusive
    outcome: str = ""
    reason: str = ""


class ContextChunk(BaseModel):
    path: str
    start: int
    end: int
    name: str
    text: str
    score: float = 0.0


class Review(BaseModel):
    filename: str
    language: str
    risk: Severity
    summary: str
    findings: list[Finding] = Field(default_factory=list)
    removed: list[RemovedFinding] = Field(default_factory=list)
    raw_count: int = 0
    tests: list[TestResult] = Field(default_factory=list)
    test_source: str = ""
    sandbox_mode: str = "off"
    sandbox_log: str = ""
    mode: str = "standard"
    cached: bool = False
    routing: dict[str, str] = Field(default_factory=dict)
    resources: dict = Field(default_factory=dict)
    model_switches: int = 0
    agents_run: list[str] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)
    static_tools: list[str] = Field(default_factory=list)
    profile: dict[str, dict] = Field(default_factory=dict)
    context: list[ContextChunk] = Field(default_factory=list)
    timings: dict[str, float] = Field(default_factory=dict)
    models: dict[str, str] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)
    seconds: float = 0.0
