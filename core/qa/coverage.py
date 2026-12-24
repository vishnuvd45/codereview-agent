"""Which lines the tests of a project reach: read from a report, or measured in the sandbox, before and after new tests were written.

Reports: coverage.py (JSON or XML), Istanbul (coverage-final.json or lcov.info), Go cover profiles, JaCoCo and other Cobertura-like XML.
Measured: Python with coverage.py when the image has it, else with a small tracer of our own (lines only); Go with its own tool; JavaScript with
jest, vitest or Node's test runner."""
from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from core.change_source import safe_read
from core.indexer import CodeIndex, is_test
from core.qa.generator import MAX_FILES, MAX_FUNCTIONS, Want
from core.suite import Plan, Suite, SuiteResult

REPORTS = ("coverage.json", "coverage/coverage-final.json", "coverage/lcov.info", "lcov.info", "coverage.xml", "cover.out", "coverage.out", "target/site/jacoco/jacoco.xml")


@dataclass
class FileCoverage:
    hit: set[int] = field(default_factory=set)
    missed: set[int] = field(default_factory=set)
    branches: set[int] = field(default_factory=set)    # lines with a condition that only ever went one way

    @property
    def percent(self) -> float:
        total = len(self.hit) + len(self.missed)
        return round(100 * len(self.hit) / total, 1) if total else 100.0


Coverage = dict[str, FileCoverage]


def total(c: Coverage) -> float:
    hit, missed = sum(len(f.hit) for f in c.values()), sum(len(f.missed) for f in c.values())
    return round(100 * hit / (hit + missed), 1) if hit + missed else 0.0


# ---------------- reading reports ----------------

def _known(path: str, files: Sequence[str]) -> str:
    """The file of the project a report means. Reports carry absolute paths, module paths or paths below a source folder."""
    path = path.replace("\\", "/")
    if path in files:
        return path
    fits = [f for f in files if path.endswith("/" + f)] or [f for f in files if f.endswith("/" + path)]
    return max(fits, key=len) if len(fits) == 1 or (fits and path.endswith("/" + max(fits, key=len))) else ""


def _coverage_py(data: dict) -> Coverage:
    out = {}
    for path, f in data["files"].items():
        partial = {abs(a) for a, b in f.get("missing_branches", []) if a in f["executed_lines"]}
        out[path] = FileCoverage(set(f["executed_lines"]), set(f["missing_lines"]), partial)
    return out


def _istanbul(data: dict) -> Coverage:
    out = {}
    for path, f in data.items():
        c = FileCoverage()
        for key, where in f["statementMap"].items():
            (c.hit if f["s"].get(key) else c.missed).add(where["start"]["line"])
        c.missed -= c.hit
        for key, where in f.get("branchMap", {}).items():
            counts = f["b"].get(key, [])
            if any(counts) and not all(counts):
                c.branches.add((where.get("loc") or where["locations"][0])["start"]["line"])
        out[path] = c
    return out


def _lcov(text: str) -> Coverage:
    out: Coverage = {}
    c = FileCoverage()
    for line in text.splitlines():
        kind, _, rest = line.partition(":")
        if kind == "SF":
            c = out.setdefault(rest.strip(), FileCoverage())
        elif kind == "DA":
            n, count = rest.split(",")[:2]
            (c.hit if int(count) else c.missed).add(int(n))
        elif kind == "BRDA":
            n, _b, _i, taken = rest.split(",")[:4]
            if taken in ("0", "-") and int(n) in c.hit:
                c.branches.add(int(n))
    return out


def _go(text: str) -> Coverage:
    out: Coverage = {}
    for m in re.finditer(r"^(\S+?):(\d+)\.\d+,(\d+)\.\d+ \d+ (\d+)$", text, re.M):
        c = out.setdefault(m[1], FileCoverage())
        last = int(m[3])
        (c.hit if int(m[4]) else c.missed).update(range(int(m[2]), max(int(m[2]), last) + 1))
    for c in out.values():
        c.missed -= c.hit
    return out


