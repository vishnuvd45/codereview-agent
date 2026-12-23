"""Files longer than one prompt: every line must reach the model (core/windows.py), and nothing may be cut without a word."""
import json
import random
import re
from pathlib import Path

import httpx
import pytest

from app.config import get_settings
from core import llm, prompts, verify, windows
from core.code_utils import numbered
from core.diff_parser import ChangeContext, parse_diff
from core.graph import Options, max_comments, run_review, run_single_agent
from core.llm import Usage
from core.models import CriticFinding, CriticResult, Plan, RawFinding, SpecialistResult, TestSuite
from core.pr_reviewer import context_for
from core.providers import base, ollama_provider

ROOT = Path(__file__).resolve().parent.parent
ROW = re.compile(r"(?m)^ *(\d+)\| (.*)$")
NO_TESTS = {"use_tests": False, "use_fixes": False, "use_static": False}      # only the model can find the planted bugs


@pytest.fixture
def ctx(monkeypatch):
    def use(size: int, part_lines: int = 400) -> None:
        monkeypatch.setenv("LLM_NUM_CTX", str(size))
        monkeypatch.setenv("REVIEW_PART_LINES", str(part_lines))
        get_settings.cache_clear()
    yield use
    monkeypatch.undo()
    get_settings.cache_clear()


def own_lines(prompt: str) -> set[int]:
    """The lines a prompt asks the model to review."""
    m = re.search(r"review lines (\d+)-(\d+), which are shown in full", prompt)
    lo, hi = (int(m.group(1)), int(m.group(2))) if m else (1, 10**9)
    return {int(n) for n, _ in ROW.findall(prompt) if lo <= int(n) <= hi}


class Reader:
    """A model that finds the bug `label = 'BUG_n'` only when that line is in its part of the prompt."""
    model, capacity = "reader", 6000

    def __init__(self, role, seen, refuse=lambda prompt: None):
        self.role, self.seen, self.refuse, self.usage = role, seen, refuse, Usage()

    def prompt_capacity(self):
        return self.capacity

    def generate(self, prompt, schema):
        self.seen.append((self.role, schema.__name__, prompt))
        if (e := self.refuse(prompt)):
            raise e
        if schema is Plan:
            return Plan(purpose="p")
        if schema is CriticResult:
            raw = re.findall(r"'line': (\d+), 'end_line': \d+, 'severity': 'high', 'title': '(Wrong total BUG_\d+)'", prompt)
            shown = {n: t.strip() for n, t in ROW.findall(prompt)}
            return CriticResult(risk="medium", summary="all judged", kept=[     # it can only confirm what it sees
                CriticFinding(agent="Bug hunter", quote=shown[n], line=int(n), end_line=int(n), severity="high", title=t, message="the total is wrong")
                for n, t in raw if t[-7:] in shown.get(n, "")])
        mine = own_lines(prompt)
        found = [(int(n), t) for n, t in ROW.findall(prompt) if "BUG_" in t and int(n) in mine]
        return SpecialistResult(findings=[RawFinding(quote=t.strip(), line=n, end_line=n, severity="high", title=f"Wrong total {t.strip()[-8:-1]}",
                                                     message="the total is wrong") for n, t in found[:5]])


def long_file(functions: int, bugs: list[int]) -> str:
    out = ["import json", "import math", "", "RATE = 3", ""]
    for i in range(functions):
        out += ["", f"def step_{i}(rows, limit):", f'    """Add up the rows of step {i}."""', "    total = 0", "    for row in rows:",
                f"        total += row['value_{i}'] * RATE", f"    label = 'BUG_{i:03d}'" if i in bugs else f"    label = 'step {i}'",
                "    return total", ""]
    return "\n".join(out) + "\n"


def review(code, mode="standard", refuse=lambda prompt: None, filename="steps.py", **kw):
    seen: list = []
    logs: list = []
    r = run_review(filename, code, client=lambda role: Reader(role, seen, refuse), options=Options(mode=mode, **NO_TESTS), emit=logs.append, **kw)
    return r, seen, [e.get("msg", "") for e in logs]


# ---------------- splitting ----------------

