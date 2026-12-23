"""Optional checkers (core/linters.py). The real programs run where they are installed (CI installs them)."""
import pytest

from core import linters, static
from core.code_utils import is_reviewable, language_of, tool_path
from core.graph import run_static_review


def need(tool):
    return pytest.mark.skipif(not tool_path(linters.BINARIES[tool]), reason=f"{tool} is not installed")


def found(filename, code):
    return {f.rule_id: (f.line, f.severity) for f in run_static_review(filename, code).findings}


def test_which_files_are_read():
    assert [language_of(n) for n in ("Dockerfile", "docker/Dockerfile.dev", "app.dockerfile", "Containerfile", "dockerfile.py")] == ["dockerfile"] * 4 + ["python"]
    assert is_reviewable("deploy/Dockerfile") and not is_reviewable("LICENSE")
    assert linters.tools_for("yaml", ".github/workflows/ci.yml") == ["yamllint", "actionlint"] and linters.tools_for("yaml", "a.yml") == ["yamllint"]
    assert static.applicable("python") == ["bandit", "ruff", "mypy"] and static.applicable("bash", "a.sh") == ["shellcheck"]


def test_a_missing_checker_is_named_with_the_way_to_install_it(monkeypatch):
    monkeypatch.setattr(static, "tools_available", lambda: {})
    _, _, status = static.analyze_with_status("run.sh", "bash", "echo 1\n")
    assert status["shellcheck"] == "unavailable (pip install -r requirements-linters.txt)"


@need("shellcheck")
def test_shell_scripts():
    out = found("clean.sh", '#!/bin/bash\ncd "$1"\nrm -rf "$DIR"/*\n')
    assert out["shellcheck:SC2115"] == (3, "high") and out["shellcheck:SC2164"][0] == 2


@need("hadolint")
def test_dockerfiles():
    out = found("Dockerfile", "FROM python:latest\nRUN apt-get install -y curl\nCOPY . /app\n")
    assert out["hadolint:DL3007"] == (1, "low") and "hadolint:DL3008" not in out             # pinning every system package is a matter of taste


@need("actionlint")
def test_workflows():
    code = "on: issues\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ${{ github.event.issue.title }}\n"
    line, severity = found(".github/workflows/x.yml", code)["actionlint:untrusted-input"]
    assert line == 6 and severity in ("high", "critical")
    assert not any(r.startswith("actionlint") for r in found("other/x.yml", code))


@need("yamllint")
def test_yaml_that_does_not_say_what_it_seems_to():
    assert found("a.yml", "port: 1\nport: 2\n")["yamllint:key-duplicates"] == (2, "medium")
    assert found("a.yml", "a: [1, 2\n")["yamllint:syntax"][1] == "high" and found("a.yml", "a:   1\nb: 'x'\n") == {}
