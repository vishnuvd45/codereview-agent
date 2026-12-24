"""Runs a project's own tests, for changes this tool makes (core/auto_fix.py, core/qa/). The project's code is not trusted: it runs in a container
without network, without anything of this machine and without rights, or not at all. SANDBOX_MODE=local runs it here, for your own code only.

One container serves several runs, so that the packages are installed once: `with open_suite(folder, plan) as s: s.run(); s.put(path, text); s.run()`.
"""
from __future__ import annotations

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
from dataclasses import dataclass
from pathlib import Path

from app.config import get_settings
from core import sandbox
from core.repo_index import is_denied

log = logging.getLogger(__name__)
SKIP = {".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".mypy_cache", ".pytest_cache"}
MAX_TOTAL = 200_000_000
WORK = "/work"
PYTEST_NOTHING = 5                                     # pytest's exit code for "no tests collected"


class SuiteError(RuntimeError):
    """The tests could not be run; the message says why. That is not a failed test."""


@dataclass(frozen=True)
class SuiteConfig:
    """`tests` in .codereview.yml. `setup` runs with network access, the tests run without."""
    command: str = ""
    setup: str = ""
    image: str = ""
    timeout: int = 600


@dataclass(frozen=True)
class Plan:
    command: str
    image: str
    setup: str = ""
    timeout: int = 600


@dataclass
class SuiteResult:
    ok: bool
    summary: str                                       # the runner's last line, or why there is no result
    log: str
    seconds: float
    empty: bool = False                                # the runner found no tests


def plan_for(root: str, config: SuiteConfig | None = None) -> Plan | None:
    """How the tests of a project are run: as its settings say, else by what the folder looks like. None: no tests known."""
    c = config or SuiteConfig()
    base = Path(root)

    def image(language: str) -> str:
        return c.image or sandbox.image_of(sandbox.LANGS[language])
    if c.command:
        first = next((w for w in c.command.split() if "=" not in w), "")
        language = {"npm": "javascript", "npx": "javascript", "node": "javascript", "yarn": "javascript", "go": "go", "mvn": "java", "gradle": "java", "./gradlew": "java"}.get(first, "python")
        return Plan(c.command, image(language), c.setup, c.timeout)
    if (base / "go.mod").is_file() and next(base.rglob("*_test.go"), None):
        return Plan("go test ./...", image("go"), c.setup, c.timeout)
    names = [p for p in _files(base) if p.suffix == ".py" and (p.name.startswith("test_") or p.name.endswith("_test.py"))]
    if names:
        return Plan("python -m pytest -q -p no:cacheprovider", image("python"), c.setup, c.timeout)
    try:
        script = json.loads((base / "package.json").read_text(encoding="utf-8")).get("scripts", {}).get("test", "")
    except (OSError, ValueError, AttributeError):
        script = ""
    if script and "no test specified" not in script:
        return Plan("npm test --silent", image("javascript"), c.setup, c.timeout)
    return None


def plan_or_default(root: str, config: SuiteConfig | None, language: str) -> Plan:
    """`plan_for`, and for a project without any test the usual command of its language."""
    if plan := plan_for(root, config):
        return plan
    c = config or SuiteConfig()
    command = {"python": "python -m pytest -q -p no:cacheprovider", "go": "go test ./...", "java": "mvn -q -o test"}.get(language, "node --test")
    known = sandbox.LANGS.get(language) or sandbox.LANGS["python"]
    return Plan(command, c.image or sandbox.image_of(known), c.setup, c.timeout)


def _files(base: Path) -> list[Path]:
    out = []
    for folder, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP and not (Path(folder) / d).is_symlink())
        out += [Path(folder) / n for n in sorted(names) if not (Path(folder) / n).is_symlink()]
    return out


def _tar(root: Path) -> bytes:
    """The project without secret files, links and installed packages."""
    buf, total = io.BytesIO(), 0
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for p in _files(root):
            rel = p.relative_to(root).as_posix()
            if is_denied(rel):
                continue
            total += p.stat().st_size
            if total > MAX_TOTAL:
                raise SuiteError(f"the project is larger than {MAX_TOTAL // 1_000_000} MB, so its tests were not run")
            tar.add(p, arcname=rel, recursive=False)
    return buf.getvalue()


