"""Runs AI-written tests against the reviewed code, in 9 languages, safely.

docker: a throwaway container per run with no network, limited memory, CPU and processes, and a
        read-only file system (only /tmp is writable). Used for every language when Docker is running.
local:  the language's own tools on this machine (python, node, javac, go, ruby, php, gcc) with a
        timeout. Not isolated: use it only for your own code.

Every run has up to three phases. A failure in each is reported as one result:
    "load file"  - the reviewed file does not compile or load (or needs a package that is not installed)
    "load tests" - the generated tests do not compile or load
    "run"        - the tests run; each test reports pass or fail
"""
import io
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable

from app.config import get_settings
from core.models import TestResult

log = logging.getLogger(__name__)
HARNESS = Path(__file__).resolve().parent.parent / "sandbox"
MARKER = "__CRA_RESULTS__"
FAIL = "__CRA_PHASE_FAILED__"


PHASES = {"load file", "load tests", "collect tests"}

TEST_PATTERNS = {
    "python": r"^\s*def\s+test_\w*\s*\(",
    "javascript": r"\b(?:test|it)\s*\(\s*[\"'`]",
    "typescript": r"\b(?:test|it)\s*\(\s*[\"'`]",
    "java": r"\bstatic\s+void\s+test\w*\s*\(\s*\)",
    "go": r"^\s*func\s+Test\w*\s*\(",
    "ruby": r"^\s*(?:test|it)\s+[\"']",
    "php": r"\btest\s*\(\s*[\"']",
    "c": r"^\s*TEST\s*\(",
    "cpp": r"^\s*TEST\s*\(",
}


def count_tests(tests: str, language: str) -> int:
    pattern = TEST_PATTERNS.get(language)
    return len(re.findall(pattern, tests, re.M)) if pattern else 0


@dataclass
class SandboxReport:
    results: list
    mode: str
    log: str = ""
    exit_code: int | None = None
    written: int = 0
    stats: dict = field(default_factory=dict)