def _xml(text: str) -> Coverage:
    if re.search(r"<!DOCTYPE[^>]*\[|<!ENTITY", text):
        raise ValueError("an XML report with entities is not read")
    import xml.etree.ElementTree as ET
    root = ET.fromstring(re.sub(r"<!DOCTYPE[^>]*>", "", text))       # nosec B314 - no entities, checked above
    out: Coverage = {}
    for package in root.iter("package"):               # JaCoCo
        for source in package.findall("sourcefile"):
            c = out.setdefault(f"{package.get('name')}/{source.get('name')}", FileCoverage())
            for line in source.findall("line"):
                n = int(line.get("nr", "0"))
                (c.hit if int(line.get("ci", "0")) else c.missed).add(n)
                if int(line.get("cb", "0")) and int(line.get("mb", "0")):
                    c.branches.add(n)
    for cls in root.iter("class"):                     # Cobertura, coverage.py
        if not cls.get("filename"):
            continue
        c = out.setdefault(cls.get("filename", ""), FileCoverage())
        for line in cls.iter("line"):
            n = int(line.get("number", "0"))
            (c.hit if int(line.get("hits", "0")) else c.missed).add(n)
            if line.get("branch") == "true" and not (line.get("condition-coverage") or "100%").startswith("100") and int(line.get("hits", "0")):
                c.branches.add(n)
    return out


def parse(text: str, files: Sequence[str]) -> Coverage:
    """A report as {file of the project: lines}. Raises ValueError for a format that is not known."""
    start = text.lstrip()[:200]
    try:
        if start.startswith("{"):
            data = json.loads(text)
            raw = _coverage_py(data) if isinstance(data.get("files"), dict) else _istanbul(data)
        elif start.startswith("mode:"):
            raw = _go(text)
        elif start.startswith("<"):
            raw = _xml(text)
        elif re.search(r"^SF:", text, re.M):
            raw = _lcov(text)
        else:
            raise ValueError("not a coverage report this tool knows")
    except (KeyError, TypeError, AttributeError, IndexError, SyntaxError) as e:
        raise ValueError(f"the coverage report cannot be read ({type(e).__name__})") from e
    return {name: c for path, c in raw.items() if (name := _known(path, files))}


# ---------------- measuring ----------------

# A pytest plugin for images without coverage.py: which lines of the project ran. Lines only, one process.
TRACER = '''"""Written by CodeReview Agent for one run in its sandbox."""
import json, os, sys, threading, types

ROOT = os.getcwd() + os.sep
SKIP = ("site-packages", "dist-packages", ".venv", "venv", "node_modules")
hit = {}


def _mine(name):
    return name.startswith(ROOT) and not any(s in name[len(ROOT):].split(os.sep) for s in SKIP) and not name.endswith("cra_tracer.py")


def _local(frame, event, arg):
    if event == "line":
        hit[frame.f_code.co_filename].add(frame.f_lineno)
    return _local


def _trace(frame, event, arg):
    name = frame.f_code.co_filename
    if name not in hit:
        if not _mine(name):
            return None
        hit[name] = set()
    hit[name].add(frame.f_lineno)
    return _local


def _lines(code):
    out = {n for _, _, n in code.co_lines() if n}
    for c in code.co_consts:
        if isinstance(c, types.CodeType):
            out |= _lines(c) - {c.co_firstlineno}
    return out


def pytest_configure(config):
    sys.settrace(_trace)
    threading.settrace(_trace)


def pytest_unconfigure(config):
    sys.settrace(None)
    files = {}
    for folder, dirs, names in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP and not d.startswith(".")]
        for n in names:
            path = os.path.join(folder, n)
            if n.endswith(".py") and _mine(path):
                try:
                    with open(path, encoding="utf-8") as f:
                        want = _lines(compile(f.read(), path, "exec"))
                except (SyntaxError, ValueError, OSError):
                    continue
                want.discard(0)
                ran = hit.get(path, set()) & want
                files[path[len(ROOT):]] = {"executed_lines": sorted(ran), "missing_lines": sorted(want - ran)}
    with open("cra-coverage.json", "w") as f:
        json.dump({"files": files}, f)
'''


