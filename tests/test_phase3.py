"""Phase 3: per-language static tools with explicit availability, repository index parsers and deny-list."""
import shutil

import pytest

from core import repo_index, static

JS_A = """import { total } from './cart';
const fmt = require('./fmt');

export function checkout(cart) {
  const t = total(cart);
  return fmt.money(t);
}
"""
JS_CART = "export function total(cart) {\n  return cart.reduce((a, b) => a + b.price, 0);\n}\n"
JS_FMT = "function money(x) {\n  return x.toFixed(2);\n}\nmodule.exports = { money };\n"
GO_MAIN = 'package main\n\nimport "fmt"\n\nfunc Total(xs []int) int {\n\tt := 0\n\tfor _, x := range xs {\n\t\tt += x\n\t}\n\treturn t\n}\n\nfunc main() {\n\tfmt.Println(Total([]int{1, 2}))\n}\n'


def test_deny_list():
    for rel in (".env", "config/.env.production", "keys/server.pem", "id_rsa", "deploy/credentials.json",
                "app/secrets.yaml", "x.p12", ".npmrc", "infra/terraform.tfstate"):
        assert repo_index.is_denied(rel), rel
    for rel in ("app/settings.py", "src/env.ts", "keyboard.py", "docs/secret_santa.md", "lib/tokens.py"):
        assert not repo_index.is_denied(rel), rel


@pytest.mark.parametrize("tree_sitter", [False, True])
def test_js_symbols_imports_and_calls(tmp_path, monkeypatch, tree_sitter):
    if tree_sitter:
        pytest.importorskip("tree_sitter_language_pack")
    monkeypatch.setenv("REPO_INDEX_TREE_SITTER", "true" if tree_sitter else "false")
    monkeypatch.setattr(repo_index, "INDEX_VERSION", f"t-{tree_sitter}-{tmp_path.name}")
    (tmp_path / "cart.js").write_text(JS_CART)
    (tmp_path / "fmt.js").write_text(JS_FMT)
    idx = repo_index.build(str(tmp_path), extra={"app.js": JS_A})
    assert idx.files["app.js"].parser == ("tree-sitter" if tree_sitter else "regex")
    assert ("app.js::checkout", "cart.js::total") in idx.edges
    names = {s.name for s in idx.files["fmt.js"].symbols}
    assert "money" in names


def test_go_index_with_and_without_tree_sitter(tmp_path, monkeypatch):
    monkeypatch.setenv("REPO_INDEX_TREE_SITTER", "false")
    fi = repo_index.parse_file("main.go", GO_MAIN)
    assert {s.name for s in fi.symbols} == {"Total", "main"} and fi.parser == "regex"
    assert "Total" in next(s for s in fi.symbols if s.name == "main").calls
    assert fi.imports[0]["module"] == "fmt"
    try:
        import tree_sitter_language_pack  # noqa: F401
    except ImportError:
        return
    monkeypatch.setenv("REPO_INDEX_TREE_SITTER", "true")
    ts = repo_index.parse_file("main.go", GO_MAIN)
    assert ts.parser == "tree-sitter" and {s.name for s in ts.symbols} == {"Total", "main"}
    assert ts.imports[0]["module"] == "fmt"


def test_python_relative_imports_and_methods(tmp_path, monkeypatch):
    monkeypatch.setattr(repo_index, "INDEX_VERSION", f"py-{tmp_path.name}")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "db.py").write_text("class Repo:\n    def save(self, x):\n        return self.check(x)\n\n"
                                            "    def check(self, x):\n        return x\n")
    (tmp_path / "pkg" / "svc.py").write_text("from .db import Repo\n\n\ndef run(x):\n    return Repo().save(x)\n")
    idx = repo_index.build(str(tmp_path))
    assert ("pkg/db.py::Repo.save", "pkg/db.py::Repo.check") in idx.edges  # self.method()
    assert ("pkg/svc.py::run", "pkg/db.py::Repo") in idx.edges              # relative import of a class


# ---------- static tools ----------

def test_unavailable_tools_are_reported_not_claimed(monkeypatch):
    monkeypatch.setattr(static, "tools_available", lambda: {t: False for t in static.TOOL_BINARIES})
    found, used, status = static.analyze_with_status("a.py", "python", "def f(x):\n    return x\n")
    assert status["mypy"].startswith("unavailable") and status["bandit"].startswith("unavailable")
    assert used == ["rules"] and status["rules"] == "ran"
    _, _, ts = static.analyze_with_status("a.ts", "typescript", "let x = 1;\n")
    assert ts["tsc"].startswith("unavailable (npm install -g typescript)")


@pytest.mark.skipif(not shutil.which("mypy"), reason="mypy not installed")
def test_mypy_type_errors():
    found, _, status = static.analyze_with_status("a.py", "python", "def f(x: int) -> str:\n    return x + 1\n")
    assert status["mypy"] == "ran"
    m = next(f for f in found if f.agent == "Static: mypy")
    assert m.line == 2 and m.rule_id == "mypy:return-value" and m.status == "confirmed"


@pytest.mark.skipif(not shutil.which("tsc"), reason="TypeScript compiler not installed")
def test_tsc_type_errors_ignore_missing_node_types():
    code = "let n: number = 'x';\nconst fs = require('fs');\nexport {};\n"
    found, _, status = static.analyze_with_status("a.ts", "typescript", code)
    assert status["tsc"] == "ran"
    assert [(f.line, f.rule_id) for f in found if f.agent == "Static: tsc"] == [(1, "tsc:TS2322")]


@pytest.mark.skipif(not shutil.which("tsc"), reason="TypeScript compiler not installed")
def test_tsc_reads_jsx_in_tsx_files():
    code = ("import { useState } from 'react';\n"
            "export function Counter({ start }: { start: number }) {\n"
            "  const label: string = start;\n"
            "  return <p className=\"count\">{label}<br /></p>;\n"
            "}\n")
    found, _, status = static.analyze_with_status("src/Counter.tsx", "typescript", code)
    assert status["tsc"] == "ran"
    assert [(f.line, f.rule_id) for f in found if f.agent == "Static: tsc"] == [(3, "tsc:TS2322")]  # no syntax errors


@pytest.mark.skipif(not shutil.which("eslint"), reason="eslint not installed")
def test_eslint_correctness_rules_only():
    code = "function f(a) {\n  return a;\n  console.log(1);\n}\nif (NaN === f(1)) { f(2); }\n"
    found, _, status = static.analyze_with_status("a.js", "javascript", code)
    assert status["eslint"] == "ran"
    rules = {f.rule_id for f in found if f.agent == "Static: eslint"}
    assert rules == {"eslint:no-unreachable", "eslint:use-isnan"}  # no style rules, no top-level unused noise


@pytest.mark.skipif(not shutil.which("go"), reason="Go not installed")
def test_go_vet_and_dependency_skip():
    code = 'package main\nimport "fmt"\nfunc main() { fmt.Printf("%d\\n", "x") }\n'
    found, _, status = static.analyze_with_status("a.go", "go", code)
    assert status["go vet"] == "ran" and any(f.agent == "Static: go vet" and f.line == 3 for f in found)
    _, _, status = static.analyze_with_status("b.go", "go", 'package main\nimport "github.com/x/y"\nfunc main() { y.Z() }\n')
    assert status["go vet"].startswith("skipped")