def run_stats(results: list[TestResult], written: int, mode: str, exit_code: int | None, seconds: float,
              output_bytes: int = 0, truncated: bool = False, usage: dict | None = None) -> dict:
    """Counts for one sandbox run. 'collected' = tests the runner found; 'executed' = tests that ran to a result."""
    phase = next((r.name for r in results if r.name in PHASES), "")
    ran = [r for r in results if r.name not in PHASES]
    skipped = [r for r in ran if r.ok and r.error.startswith("skipped")]
    not_run = [r for r in ran if not r.ok and r.error.startswith("not run")]
    s = get_settings()
    stats = {
        "mode": mode, "duration_s": round(seconds, 2), "exit_code": exit_code, "written": written,
        "collected": len(ran), "executed": len(ran) - len(skipped) - len(not_run),
        "passed": sum(1 for r in ran if r.ok) - len(skipped), "failed": sum(1 for r in ran if not r.ok) - len(not_run),
        "skipped": len(skipped) + len(not_run), "failed_phase": phase, "output_bytes": output_bytes,
        "output_truncated": truncated,
        "limits": {"memory": s.sandbox_memory, "cpus": s.sandbox_cpus, "pids": SANDBOX_PIDS,
                   "timeout_s": s.sandbox_timeout, "tmpfs": s.sandbox_tmpfs, "max_file_mb": s.sandbox_max_file_mb,
                   "max_output_kb": MAX_OUTPUT_CHARS // 1000} if mode == "docker" else
                  {"timeout_s": s.sandbox_timeout, "max_output_kb": MAX_OUTPUT_CHARS // 1000,
                   "isolation": "none (SANDBOX_MODE=local: trusted code only, no memory/file limits)"},
    }
    stats["resources"] = usage or {"cpu_s": None, "max_rss_mb": None,
                                   "note": "not measured inside Docker" if mode == "docker" else "not available on this OS"}
    return stats


@dataclass
class Step:
    phase: str               # "load file" | "load tests" | "run"
    argv: list[str]          # {out} is replaced with a writable folder


@dataclass
class Lang:
    name: str
    image: str
    tools: list[str]                                   # needed for local mode
    prepare: Callable[[Path, str, str, str], list[Step]]  # (work, code, tests, module_name) -> steps
    parse: str = "marker"                              # "marker" or "gotest"
    extra_timeout: int = 0
    env: dict = field(default_factory=dict)
    posix_only: bool = False                           # local mode needs Linux/macOS


def _write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


# ---------------- per-language setup ----------------

def _python(work, code, tests, module):
    _write(work / "target.py", code)
    _write(work / "tests_gen.py", tests)
    shutil.copy(HARNESS / "python" / "runner.py", work / "runner.py")
    return [Step("run", ["{python}", "runner.py"])]


def _js(lang):
    def prepare(work, code, tests, module):
        _write(work / ("target.ts" if lang == "typescript" else "target.js"), code)
        _write(work / "tests_gen.js", tests)
        shutil.copy(HARNESS / "js" / "runner.js", work / "runner.js")
        return [Step("run", ["node", "runner.js", lang])]
    return prepare


JAVA_PUBLIC = re.compile(r"^\s*public\s+(?:(?:abstract|final|sealed|non-sealed|static)\s+)*(?:class|interface|enum|record)\s+(\w+)", re.M)


def java_file_name(code: str) -> str:
    m = JAVA_PUBLIC.search(code)
    return f"{m.group(1)}.java" if m else "Target.java"


def _java(work, code, tests, module):
    name = java_file_name(code)
    code = re.sub(r"^(\s*)package\s+[\w.]+\s*;", r"\1// package removed for the sandbox", code, count=1, flags=re.M)
    tests = re.sub(r"^(\s*)package\s+[\w.]+\s*;", r"\1", tests, count=1, flags=re.M)
    _write(work / name, code)
    _write(work / "GeneratedTests.java", tests)
    shutil.copy(HARNESS / "java" / "CraRunner.java", work / "CraRunner.java")
    return [
        Step("load file", ["javac", "-encoding", "UTF-8", "-nowarn", "-d", "{out}", name]),
        Step("load tests", ["javac", "-encoding", "UTF-8", "-nowarn", "-cp", "{out}", "-d", "{out}",
                            "GeneratedTests.java", "CraRunner.java"]),
        Step("run", ["java", "-cp", "{out}", "CraRunner", name]),
    ]


def _go(work, code, tests, module):
    pkg = re.search(r"^\s*package\s+(\w+)", code, re.M)
    pkg = pkg.group(1) if pkg else "main"
    tests = re.sub(r"^\s*package\s+\w+", f"package {pkg}", tests, count=1, flags=re.M) \
        if re.search(r"^\s*package\s+\w+", tests, re.M) else f"package {pkg}\n\n" + tests
    _write(work / "go.mod", "module cra\n\ngo 1.22\n")
    _write(work / "target.go", code)
    _write(work / "target_test.go", tests)
    return [Step("run", ["go", "test", "-v", "-count=1", "-timeout", "20s", "."])]


def _ruby(work, code, tests, module):
    _write(work / "target.rb", code)
    _write(work / "tests_gen.rb", tests)
    shutil.copy(HARNESS / "ruby" / "runner.rb", work / "runner.rb")
    return [Step("run", ["ruby", "runner.rb"])]


def _php(work, code, tests, module):
    if not code.lstrip().startswith("<?php"):
        code = "<?php " + code  # same line, so line numbers stay the same
    if not tests.lstrip().startswith("<?php"):
        tests = "<?php\n" + tests
    _write(work / "target.php", code)
    _write(work / "tests_gen.php", tests)
    shutil.copy(HARNESS / "php" / "runner.php", work / "runner.php")
    return [Step("run", ["php", "runner.php"])]


def _c(cpp):
    def prepare(work, code, tests, module):
        ext, compiler, std = ("cpp", "g++", "-std=c++17") if cpp else ("c", "gcc", "-std=gnu17")
        _write(work / f"target.{ext}", code)
        _write(work / f"tests_gen.{ext}", tests)
        shutil.copy(HARNESS / "c" / "cra_test.h", work / "cra_test.h")
        shutil.copy(HARNESS / "c" / "cra_main.c", work / f"cra_main.{ext}")
        return [
            Step("load file", [compiler, std, "-w", "-fsyntax-only", "-Dmain=cra_target_main", f"target.{ext}"]),
            Step("load tests", [compiler, std, "-w", "-O0", "-g", f"cra_main.{ext}", "-o", "{out}/cra_tests", "-lm"]),
            Step("run", ["{out}/cra_tests"]),
        ]
    return prepare


GO_ENV = {"GOCACHE": "{out}/gocache", "GOPATH": "{out}/gopath", "GOTMPDIR": "{out}", "GOFLAGS": "-mod=mod",
          "GOTOOLCHAIN": "local", "CGO_ENABLED": "0", "GOPROXY": "off", "HOME": "{out}"}

LANGS: dict[str, Lang] = {
    "python": Lang("python", "python:3.11-slim", ["python"], _python),
    "javascript": Lang("javascript", "node:22-slim", ["node"], _js("javascript")),
    "typescript": Lang("typescript", "node:22-slim", ["node"], _js("typescript")),
    "java": Lang("java", "eclipse-temurin:21-jdk", ["javac", "java"], _java, extra_timeout=40),
    "go": Lang("go", "golang:1.23", ["go"], _go, parse="gotest", extra_timeout=120, env=GO_ENV),
    "ruby": Lang("ruby", "ruby:3.3-slim", ["ruby"], _ruby),
    "php": Lang("php", "php:8.3-cli", ["php"], _php),
    "c": Lang("c", "gcc:14", ["gcc"], _c(False), extra_timeout=30, posix_only=True),
    "cpp": Lang("cpp", "gcc:14", ["g++"], _c(True), extra_timeout=30, posix_only=True),
}
SUPPORTED = set(LANGS)


# ---------------- choosing docker / local / off ----------------

@lru_cache
def docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=8).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