def _judge(code: int, text: str, seconds: float, command: str) -> SuiteResult:
    lines = [re.sub(r"\x1b\[[0-9;]*m", "", x).strip(" =") for x in text.splitlines() if x.strip()]
    if code == PYTEST_NOTHING and "pytest" in command:
        return SuiteResult(False, "the test runner found no tests", text[-4000:], seconds, empty=True)
    counts = [x for x in lines if re.search(r"\b\d+ (?:passed|failed|errors?)\b|^(?:ok|FAIL|PASS)\b|Tests:", x)]
    return SuiteResult(code == 0, (counts or lines or [f"exit code {code}"])[-1][:200], text[-4000:], seconds)


class Suite:
    """A place where the tests run again and again. Made by `open_suite`."""

    def __init__(self, plan: Plan) -> None:
        self.plan = plan
        self.runs = 0

    def run(self, command: str = "") -> SuiteResult:
        """`command`: something else than the whole suite, for example one test file."""
        start = time.perf_counter()
        self.runs += 1
        code, text = self._exec(command or self.plan.command, self.plan.timeout)
        return _judge(code, text, round(time.perf_counter() - start, 1), command or self.plan.command)

    def put(self, path: str, text: str | None) -> None:
        """Writes a file of the project there; None deletes it."""
        raise NotImplementedError

    def read(self, path: str) -> str | None:
        raise NotImplementedError

    def close(self) -> None:
        """Removes everything."""

    def _exec(self, command: str, timeout: int) -> tuple[int, str]:
        raise NotImplementedError

    def __enter__(self) -> Suite:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _inside(path: str) -> str:
    parts = Path(path).parts
    if not parts or Path(path).is_absolute() or ".." in parts:
        raise SuiteError(f"not a path inside the project: {path}")
    return Path(path).as_posix()


