"""How the test frameworks differ: where a test file goes, how one file is run, what its output means."""
from __future__ import annotations

import ast
import json
import re
import shlex
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from core import contracts, testvalidity
from core.code_utils import language_of
from core.indexer import CodeIndex, is_test
from core.suite import Suite


class NoFramework(ValueError):
    """No way to test this file; the message says why."""


@dataclass
class Outcome:
    """What happened to the tests of one file. `problem`: the file did not run at all."""
    passed: list[str]
    failed: dict[str, str]
    problem: str = ""


@dataclass(frozen=True)
class Target:
    """A source file and everything about how it is tested."""
    path: str
    language: str
    framework: str                                     # pytest | jest | vitest | node:test | go test | junit
    test_path: str                                     # a file that does not exist yet
    imports: str                                       # how the tests get at the code, as text for the prompt
    command: str                                       # runs only the new file
    module: str = ""


JAVA_TEST = re.compile(r"^[ \t]*@(?:Test|ParameterizedTest|RepeatedTest)\b(?:\s*\([^)]*\))?(?:\s*@\w+(?:\([^)]*\))?)*\s*(?:public\s+)?void\s+(?P<name>\w+)\s*\([^)]*\)[^{;]*\{", re.M)


def _free(root: Path, wanted: PurePosixPath, stem: str, suffix: str) -> str:
    """The wanted name, or one with a number: a file of the project is never replaced."""
    path, n = wanted, 1
    while (root / path).exists():
        n += 1
        path = wanted.with_name(f"{stem}{n if n > 2 else ''}{suffix}")
    return path.as_posix()


def _python(root: Path, path: str, index: CodeIndex) -> Target:
    p = PurePosixPath(path)
    dotted = ".".join(p.with_suffix("").parts).removesuffix(".__init__")
    # the way other files import it says which folder is on the path
    used = [i["module"] for i in index.imports if i["to"] == path and i["module"] and not i["module"].startswith(".") and (dotted == i["module"] or dotted.endswith("." + i["module"]))]
    if used:
        module = max(sorted(set(used)), key=used.count)
    else:
        module = dotted
        if len(p.parts) > 1 and p.parts[0] in ("src", "lib") and not (root / p.parts[0] / "__init__.py").exists():
            module = dotted.split(".", 1)[1]
    above = p.with_suffix("").parts[:len(dotted.split(".")) - len(module.split("."))]
    folder = root / "tests" if (root / "tests").is_dir() else root / "test" if (root / "test").is_dir() else None
    where = PurePosixPath(folder.name if folder else "tests")
    stem = p.parent.name if p.stem == "__init__" else p.stem
    test_path = _free(root, where / f"test_{stem}.py", f"test_{stem}_more", ".py")
    prefix = f"PYTHONPATH={shlex.quote('/'.join(above))} " if above else ""
    return Target(path, "python", "pytest", test_path, f"from {module} import ...   (the module of the file is `{module}`; patch it under this name)",
                  f"{prefix}python -m pytest -q -rA --tb=short -p no:cacheprovider {shlex.quote(test_path)}", module)