@lru_cache
def _node_strips_types() -> bool:
    """TypeScript tests need Node 22.13+ (module.stripTypeScriptTypes)."""
    try:
        p = subprocess.run(["node", "-e", "process.exit(typeof require('node:module').stripTypeScriptTypes"
                            " === 'function' ? 0 : 1)"], capture_output=True, timeout=15)
        return p.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _local_ok(lang: Lang) -> bool:
    if lang.posix_only and os.name == "nt":
        return False
    if not all(t == "python" or shutil.which(t) for t in lang.tools):
        return False
    if lang.name == "typescript" and not _node_strips_types():
        return False
    return True


def mode_for(language: str) -> str:
    """docker | local | off for this language.

    Untrusted code runs only in Docker by default. If Docker is not running, tests are turned off: there is
    no silent fallback to running code on this machine. SANDBOX_MODE=local is an explicit opt-in for code
    you trust (your own files).
    """
    lang = LANGS.get(language)
    setting = get_settings().sandbox_mode
    if not lang or setting == "off":
        return "off"
    if setting == "local":
        return "local" if _local_ok(lang) else "off"
    return "docker" if docker_available() else "off"


def sandbox_mode() -> str:
    """Overall mode, shown in the UI (based on Python)."""
    return mode_for("python")


def why_off(language: str) -> str:
    lang = LANGS.get(language)
    if not lang:
        return f"tests are not supported for {language} yet"
    setting = get_settings().sandbox_mode
    if setting == "off":
        return "sandbox is turned off (SANDBOX_MODE=off)"
    if setting != "local":
        return ("Docker is not running, and untrusted code is never run directly on this machine. Start Docker "
                "Desktop, or set SANDBOX_MODE=local to run tests here (only for code you trust)")
    if language == "typescript" and shutil.which("node"):
        return "TypeScript tests need Node.js 22.13 or newer (or Docker Desktop)"
    if lang.posix_only and os.name == "nt":
        return f"start Docker Desktop to run {language} tests on Windows"
    tools = " and ".join(lang.tools)
    return f"start Docker Desktop, or install {tools}, to run {language} tests"