def sources():
    for p in sorted((ROOT / "evals" / "dataset").glob("rl_*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        yield d["id"], d["code"]
    for name in ("core/repairs.py", "web/app.js", "web/styles.css", "README.md", "docker-compose.yml"):
        yield name, (ROOT / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("room", [500, 900, 2500, 6000])
def test_the_parts_show_every_line_in_full_and_fit(room):
    for name, code in sources():
        lines = code.rstrip("\n").split("\n")
        shown: set[int] = set()
        for p in windows.split(code, room):
            assert windows.tokens(p.listing) <= room, (name, str(p))
            for n, t in ROW.findall(p.listing):
                if p.holds(int(n)):                  # a very long line is shown in pieces when the room is small
                    assert t == lines[int(n) - 1] or len(lines[int(n) - 1]) > 200 and t in lines[int(n) - 1], (name, n)
                    shown.add(int(n))
        assert shown == set(range(1, len(lines) + 1)), name


def test_random_text_loses_nothing():
    rnd = random.Random(7)
    for _ in range(150):
        lines = [" " * rnd.choice([0, 0, 4, 8]) + "".join(rnd.choice("ab1(){}=é漢 \t") for _ in range(rnd.choice([0, 1, 20, 90]))) for _ in range(rnd.randint(1, 300))]
        code = "\n".join([*lines, "end"]) + "\n"
        room = rnd.choice([500, 700, 1500])
        got: dict[int, str] = {}
        for p in windows.split(code, room, max_lines=rnd.choice([50, 400])):
            assert windows.tokens(p.listing) <= room
            got |= {int(n): t for n, t in ROW.findall(p.listing) if p.holds(int(n))}
        assert all(got.get(n, "") == t or not t.strip() for n, t in enumerate(code.rstrip("\n").split("\n"), 1))


def test_a_line_longer_than_a_prompt_is_shown_in_pieces():
    long = "x = [" + ", ".join(str(i) for i in range(4000)) + "]"
    code = f"a = 1\n{long}\nb = 2\n"
    parts = windows.split(code, 1500)
    pieces = [t for p in parts for n, t in ROW.findall(p.listing) if n == "2" and p.holds(2)]
    at = 0
    for t in dict.fromkeys(pieces):
        k = long.find(t, max(0, at - 200))
        assert 0 <= k <= at, "a gap between two pieces"
        at = k + len(t)
    assert at == len(long) and all(windows.tokens(p.listing) <= 1500 for p in parts)


def test_parts_start_at_functions_and_an_overlong_function_overlaps():
    code = long_file(60, [])
    lines = code.split("\n")
    parts = windows.split(code, 1500)
    assert len(parts) > 2 and all(lines[p.start - 1].startswith("def ") for p in parts[1:])
    body = "def f(x):\n" + "".join(f"    x = step(x, {i})\n" for i in range(400)) + "    return x\n"
    parts = windows.split(body, 1500)
    assert all(b.start <= a.end - 5 for a, b in zip(parts, parts[1:]))
    assert all("   1| def f(x):" in p.listing for p in parts), "each part shows the function it is in"


def test_a_file_that_fits_is_sent_exactly_as_before():
    code = "def f(x):\n    return x / 0\n"
    p = windows.split(code, 5000)
    assert len(p) == 1 and p[0].whole and p[0].listing == numbered(code)
    a = prompts.specialist_prompt("bug", "a.py", "python", code, None, None)
    assert a == prompts.specialist_prompt("bug", "a.py", "python", code, None, None, part=p[0]) and "reviewed in" not in a


def test_the_estimate_is_not_below_real_tokenizers():
    """Counts of cl100k (one token per digit, as Qwen counts) and Llama 3, measured once with gpt-tokenizer and llama3-tokenizer-js."""
    for text, real in json.loads((ROOT / "tests" / "token_counts.json").read_text(encoding="utf-8")):
        assert 0.98 * real - 5 <= windows.tokens(text) <= 2.1 * real + 10, text[:60]


# ---------------- the whole pipeline ----------------

@pytest.mark.parametrize("mode", ["fast", "standard", "deep"])
def test_bugs_anywhere_in_a_long_file_are_found(mode):
    bugs = [0, 1, 59, 60, 61, 119, 120, 178, 179]
    code = long_file(180, bugs)                        # 1,625 lines
    r, seen, logs = review(code, mode)
    assert {f"BUG_{b:03d}" for b in bugs} <= {f.title[-7:] for f in r.findings}, "a bug was hidden"
    want = {n for n, line in enumerate(code.split("\n"), 1) if "BUG_" in line}
    assert want <= {f.line for f in r.findings}
    searched = [(role, own_lines(p)) for role, s, p in seen if s == "SpecialistResult"]
    for role in {role for role, _ in searched}:
        assert set().union(*(x for who, x in searched if who == role)) >= set(range(1, code.rstrip().count("\n") + 2)), role
    assert all(windows.tokens(p) <= Reader.capacity for _, _, p in seen), "a prompt is longer than the model can read"
    assert not r.errors and any("parts (1-" in m for m in logs)


def test_more_than_20_findings_of_a_long_file_are_kept():
    bugs = list(range(0, 180, 8))                      # an agent reports at most 5 per request, so not more than that per part
    r, _, _ = review(long_file(180, bugs))
    assert len({f.line for f in r.findings if "Wrong total" in f.title}) == len(bugs) == 23
    assert max_comments("x\n" * 400) == 20 and max_comments("x\n" * 401) == 40


@pytest.mark.parametrize("size", [4096, 8192, 32768])
@pytest.mark.parametrize("mode", ["fast", "standard", "deep"])
def test_every_labelled_line_of_the_realistic_files_reaches_a_specialist(mode, size, ctx):
    ctx(size)

    class Quiet(Reader):
        prompt_capacity = None

        def generate(self, prompt, schema):
            self.seen.append((self.role, schema.__name__, prompt))
            return schema() if schema is SpecialistResult else Plan(purpose="p")
    for path in sorted((ROOT / "evals" / "dataset").glob("rl_*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        seen: list = []
        run_review(case["filename"], case["code"], client=lambda role: Quiet(role, seen), options=Options(mode=mode, **NO_TESTS))
        shown: dict[str, set[int]] = {}
        for role, s, p in seen:
            if s == "SpecialistResult":
                assert windows.tokens(p) <= size - 1600, (case["id"], role)
                shown.setdefault(role, set()).update(own_lines(p))
        for role, lines in shown.items():
            assert lines >= set(range(1, case["code"].rstrip("\n").count("\n") + 2)), (case["id"], role)


def test_the_baseline_reads_long_files_in_parts_too():
    seen: list = []
    r = run_single_agent("steps.py", long_file(180, [3, 90, 179]), client=lambda role: Reader(role, seen))
    assert len(seen) > 1 and {f.title[-7:] for f in r.findings} == {"BUG_003", "BUG_090", "BUG_179"}


# ---------------- when something does not fit after all ----------------

def test_a_refused_part_is_asked_again_in_halves():
    def refuse(prompt):
        return base.TooLongError("does not fit") if "You are the Bug hunter" in prompt and len(own_lines(prompt)) > 200 else None
    r, _, logs = review(long_file(180, [5, 100, 170]), refuse=refuse)
    assert {f.title[-7:] for f in r.findings if "BUG_" in f.title} == {"BUG_005", "BUG_100", "BUG_170"} and not r.errors
    assert any("two halves" in m for m in logs)


def test_a_part_that_fails_is_reported_and_the_others_count():
    code = long_file(180, [5, 170])
    r, _, _ = review(code, refuse=lambda p: llm.LLMError("server gone") if "Bug hunter" in p and 6 in own_lines(p) and "Raw findings" not in p else None)
    assert any("BUG_170" in f.title for f in r.findings)
    e = next(e for e in r.errors if e.startswith("bug: lines 1-"))
    assert "were not reviewed by this agent: server gone" in e


def test_findings_the_critic_did_not_get_to_are_kept():
    bugs = list(range(0, 180, 6))
    r, seen, _ = review(long_file(180, bugs), refuse=lambda p: llm.LLMError("no answer") if "You are the critic" in p and "BUG_000" in p else None)
    groups = [p for _, s, p in seen if s == "CriticResult"]
    assert len(groups) > 1 and all(windows.tokens(p) <= Reader.capacity for p in groups)
    assert any("BUG_000" in f.title for f in r.findings) and any("were not judged" in e for e in r.errors)


def test_agents_that_know_their_lines_get_them_with_as_much_code_as_fits():
    code = long_file(180, [])
    lines = code.split("\n")
    want = windows.function_lines(code, {"step_90"})
    text = windows.around(code, want, 1500)
    assert lines[want[0] - 1].startswith("def step_90(") and lines[want[-1] - 1] in ("", "    return total")
    assert {n: lines[n - 1] for n in want}.items() <= {int(n): t for n, t in ROW.findall(text)}.items()
    assert 1000 < windows.tokens(text) <= 1500 and "omitted ..." in text
    assert windows.around(code, want, 10**6) == numbered(code)
    go = "package a\n\nfunc (s *Server) Get(id int) int {\n\tif id > 0 {\n\t\treturn 1\n\t}\n\treturn 0\n}\n\nfunc Other() {}\n"
    assert windows.function_lines(go, {"Get"}) == [3, 4, 5, 6, 7, 8, 9] and windows.defined_names(go) >= {"Get", "Other"}


def test_test_writer_prompts_of_a_long_file_fit_and_show_the_tested_functions():
    seen: list = []

    class Writer(Reader):
        def generate(self, prompt, schema):
            if schema is TestSuite:
                self.seen.append((self.role, schema.__name__, prompt))
                return TestSuite(tests="def test_a():\n    assert step_0([{'value_0': 2}], 1) == 6\n")
            return super().generate(prompt, schema)
    r = run_review("steps.py", long_file(180, []), client=lambda role: Writer(role, seen), options=Options(use_fixes=False, use_static=False))
    asked = [p for _, s, p in seen if s == "TestSuite"]
    assert asked and all(windows.tokens(p) <= Reader.capacity for p in asked)
    assert "def step_0(rows, limit):" in asked[0] and "test only functions whose whole body you can see" in asked[0]
    assert any(t.ok for t in r.tests)


# ---------------- diffs ----------------

def _diff(before: str, after: str) -> str:
    import difflib
    return "diff --git a/steps.py b/steps.py\n" + "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True), "a/steps.py", "b/steps.py"))


def test_a_long_diff_reaches_the_model_completely():
    after = long_file(180, [2, 95, 178])
    before = re.sub(r"(?m)^    total = 0$", "    check(rows, limit)\n    total = 0", long_file(180, []))
    change = parse_diff(_diff(before, after))[0]
    context = context_for(change, after, "", False)
    assert not context.complete and len(context.removed) == 183
    r, seen, _ = review(after, change=context)
    mine = [p for role, s, p in seen if s == "SpecialistResult" and role == "bug"]
    assert sum(p.count("     -     check(rows, limit)") for p in mine) >= 180, "a removed check is missing from the prompts"
    assert {f.title[-7:] for f in r.findings if "BUG_" in f.title} == {"BUG_002", "BUG_095", "BUG_178"}
    assert all(windows.tokens(p) <= Reader.capacity for _, _, p in seen)


def test_a_small_change_in_a_long_file_costs_only_the_parts_it_touches():
    before, after = long_file(180, []), long_file(180, [100])
    context = context_for(parse_diff(_diff(before, after))[0], after, "", False)
    r, seen, _ = review(after, change=context)
    mine = [p for role, s, p in seen if s == "SpecialistResult" and role == "bug"]
    assert len(mine) == 1 and "the change added or rewrote: " in mine[0] and any("BUG_100" in f.title for f in r.findings)


def test_a_new_long_file_is_not_written_twice():
    after = long_file(180, [100])
    change = parse_diff("diff --git a/steps.py b/steps.py\nnew file mode 100644\n--- /dev/null\n+++ b/steps.py\n"
                        f"@@ -0,0 +1,{after.count(chr(10))} @@\n" + "".join("+" + x + "\n" for x in after.splitlines()))[0]
    r, seen, _ = review(after, change=context_for(change, after, "", False))
    assert any("BUG_100" in f.title for f in r.findings) and not any(" + def step_" in p for _, _, p in seen)


def test_a_huge_deletion_says_how_much_is_not_shown():
    change = ChangeContext("... (rest of the change left out: size limit)", lines=frozenset({3}), removed=tuple((3, f"old_line_{i} = {i}") for i in range(3000)), complete=False)
    client = Reader("bug", [])
    code = long_file(3, [])
    part, = windows.in_parts(code, client, lambda p: prompts.specialist_prompt("bug", "a.py", "python", code, None, None, change, part=p), change)
    text = prompts.specialist_prompt("bug", "a.py", "python", code, None, None, change, part=part)
    assert "old_line_0 = 0" in text and re.search(r"\d{4} more removed lines here", text) and windows.tokens(text) <= client.capacity


# ---------------- providers ----------------

class Resp:
    def __init__(self, status, body):
        self.status_code, self.body, self.text, self.headers = status, body, json.dumps(body), {}

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("bad", request=httpx.Request("POST", "http://x"), response=httpx.Response(self.status_code))


def test_ollama_is_told_to_refuse_instead_of_cutting(monkeypatch):
    sent = []

    def post(url, json=None, **kw):
        sent.append(json)
        return Resp(400, {"error": "the prompt is longer than the context length currently available to the model; shorten the prompt"})
    monkeypatch.setattr(ollama_provider.httpx, "post", post)
    with pytest.raises(base.TooLongError, match="does not fit"):
        llm.OllamaClient(model="m", unload_on_switch=False).generate("x", SpecialistResult)
    assert len(sent) == 1 and sent[0]["truncate"] is False and sent[0]["shift"] is False


def test_a_longer_answer_never_pushes_the_prompt_out(monkeypatch):
    sent = []

    def post(url, json=None, **kw):
        sent.append(json["options"])
        return Resp(200, {"message": {"content": "{"}, "done_reason": "length", "prompt_eval_count": 6200})
    monkeypatch.setattr(ollama_provider.httpx, "post", post)
    with pytest.raises(base.TooLongError, match="no room"):
        llm.OllamaClient(model="m", max_output=1600, unload_on_switch=False).generate("x = 1\n" * 2000, SpecialistResult)
    assert len(sent) == 1 and sent[0]["num_ctx"] == 8192


def test_the_context_window_is_large_enough_for_code_full_of_digits():
    text = numbered("\n".join(",".join(str(random.Random(i).randint(0, 99999)) for _ in range(20)) for i in range(60)))
    c = llm.OllamaClient(model="m", num_ctx=32768)
    digits = sum(ch.isdigit() for ch in text)             # Qwen: one token each; the old estimate was a third of the characters
    assert len(text) // 3 < digits <= c._ctx_for(text) - c.max_output


def test_half_an_answer_of_a_hosted_model_is_not_an_empty_review(monkeypatch):
    """Anthropic's cut-off tool call fits the schema without its findings: the review would have said "no findings"."""
    monkeypatch.setattr(llm, "_sleep", lambda s: None)
    body = {"content": [{"type": "tool_use", "input": {"checks": []}}], "stop_reason": "max_tokens", "usage": {"input_tokens": 5, "output_tokens": 5}}
    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: Resp(200, body))
    with pytest.raises(base.TooLongError):
        llm.AnthropicClient(model="claude-x", api_key="k").generate("p", SpecialistResult)
    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: Resp(400, {"error": {"message": "prompt is too long: 210000 tokens > 200000 maximum"}}))
    with pytest.raises(base.TooLongError):
        llm.AnthropicClient(model="claude-x", api_key="k").generate("p", SpecialistResult)


def test_the_capacity_counts_every_model_that_may_answer(monkeypatch, ctx):
    ctx(8192)
    monkeypatch.setenv("LLM_NUM_CTX_LARGE", "4096")
    get_settings.cache_clear()
    small = llm.OllamaClient(model="small", num_ctx=8192)
    large = llm.OllamaClient(model="large", num_ctx=4096)
    c = llm.RoutedClient("bug", ["large", "small"], lambda m: {"large": large, "small": small}[m])
    assert c.prompt_capacity() == 4096 - llm.MAX_OUTPUT["bug"] - windows.MARGIN


def test_the_verifier_still_checks_the_whole_file():
    code = long_file(180, [170])
    line = next(n for n, x in enumerate(code.split("\n"), 1) if "BUG_170" in x)
    r, _, _ = review(code)
    f = next(f for f in r.findings if "BUG_170" in f.title)
    assert f.line == line and not f.quote.startswith("__MISSING__") and verify.verify([f.model_copy()], code)[0]