def measure(suite: Suite, plan: Plan, files: Sequence[str]) -> tuple[Coverage | None, SuiteResult, str]:
    """Runs the project's tests and says which lines they reach: (coverage, result of the tests, how it was measured or why not)."""
    command, report, how = plan.command, "", ""
    if "pytest" in command:
        before, _, rest = command.partition("python -m pytest") if "python -m pytest" in command else command.partition("pytest")
        if suite.run("python -m coverage --version").ok:
            report, how = "cra-coverage.json", "coverage.py"
            r = suite.run(f"{before}python -m coverage run --branch --source=. -m pytest{rest}")
            suite.run(f"python -m coverage json -q -i -o {report}")
        else:
            suite.put("cra_tracer.py", TRACER)
            prefix = f"PYTHONPATH={m[1]}:. " if (m := re.match(r"PYTHONPATH=(\S+) $", before)) else "PYTHONPATH=. "
            report, how = "cra-coverage.json", "own tracer (lines only; an image with coverage.py also gives branches)"
            r = suite.run(f"{prefix}python -m pytest{rest} -p cra_tracer")
            suite.put("cra_tracer.py", None)
    elif command.startswith("go test"):
        report, how = "cra-cover.out", "go cover"
        r = suite.run(f"{command} -coverprofile={report}")
    elif re.search(r"\b(npm|npx|node|yarn)\b", command):
        script = _script(suite)
        if "vitest" in script:
            report, how, command = "cra-coverage/coverage-final.json", "vitest", "npx --no-install vitest run --coverage --coverage.reporter=json --coverage.reportsDirectory=cra-coverage"
        elif "jest" in script:
            report, how, command = "cra-coverage/coverage-final.json", "jest", "npx --no-install jest --coverage --coverageReporters=json --coverageDirectory=cra-coverage"
        elif "node" in script and "--test" in script:
            report, how = "cra-lcov.info", "node --test"
            command = re.sub(r"--test\b", "--test --experimental-test-coverage --test-reporter=lcov --test-reporter-destination=cra-lcov.info --test-reporter=spec --test-reporter-destination=stdout", script, count=1)
        else:
            return None, suite.run(), "the coverage of this test command is not known; give a report with --coverage FILE"
        r = suite.run(command)
    else:
        return None, suite.run(), "the coverage of this test command is not known; give a report with --coverage FILE"
    text = suite.read(report)
    suite.put(report, None)
    if not text:
        return None, r, f"{how} wrote no report: {r.summary}"
    try:
        return parse(text, files), r, how
    except ValueError as e:
        return None, r, str(e)


def _script(suite: Suite) -> str:
    try:
        return json.loads(suite.read("package.json") or "{}").get("scripts", {}).get("test", "")
    except (ValueError, AttributeError):
        return ""


def find_report(root: str) -> str:
    """The report a project already has, "" when there is none."""
    return next((r for r in REPORTS if (Path(root) / r).is_file()), "")


# ---------------- what to test ----------------

def _ranges(lines: set[int]) -> str:
    out: list[list[int]] = []
    for n in sorted(lines):
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in out)


def wants(c: Coverage, index: CodeIndex, target: str, root: str) -> tuple[list[Want], list[str]]:
    """The functions with the most lines and conditions that no test reaches."""
    target = "" if target in (".", "") else target.replace("\\", "/").strip("/")
    found, notes = [], []
    for path, f in c.items():
        if is_test(path) or (target and path != target and not path.startswith(target + "/")):
            continue
        open_, blank = f.missed | f.branches, {i for i, x in enumerate((safe_read(root, path) or "").split("\n"), 1) if not x.strip("\t ;)]}")}
        per = []
        for fn in index.in_file(path):
            inside = {n for n in open_ if fn["line"] <= n <= fn["end"]} - blank
            if inside and fn["kind"] != "class":
                per.append((len(inside), fn["name"], inside))
        per.sort(key=lambda x: (-x[0], x[1]))
        if per:
            chosen = per[:MAX_FUNCTIONS]
            lines: set[int] = set().union(*(x[2] for x in chosen))
            half = lines & f.branches - f.missed
            text = _ranges(lines - half) + (f"{'; ' if lines - half else ''}conditions that only went one way so far: {_ranges(half)}" if half else "")
            found.append((sum(x[0] for x in per), Want(path, tuple(x[1] for x in chosen), text)))
    found.sort(key=lambda x: (-x[0], x[1].path))
    if len(found) > MAX_FILES:
        notes.append(f"{MAX_FILES} of {len(found)} files with lines no test reaches; run it again for the others")
    return [w for _, w in found[:MAX_FILES]], notes