def languages_status() -> dict[str, str]:
    return {name: mode_for(name) for name in LANGS}


# ---------------- running ----------------

def _clean(text: str) -> str:
    lines = [l for l in text.splitlines() if l.strip() and not l.startswith("Picked up ")]
    return "\n".join(lines)[-700:]


def _marker_line(out: str) -> str:
    """The results line, even when a test printed text without a trailing newline right before it."""
    i = out.rfind(MARKER)
    return out[i:].split("\n", 1)[0] if i >= 0 else ""


def _parse_marker(out: str) -> list[TestResult]:
    line = _marker_line(out)
    if line:
        return [TestResult(name=r["name"], ok=r["ok"], error=" ".join(str(r.get("error", "")).split())[:400])
                for r in json.loads(line[len(MARKER):])]
    raise RuntimeError("sandbox produced no results: " + _clean(out)[-300:])


GO_RESULT = re.compile(r"^\s*--- (PASS|FAIL|SKIP): (\S+)")


def _parse_gotest(out: str, tests: str) -> list[TestResult]:
    if "[build failed]" in out or "[setup failed]" in out or re.search(r"^#\s", out, re.M):
        errors = [l for l in out.splitlines() if re.search(r"\.go:\d+", l)]
        phase = "load file" if any("target.go" in l and "target_test.go" not in l for l in errors) else "load tests"
        return [TestResult(name=phase, ok=False, error=_clean("\n".join(errors) or out)[-400:])]
    results: dict[str, TestResult] = {}
    pending: list[str] = []
    last_run = last_result = ""
    crashed, panic_msg = "", ""
    lines = out.splitlines()
    for i, line in enumerate(lines):
        m = GO_RESULT.match(line)
        if line.startswith("=== RUN"):
            last_run = line.split()[-1]
        elif m:
            ok = m.group(1) != "FAIL"
            last_result = m.group(2)
            err = "skipped" if m.group(1) == "SKIP" else "" if ok else ("; ".join(pending)[:400] or "test failed")
            results[last_result] = TestResult(name=last_result, ok=ok, error=err)
            pending = []
        elif line.startswith("    ") and ".go:" in line:
            pending.append(line.strip())
        elif line.startswith("panic: ") and not panic_msg:
            panic_msg = line[7:].replace(" [recovered]", "")
            crashed = last_result if last_result in results and not results[last_result].ok else last_run
            where = re.search(r"target\.go:(\d+)", "\n".join(lines[i:]))
            panic_msg = f"panic: {panic_msg}" + (f" (target.go line {where.group(1)})" if where else "")
    if panic_msg:
        if crashed:
            results[crashed] = TestResult(name=crashed, ok=False, error=panic_msg[:400])
        for name in re.findall(r"^func (Test\w+)\(", tests, re.M):
            if name not in results:
                results[name] = TestResult(name=name, ok=False, error="not run: an earlier test crashed the test program")
    return list(results.values())


def run_tests(code: str, tests: str, repo_dir: str | None = None, module_name: str = "",
              language: str = "python") -> tuple[list[TestResult], str]:
    report = run_tests_report(code, tests, repo_dir, module_name, language)
    return report.results, report.mode