class DockerSuite(Suite):
    def __init__(self, root: str, plan: Plan) -> None:
        super().__init__(plan)
        s = get_settings()
        sandbox.ensure_image(plan.image)
        self.name = f"cra-suite-{uuid.uuid4().hex[:10]}"
        payload = _tar(Path(root))
        started = self._docker(["run", "-d", "--rm", "--name", self.name, "--network", "bridge" if plan.setup else "none", "--memory", s.sandbox_memory, "--memory-swap", s.sandbox_memory,
                                "--cpus", s.sandbox_cpus, "--pids-limit", "512", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", *sandbox.seccomp_args(), "-e", "CI=true", "-e", "PYTHONDONTWRITEBYTECODE=1",
                                "--entrypoint", "sleep", plan.image, str(plan.timeout * 20 + 3600)], timeout=60)
        if started.returncode:
            raise SuiteError(f"docker could not start the tests: {started.stderr.decode('utf-8', 'replace')[-300:]}")
        try:
            self._must(["exec", "-i", self.name, "sh", "-c", f"mkdir -p {WORK} && tar --no-same-owner -xf - -C {WORK}"], "the project could not be copied into the container", payload)
            if plan.setup:
                code, text = self._exec(plan.setup, 900)
                if code:
                    raise SuiteError(f"the setup of the tests failed ({plan.setup}): {text[-400:]}")
                self._must(["network", "disconnect", "bridge", self.name], "the network could not be switched off")
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _docker(args: list[str], payload: bytes | None = None, timeout: int = 300) -> subprocess.CompletedProcess:
        return subprocess.run(["docker", *args], input=payload, capture_output=True, timeout=timeout)

    def _must(self, args: list[str], what: str, payload: bytes | None = None) -> bytes:
        p = self._docker(args, payload)
        if p.returncode:
            raise SuiteError(f"{what}: {p.stderr.decode('utf-8', 'replace')[-300:]}")
        return p.stdout

    def _exec(self, command: str, timeout: int) -> tuple[int, str]:
        # `timeout` inside the container ends the tests themselves; the outer limit is for a container that hangs
        try:
            p = self._docker(["exec", self.name, "sh", "-c", f"cd {WORK} && {{ timeout -k 5 {timeout} sh -c {shlex.quote(command)} > /tmp/.out 2>&1; code=$?; tail -c 60000 /tmp/.out; exit $code; }}"], timeout=timeout + 60)
        except subprocess.TimeoutExpired:
            return 124, f"no end after {timeout} seconds"
        text = (p.stdout + p.stderr).decode("utf-8", "replace")
        return p.returncode, text + (f"\nstopped after {timeout} seconds" if p.returncode in (124, 137) else "")

    def put(self, path: str, text: str | None) -> None:
        target, folder = shlex.quote(f"{WORK}/{_inside(path)}"), shlex.quote(f"{WORK}/{Path(_inside(path)).parent.as_posix()}")
        if text is None:
            self._must(["exec", self.name, "rm", "-f", f"{WORK}/{_inside(path)}"], f"{path} could not be deleted")
            return
        self._must(["exec", "-i", self.name, "sh", "-c", f"mkdir -p {folder} && cat > {target}"], f"{path} could not be written", text.encode())

    def read(self, path: str) -> str | None:
        p = self._docker(["exec", self.name, "cat", f"{WORK}/{_inside(path)}"])
        return p.stdout.decode("utf-8", "replace") if p.returncode == 0 else None

    def close(self) -> None:
        try:
            self._docker(["rm", "-f", self.name], timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            log.warning("the container %s could not be removed", self.name)


class LocalSuite(Suite):
    """SANDBOX_MODE=local: a copy of the project in a temporary folder, on this machine, with its installed packages. For your own code only."""

    def __init__(self, root: str, plan: Plan) -> None:
        super().__init__(plan)
        self.folder = Path(tempfile.mkdtemp(prefix="cra-suite-"))
        with tarfile.open(fileobj=io.BytesIO(_tar(Path(root)))) as tar:
            tar.extractall(self.folder / "work", filter="data")
        (self.folder / "home").mkdir()
        if (modules := Path(root).resolve() / "node_modules").is_dir():
            try:
                os.symlink(modules, self.folder / "work" / "node_modules", target_is_directory=True)
            except OSError:                            # Windows without the right to make links
                shutil.copytree(modules, self.folder / "work" / "node_modules")

    def _exec(self, command: str, timeout: int) -> tuple[int, str]:
        keep = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TEMP", "TMP", "COMSPEC", "PATHEXT", "GOPATH", "JAVA_HOME")
        env = {k: v for k, v in os.environ.items() if k.upper() in keep}              # no keys, no tokens
        home = str(self.folder / "home")
        env.update({"HOME": home, "USERPROFILE": home, "CI": "true", "PYTHONDONTWRITEBYTECODE": "1"})
        argv = shlex.split(command)
        while argv and (m := re.fullmatch(r"(PYTHONPATH|NODE_ENV)=(.*)", argv[0], re.S)):      # the shell of the container does this by itself
            env[m[1]] = os.pathsep.join(m[2].split(":")) if m[1] == "PYTHONPATH" else m[2]
            argv.pop(0)
        if argv[0] in ("python", "python3"):
            argv[0] = sys.executable
        elif found := shutil.which(argv[0]):
            argv[0] = found
        try:
            p = subprocess.run(argv, cwd=self.folder / "work", env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, f"stopped after {timeout} seconds"
        except OSError as e:
            raise SuiteError(f"{argv[0]} could not be started: {e}") from e
        return p.returncode, (p.stdout + p.stderr)[-60000:]

    def put(self, path: str, text: str | None) -> None:
        target = self.folder / "work" / _inside(path)
        if text is None:
            target.unlink(missing_ok=True)
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="")

    def read(self, path: str) -> str | None:
        try:
            return (self.folder / "work" / _inside(path)).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def close(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)


def open_suite(root: str, plan: Plan, allow_local: bool = True) -> Suite:
    """The suite in Docker, or on this machine when SANDBOX_MODE=local says so. Raises SuiteError when neither is possible: there is no silent
    way out to running foreign code here. `allow_local`: False on a server that handles other people's pull requests."""
    setting = get_settings().sandbox_mode
    try:
        if setting == "local" and allow_local:
            return LocalSuite(root, plan)
        if setting == "off":
            raise SuiteError("the sandbox is switched off (SANDBOX_MODE=off)")
        if not sandbox.docker_available():
            raise SuiteError("Docker is not running, and the project's tests are not run directly on this machine (SANDBOX_MODE=local allows it for your own code)")
        return DockerSuite(root, plan)
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        raise e if isinstance(e, SuiteError) else SuiteError(str(e)[:300]) from e