def _package(root: Path) -> dict:
    try:
        data = json.loads((root / "package.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _javascript(root: Path, path: str, language: str, code: str) -> Target:
    pack = _package(root)
    have = {**(pack.get("dependencies") or {}), **(pack.get("devDependencies") or {})}
    p = PurePosixPath(path)
    own = (p.parent / "__tests__") if (root / p.parent / "__tests__").is_dir() else p.parent
    test_path = _free(root, own / f"{p.stem}.test{p.suffix}", f"{p.stem}.more", f".test{p.suffix}")
    relative = ("./" if own == p.parent else "../") + (p.stem if language == "typescript" and ("jest" in have or "vitest" in have) else p.name)
    modules = pack.get("type") == "module" or p.suffix in (".mjs", ".mts", ".ts", ".tsx") or bool(re.search(r"^\s*(?:export|import)\b", code, re.M))
    how = f"import {{ ... }} from '{relative}'" if modules else f"const {{ ... }} = require('{relative}')"
    quoted = shlex.quote(test_path)
    if "vitest" in have:
        return Target(path, language, "vitest", test_path, how + "; import { describe, it, expect, vi } from 'vitest'", f"npx --no-install vitest run --reporter=verbose {quoted}")
    if "jest" in have:
        return Target(path, language, "jest", test_path, how, f"npx --no-install jest --verbose {quoted}")
    if p.suffix in (".tsx", ".jsx"):
        raise NoFramework(f"{path}: needs jest or vitest in package.json")
    extra = "import test from 'node:test'; import assert from 'node:assert/strict'" if modules else "const test = require('node:test'); const assert = require('node:assert/strict')"
    return Target(path, language, "node:test", test_path, f"{how}; {extra}", f"node {'--experimental-strip-types ' if language == 'typescript' else ''}--test --test-reporter=tap {quoted}")


def _go(root: Path, path: str, code: str) -> Target:
    p = PurePosixPath(path)
    package = m.group(1) if (m := re.search(r"^package\s+(\w+)", code, re.M)) else "main"
    return Target(path, "go", "go test", _free(root, p.with_name(f"{p.stem}_test.go"), f"{p.stem}_more", "_test.go"), f"package {package}   (the same package, so no import of the code)",
                  f"go test -v -count=1 ./{shlex.quote(p.parent.as_posix())}")


def _java(root: Path, path: str, code: str) -> Target:
    p = PurePosixPath(path)
    if "src/main/java" not in path:
        raise NoFramework(f"{path}: Java tests need the layout src/main/java")
    module, _, inner = path.partition("src/main/java/")
    package = m.group(1) if (m := re.search(r"^\s*package\s+([\w.]+)\s*;", code, re.M)) else ""
    test_path = _free(root, PurePosixPath(f"{module}src/test/java/{inner}").with_name(f"{p.stem}Test.java"), f"{p.stem}More", "Test.java")
    name = PurePosixPath(test_path).stem
    if (root / module / "pom.xml").exists() or (root / "pom.xml").exists():
        command = f"mvn -q -o test -Dtest={name} -DfailIfNoTests=false -Dsurefire.failIfNoSpecifiedTests=false" + (f" -pl {shlex.quote(module.rstrip('/'))}" if module and (root / "pom.xml").exists() else "")
    elif any((root / n).exists() for n in ("build.gradle", "build.gradle.kts")):
        command = f"{'./gradlew' if (root / 'gradlew').exists() else 'gradle'} test --offline --tests {name}"
    else:
        raise NoFramework(f"{path}: no pom.xml or build.gradle")
    return Target(path, "java", "junit", test_path, f"package {package};   (the same package). The test class is called {name}. Use JUnit 5 (org.junit.jupiter.api)", command, name)


def target_of(root: str, path: str, code: str, index: CodeIndex) -> Target:
    """How a file is tested, by what the project already uses. Raises NoFramework."""
    language, base = language_of(path), Path(root)
    if is_test(path):
        raise NoFramework(f"{path} is a test")
    if language == "python":
        return _python(base, path, index)
    if language in ("javascript", "typescript"):
        return _javascript(base, path, language, code)
    if language == "go":
        return _go(base, path, code)
    if language == "java":
        return _java(base, path, code)
    raise NoFramework(f"{path}: tests can be written for Python, JavaScript, TypeScript, Go and Java")


# ---------------- reading what a run said ----------------

def _between(text: str, start: int, stop: int) -> str:
    return " ".join(x.strip() for x in text[start:stop].splitlines() if x.strip())[:400]


def read_output(t: Target, ok: bool, log: str, suite: Suite) -> Outcome:
    """The tests of the new file by name. A run without any named test is a problem of the whole file."""
    log = re.sub(r"\x1b\[[0-9;]*m", "", log)
    passed: list[str] = []
    failed: dict[str, str] = {}
    if t.framework == "pytest":
        for m in re.finditer(r"^(PASSED|FAILED|ERROR) \S+?::([\w:]+)(\[[^\n]*?\])?(?: - (.*))?$", log, re.M):
            name = m[2].split("::")[-1]
            if m[1] == "PASSED":
                passed.append(name)
            else:
                failed[name] = (m[4] or m[1].lower())[:400]
    elif t.framework in ("jest", "vitest"):
        for m in re.finditer(r"^\s*([✓√✕×✗])\s+(.+?)(?:\s+\(?\d+(?:\.\d+)?\s*m?s\)?)?$", log, re.M):
            name = m[2].split(" > ")[-1].strip()
            if m[1] in "✓√":
                passed.append(name)
            else:
                at = log.find(name, m.end())
                failed[name] = _between(log, at + len(name), at + 700) if at > 0 else "failed"
    elif t.framework == "node:test":
        for m in re.finditer(r"^\s*(not ok|ok) \d+ - (.+?)(?: # .*)?$", log, re.M):
            if m[2] == t.test_path or m[2].endswith("/" + t.test_path):
                continue                               # the line for the file itself
            if m[1] == "ok":
                passed.append(m[2])
            else:
                failed[m[2]] = _between(log, m.end(), m.end() + 600)
    elif t.framework == "go test":
        starts = list(re.finditer(r"^=== RUN\s+(Test\w*)$", log, re.M))
        for m in re.finditer(r"^--- (PASS|FAIL): (Test\w*)", log, re.M):
            if m[1] == "PASS":
                passed.append(m[2])
            else:
                begin = next((s.end() for s in starts if s[1] == m[2]), m.end())
                failed[m[2]] = _between(log, begin, m.start()) or _between(log, m.end(), m.end() + 400) or "failed"
    elif t.framework == "junit":
        for folder in ("target/surefire-reports", "build/test-results/test"):
            for m in re.finditer(r'<testcase\s[^>]*?name="(\w+)[^"]*"[^>]*?(/>|>(.*?)</testcase>)', _report(t, folder, suite), re.S):
                body = m[3] or ""
                if "<failure" in body or "<error" in body:
                    failed[m[1]] = " ".join(re.sub(r"<[^>]+>", " ", body).split())[:400]
                elif "<skipped" not in body:
                    passed.append(m[1])
    failed = {k: v for k, v in failed.items()}
    passed = [n for n in dict.fromkeys(passed) if n not in failed]        # one case of a parametrised test failed: the test failed
    if not passed and not failed:
        return Outcome([], {}, " ".join(log.split())[-900:] or ("no test ran" if ok else "the file did not run"))
    return Outcome(passed, failed)


def _report(t: Target, folder: str, suite: Suite) -> str:
    package = t.imports.split(";")[0].removeprefix("package ").strip()
    module = t.test_path.partition("src/test/java")[0]
    return suite.read(f"{module}{folder}/TEST-{package + '.' if package else ''}{t.module}.xml") or ""


# ---------------- the text of a test file ----------------

def names_in(text: str, language: str) -> list[str]:
    """The tests of a file in order."""
    if language == "python":
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return []
        return [f.name for n in tree.body for f in ([n] if not isinstance(n, ast.ClassDef) else n.body) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name.startswith("test")]
    if language == "java":
        return [m["name"] for m in JAVA_TEST.finditer(text)]
    return [n for n, _, _ in testvalidity.blocks(text, language)]


def without(text: str, names: set[str], language: str) -> str:
    """The file without these tests. Imports and helpers stay."""
    if not names:
        return text
    if language == "java":
        out, last = "", 0
        for m in JAVA_TEST.finditer(text):
            end = contracts.balanced(text, m.end() - 1)
            if m["name"] in names and end > 0:
                out, last = out + text[last:m.start()].rstrip() + "\n", end
        return out + text[last:]
    if language == "python":
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return text
        drop: set[int] = set()
        for n in tree.body:
            inside = n.body if isinstance(n, ast.ClassDef) else [n]
            gone = [f for f in inside if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name in names]
            whole = isinstance(n, ast.ClassDef) and gone and not any(isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name.startswith("test") and f not in gone for f in inside)
            for f in [n] if whole else gone:
                drop |= set(range(min([f.lineno, *(d.lineno for d in f.decorator_list)]), (f.end_lineno or f.lineno) + 1))
        kept = "\n".join(x for i, x in enumerate(text.split("\n"), 1) if i not in drop)
        return re.sub(r"\n{4,}", "\n\n\n", kept).rstrip("\n") + "\n"
    return re.sub(r"\n{3,}", "\n\n", testvalidity.remove_tests(text, names, language))