def run_tests_report(code: str, tests: str, repo_dir: str | None = None, module_name: str = "",
                     language: str = "python", env: dict[str, str] | None = None) -> SandboxReport:
    """Runs the tests and returns results plus what the sandbox printed, its exit code and test counts.
    `env`: extra environment variables, e.g. a stand-in value for a credential a patched file now requires.
    Raises RuntimeError on timeout or a crash of the sandbox itself."""
    lang = LANGS.get(language)
    mode = mode_for(language)
    written = count_tests(tests, language)
    if not lang or mode == "off":
        return SandboxReport([], "off", written=written, stats={"mode": "off", "written": written})
    s = get_settings()
    timeout = s.sandbox_timeout + lang.extra_timeout
    started = time.perf_counter()
    usage: dict | None = None
    with tempfile.TemporaryDirectory(prefix="cra-") as tmp:
        work = Path(tmp)
        steps = lang.prepare(work, code, tests, module_name)
        if mode == "docker":
            out, exit_code = _run_docker(lang, steps, work, repo_dir, module_name, timeout, env)
        else:
            before = _child_usage()
            out, exit_code = _run_local(lang, steps, work, repo_dir, module_name, timeout, env)
            after = _child_usage()
            if before and after:
                usage = {"cpu_s": round(after[0] - before[0], 2), "max_rss_mb": round(after[1], 1)}
    seconds = time.perf_counter() - started
    truncated = TRUNCATED in out
    failed = re.search(rf"^{FAIL}(.+)$", out, re.M)
    if failed:
        results = [TestResult(name=failed.group(1).strip(), ok=False, error=_clean(out[failed.end():]) or "failed")]
    elif lang.parse == "gotest":
        results = _parse_gotest(out, tests)
    else:
        results = _parse_marker(out)
    for r in results:
        if r.name == "load file" and ENV_ERROR.search(r.error):
            r.error = r.error[:500] + " [missing library: environment problem, not a bug]"
    ran = [r for r in results if r.name not in PHASES]
    if written and not ran and not any(r.name in PHASES for r in results):
        results.append(TestResult(name="collect tests", ok=False,
                                  error=f"0 of {written} written tests were found by the {language} test runner "
                                        "(the generated tests do not follow the expected format)"))
    log_text = "\n".join(l.split(MARKER)[0] for l in out.splitlines() if not l.startswith(MARKER)).strip()
    stats = run_stats(results, written, mode, exit_code, seconds, len(out.encode("utf-8", "replace")), truncated, usage)
    return SandboxReport(results, mode, log=_clean_log(log_text), exit_code=exit_code, written=written, stats=stats)


def _child_usage() -> tuple[float, float] | None:
    """(CPU seconds, peak RSS in MB) of finished child processes. POSIX only; peak RSS is the max over children."""
    try:
        import resource
    except ImportError:
        return None
    ru = resource.getrusage(resource.RUSAGE_CHILDREN)
    rss_mb = ru.ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024)
    return ru.ru_utime + ru.ru_stime, rss_mb


def _clean_log(text: str) -> str:
    lines = [l for l in text.splitlines() if not l.startswith("Picked up ")]
    return "\n".join(lines)[-3000:]


ENV_ERROR = re.compile(
    r"package [\w.]+ does not exist|cannot find module providing package|Cannot find module|No module named|"
    r"ModuleNotFoundError|cannot load such file|LoadError|fatal error: [\w./]+\.h(pp)?: No such file|"
    r"Failed opening required|Class \"[\w\\]+\" not found", re.I)


MAX_OUTPUT_CHARS = int(os.getenv("SANDBOX_MAX_OUTPUT_KB", "200")) * 1000
TRUNCATED = "[... output truncated ...]"
SANDBOX_PIDS = 256


def _bounded(text: str) -> str:
    """Cap output a test run can produce (a test printing in a loop must not fill memory)."""
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    marker = _marker_line(text)
    return text[:MAX_OUTPUT_CHARS // 2] + f"\n{TRUNCATED}\n" + text[-MAX_OUTPUT_CHARS // 4:] + ("\n" + marker if marker else "")


def _fill(argv: list[str], out_dir: str) -> list[str]:
    return [a.replace("{out}", out_dir).replace("{python}", sys.executable) for a in argv]


def _run_local(lang: Lang, steps: list[Step], work: Path, repo_dir, module_name, timeout,
               extra_env: dict[str, str] | None = None) -> tuple[str, int | None]:
    out_dir = work / "out"
    out_dir.mkdir()
    secret = ("GITHUB_", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "AWS_", "AZURE_")
    env = {k: v for k, v in os.environ.items() if not k.startswith(secret)}
    # generated tests never see the user's real home folder (a `rm ~/.env` that slipped past validation lands in out/)
    home = out_dir / "home"
    home.mkdir()
    env.update({"HOME": str(home), "USERPROFILE": str(home)})
    env.update({k: v.replace("{out}", str(out_dir)) for k, v in lang.env.items()})
    env.update(_safe_env(extra_env))
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "MODULE_NAME": module_name})
    if repo_dir:
        env["REPO_ROOT"] = str(Path(repo_dir).resolve())
    log_text, code = "", None
    for step in steps:
        try:
            p = subprocess.run(_fill(step.argv, str(out_dir)), cwd=work, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"tests timed out after {timeout}s (possible infinite loop)") from None
        except FileNotFoundError as e:
            raise RuntimeError(f"tool not found: {e}") from e
        text = _bounded((p.stdout or "") + (p.stderr or ""))
        if step.phase != "run" and p.returncode != 0:
            return f"{FAIL}{step.phase}\n{text}", p.returncode
        log_text += text
        code = p.returncode
    return log_text, code


def seccomp_args() -> list[str]:
    """Docker applies its default seccomp profile unless told otherwise. SANDBOX_SECCOMP may point to a stricter
    profile (JSON). Disabling seccomp ("unconfined") is refused."""
    value = get_settings().sandbox_seccomp
    if not value or value == "default":
        return []
    if value.lower() == "unconfined":
        log.warning("SANDBOX_SECCOMP=unconfined is not allowed; using Docker's default seccomp profile")
        return []
    if not Path(value).is_file():
        raise RuntimeError(f"SANDBOX_SECCOMP profile not found: {value}")
    return ["--security-opt", f"seccomp={Path(value).resolve()}"]


REPO_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", "target", ".idea", ".vscode"}
REPO_MAX_FILE = 1_000_000
REPO_MAX_TOTAL = 20_000_000


def _tar_inputs(work: Path, repo_dir: str | None) -> tuple[bytes, bool]:
    """The test files (and, when given, the repository's source files) as one tar stream for the container's stdin.
    Nothing from the host is mounted: on Docker Desktop every bind mount of a new temp folder became a "shared
    folder" (file-sharing prompt, then "Shared folder invalid" once the folder was deleted) and the container waited
    until the review timed out (second laptop, 2026-12-09). Secret files are left out of the repository copy."""
    from core.repo_index import is_denied
    buf = io.BytesIO()
    repo_included = False
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for p in sorted(work.rglob("*")):
            if p.is_file():
                tar.add(p, arcname=f"run/{p.relative_to(work).as_posix()}", recursive=False)
        if repo_dir and Path(repo_dir).is_dir():
            root, total, files = Path(repo_dir).resolve(), 0, []
            for p in sorted(root.rglob("*")):
                rel = p.relative_to(root)
                if (not p.is_file() or set(rel.parts[:-1]) & REPO_SKIP_DIRS or p.stat().st_size > REPO_MAX_FILE
                        or is_denied(rel.as_posix())):
                    continue
                total += p.stat().st_size
                if total > REPO_MAX_TOTAL:
                    files = []
                    log.warning("repository too large to copy into the sandbox (> %d MB); tests run without it",
                                REPO_MAX_TOTAL // 1_000_000)
                    break
                files.append((p, rel))
            for p, rel in files:
                tar.add(p, arcname=f"repo/{rel.as_posix()}", recursive=False)
            repo_included = bool(files)
    return buf.getvalue(), repo_included


def _safe_env(env: dict[str, str] | None) -> dict[str, str]:
    """Only plain variable names, and none that changes how the sandbox itself runs."""
    reserved = re.compile(r"^(?:PATH|HOME|REPO_ROOT|MODULE_NAME|LD_\w+|PYTHON\w*|NODE_\w+|RUBY\w*|JAVA_\w+|GO\w*|PHP\w*)$")
    return {k: v for k, v in (env or {}).items() if re.fullmatch(r"[A-Za-z_]\w*", k) and not reserved.match(k) and "\x00" not in v}


def _run_docker(lang: Lang, steps: list[Step], work: Path, repo_dir, module_name, timeout,
                extra_env: dict[str, str] | None = None) -> tuple[str, int | None]:
    # /tmp below is the container's private tmpfs (see --tmpfs), not the host's /tmp
    out_dir = "/tmp/out"  # nosec B108
    # the files arrive as a tar stream on stdin and are unpacked into the writable tmpfs (no host mounts)
    payload, repo_included = _tar_inputs(work, repo_dir)
    script = [f"mkdir -p {out_dir}", "tar -xf - -C /tmp", "cd /tmp/run"]  # nosec B108
    for i, step in enumerate(steps):
        cmd = " ".join(shlex.quote(a) for a in _fill(step.argv, out_dir)).replace(shlex.quote(sys.executable), "python")
        if step.phase == "run":
            script.append(f"{cmd} 2>&1")
        else:
            log_file = f"/tmp/step{i}.log"  # nosec B108
            script.append(f"{cmd} > {log_file} 2>&1 || {{ echo '{FAIL}{step.phase}'; tail -c 2000 {log_file}; exit 0; }}")
    name = f"cra-{uuid.uuid4().hex[:10]}"
    s = get_settings()
    cmd = ["docker", "run", "--rm", "--name", name, "--network", "none", "--memory", s.sandbox_memory,
           "--memory-swap", s.sandbox_memory, "--cpus", s.sandbox_cpus, "--pids-limit", str(SANDBOX_PIDS),
           "--read-only", "--tmpfs", f"/tmp:rw,exec,size={s.sandbox_tmpfs},mode=1777",  # nosec B108
           "--ulimit", f"fsize={s.sandbox_max_file_mb * 1024 * 1024}", "--ulimit", "nofile=256:256",
           "--user", "65534:65534", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           *seccomp_args(),
           "-e", "HOME=/tmp",
           "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", f"MODULE_NAME={module_name}",
           "-i", "-w", "/tmp"]  # nosec B108
    for k, v in lang.env.items():
        cmd += ["-e", f"{k}={v.replace('{out}', out_dir)}"]
    for k, v in _safe_env(extra_env).items():
        cmd += ["-e", f"{k}={v}"]
    if repo_included:
        cmd += ["-e", "REPO_ROOT=/tmp/repo"]  # nosec B108
    image = image_of(lang)
    cmd += [image, "sh", "-c", " && ".join(script)]
    ensure_image(image)   # a first-time pull must not count against the test time limit
    try:
        p = subprocess.run(cmd, input=payload, capture_output=True, timeout=timeout + 30)
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        raise RuntimeError(f"tests timed out after {timeout}s (possible infinite loop)") from None
    def text(x: bytes | str | None) -> str:
        return x.decode("utf-8", "replace") if isinstance(x, bytes) else (x or "")
    stdout, stderr = text(p.stdout), text(p.stderr)
    if p.returncode == 125:
        raise RuntimeError("docker could not start the sandbox: " + _clean(stderr)[-300:])
    return _bounded(stdout + stderr), p.returncode


_PULLED: set[str] = set()


def image_of(lang: Lang) -> str:
    """SANDBOX_IMAGE replaces the Python image, for example with one that has the project's packages."""
    return get_settings().sandbox_image if lang.name == "python" else lang.image


def ensure_image(image: str, timeout: int = 900) -> None:
    """Pull the sandbox image once, outside the test timeout. Before, `docker run` pulled it inside the time limit and a
    slow first download was reported as "tests timed out (possible infinite loop)"."""
    if image in _PULLED:
        return
    try:
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True, timeout=30).returncode != 0:
            log.info("pulling sandbox image %s (first use)", image)
            r = subprocess.run(["docker", "pull", image], capture_output=True, text=True, timeout=timeout)
            if r.returncode != 0:
                raise RuntimeError(f"could not pull sandbox image {image}: {_clean(r.stderr)[-200:]}")
        _PULLED.add(image)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"pulling sandbox image {image} took longer than {timeout}s") from None
