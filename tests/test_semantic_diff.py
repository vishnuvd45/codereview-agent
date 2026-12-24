"""Phase 3, feature 1: what a change does to the logic (core/semantic_diff.py)."""
import ast

import pytest
from test_diff_parser import commit, git, put

from core import semantic_diff, treesitter
from core.change_source import from_git
from core.pr_reviewer import review_change

PY = '''"""Orders."""
import json
import os

LIMIT = 10


def total(orders, tax=0.0):
    """Sum of the open orders."""
    result = 0
    for order in orders:
        if order.open:
            result += order.price
    return result * (1 + tax)


class Store:
    size = 1

    def load(self, path):
        try:
            with open(path) as f:
                return json.load(f)
        except OSError:
            return None
'''

SAME = {
    "layout": PY.replace("result * (1 + tax)", "result*(\n        1 + tax\n    )").replace("def total(orders, tax=0.0):", "def total(\n    orders,\n    tax=0.0,\n):"),
    "comments": PY.replace("    result = 0\n", "    # start at nothing\n    result = 0  # cents\n").replace('"""Sum of the open orders."""', '"""What is still to be paid."""'),
    "imports": PY.replace("import json\nimport os\n", "import os\nimport json\n"),
    "local names": PY.replace("result", "amount").replace("for order in orders", "for o in orders").replace("order.open", "o.open").replace("order.price", "o.price"),
    "order of functions": PY.replace(PY[PY.index("def total"):PY.index("class Store")], "") + "\n\n" + PY[PY.index("def total"):PY.index("\n\nclass Store")] + "\n",
    "quotes": PY.replace("import json", "import json"),
}
LOGIC = {
    "parameter": (PY.replace("tax=0.0", "tax=0.0, discount=0"), "signature", "`discount` added"),
    "required": (PY.replace("tax=0.0", "tax"), "signature", "`tax` is required now"),
    "removed parameter": (PY.replace(", tax=0.0", "").replace(" * (1 + tax)", ""), "signature", "`tax` removed"),
    "order of parameters": (PY.replace("(self, path)", "(self, path, mode)").replace("PATH", ""), "signature", "`mode` added (required)"),
    "return type": (PY.replace("tax=0.0):", "tax=0.0) -> float:"), "signature", "returns float"),
    "branch": (PY.replace("    return result * ", "    if not result:\n        return 0\n    return result * "), "control", "1 if branch added"),
    "early return": (PY.replace("    return result * ", "    if not result:\n        return 0\n    return result * "), "control", "1 return added"),
    "condition": (PY.replace("if order.open", "if order.closed"), "control", "from `order.open` to `order.closed`"),
    "except type": (PY.replace("except OSError", "except Exception"), "errors", "catches `Exception` instead of `OSError`"),
    "try removed": (PY.replace("        try:\n            with open(path) as f:\n                return json.load(f)\n        except OSError:\n            return None\n",
                               "        with open(path) as f:\n            return json.load(f)\n"), "errors", "1 try block removed"),
    "state": (PY.replace("                return json.load(f)", "                self.last = path\n                return json.load(f)"), "state", "writes `self.last` now"),
    "global": (PY.replace("    result = 0\n", "    global LIMIT\n    LIMIT = 5\n    result = 0\n"), "state", "global LIMIT"),
    "constant": (PY.replace("LIMIT = 10", "LIMIT = 11"), "logic", ""),
    "renamed global": (PY.replace("LIMIT", "MAX"), "logic", ""),
    "call": (PY.replace("json.load(f)", "json.loads(f.read())"), "calls", "json.loads"),
    "rename of a function": (PY.replace("def total", "def summed"), "signature", "renamed from `total`"),
    "order of statements": (PY.replace("LIMIT = 10\n", "LIMIT = 10\nos.umask(1)\n"), "logic", "new: os.umask(1)"),
    "directive": (PY.replace("import os\n", "import os  # noqa: F401\n"), "", ""),
}


@pytest.mark.parametrize("name", SAME)
def test_the_same_program(name):
    assert ast.parse(SAME[name]) and semantic_diff.analyze("a.py", PY, SAME[name]).kind == "cosmetic"


@pytest.mark.parametrize("name", LOGIC)
def test_another_program(name):
    new, kind, text = LOGIC[name]
    assert new != PY
    r = semantic_diff.analyze("a.py", PY, new)
    assert r.kind == "semantic"
    if kind:
        assert any(e.kind == kind and text in e.text for e in r.events), r.events


def test_a_local_that_takes_the_name_of_a_global_is_logic():
    old = "def f(xs):\n    n = 1\n    return len(xs) + n\n"
    assert semantic_diff.analyze("a.py", old, old.replace("n = 1", "len = 1").replace("+ n", "+ len")).kind == "semantic"
    assert semantic_diff.analyze("a.py", "def f(a, b):\n    x = a\n    y = b\n    return x - y\n", "def f(a, b):\n    x = b\n    y = a\n    return x - y\n").kind == "semantic"


def test_api_surface():
    old = "@app.get('/a')\ndef a():\n    return {'id': 1, 'name': 'x'}\n"
    r = semantic_diff.analyze("a.py", old, old.replace("'name': 'x'", "'title': 'x'") + "\n\n@app.post('/b')\ndef b():\n    return {}\n")
    texts = [e.text for e in r.events if e.kind == "api"]
    assert "new endpoint POST /b" in texts and "returned data without `name` and with `title`" in texts
    assert "endpoint GET /a is gone" in [e.text for e in semantic_diff.analyze("a.py", old, old.replace("'/a'", "'/c'")).events]


TS = """import { a } from './a';
import { b } from './b';

export async function load(id: string): Promise<User> {
  const found = await db.find(id);
  // nothing there
  if (!found) {
    return null;
  }
  return { id: found.id, name: found.name };
}

router.get('/users/:id', load);
"""
GO = 'package a\n\nimport "fmt"\n\nfunc Load(id string) (string, error) {\n\tuser, err := find(id)\n\tif err != nil {\n\t\treturn "", err\n\t}\n\treturn user, nil\n}\n'
JAVA = 'class A {\n    int load(int id) {\n        int found = repo.find(id);\n        if (found < 0) {\n            throw new IllegalStateException("none");\n        }\n        return found;\n    }\n}\n'

needs_grammars = pytest.mark.skipif(not treesitter.available()["typescript"], reason="tree-sitter grammars are not installed")


@needs_grammars
@pytest.mark.parametrize(("path", "old", "new"), [
    ("a.ts", TS, TS.replace("'", '"').replace("const found = await db.find(id);", "const found =\n    await db.find(\n      id,\n    )")),
    ("a.ts", TS, TS.replace("found", "user").replace("  // nothing there\n", "")),
    ("a.ts", TS, TS.replace("import { a } from './a';\nimport { b } from './b';", "import { b } from './b';\nimport { a } from './a';")),
    ("a.go", GO, GO.replace("\t", "    ").replace("user", "u")), ("A.java", JAVA, JAVA.replace("    ", "  ").replace("found", "row")),
    ("a.jsx", "const A = (p) => <b>hi {p.x}</b>;\n", "const A = p =>\n  <b>\n    hi {p.x}\n  </b>;\n")])
def test_the_same_program_in_other_languages(path, old, new):
    assert old != new
    r = semantic_diff.analyze(path, old, new)
    assert r.parsed and r.kind == "cosmetic", r.events


@needs_grammars
@pytest.mark.parametrize(("path", "old", "new", "text"), [
    ("a.ts", TS, TS.replace("id: string)", "id: string, full = false)"), "parameter `full` added"),
    ("a.ts", TS, TS.replace("Promise<User>", "Promise<User | null>"), "returns Promise<User | null> instead of Promise<User>"),
    ("a.ts", TS, TS.replace("name: found.name", "title: found.name"), "returned data without `name` and with `title`"),
    ("a.ts", TS, TS.replace("await db", "db"), ""), ("a.ts", TS, TS.replace("/users/:id", "/user/:id"), "endpoint GET /users/:id is gone"),
    ("a.ts", TS, TS.replace("    return null;", "    throw new Error('none');"), "1 throw added"),
    ("a.ts", TS, TS.replace("return null;", "return\n null;"), ""), ("a.ts", TS, TS.replace("export async", "async"), ""),
    ("a.jsx", "const A = p => <b>hi {p.x}</b>;\n", "const A = p => <b>hi{p.x}</b>;\n", ""), ("a.go", GO, GO.replace("err != nil", "err == nil"), "condition changed"), ("a.go", GO, GO.replace('return "", err', 'return "", nil'), ""),
    ("A.java", JAVA, JAVA.replace("found < 0", "found <= 0"), "condition changed"), ("A.java", JAVA, JAVA.replace("int load(int id)", "int load(long id)"), "type of `id` changed")])
def test_another_program_in_other_languages(path, old, new, text):
    assert old != new
    r = semantic_diff.analyze(path, old, new)
    assert r.kind == "semantic" and any(text in e.text for e in r.events), r.events


def test_without_a_parser_only_white_space_is_cosmetic(monkeypatch):
    monkeypatch.setenv("REPO_INDEX_TREE_SITTER", "false")
    assert semantic_diff.analyze("a.ts", TS, TS.replace("  ", "    ")).kind == "cosmetic"
    assert semantic_diff.analyze("a.ts", TS, TS.replace("found", "user")).kind == "semantic"           # not known, so it is read
    assert semantic_diff.analyze("a.rb", "a\n  b\n", "a\nb\n").kind == "cosmetic" and semantic_diff.analyze("a.py", "if a:\n  b", "if a:\n b(").kind == "semantic"


def test_hunks_are_tagged_and_cosmetic_files_skip_the_agents(tmp_path):
    git(tmp_path, "init", "-q")
    risky = "import os\n\n\ndef run(cmd):\n    os.system('ls ' + cmd)\n"
    put(tmp_path, "layout.py", risky)
    put(tmp_path, "logic.py", PY)
    commit(tmp_path)
    put(tmp_path, "layout.py", risky.replace("'ls ' + cmd", "\n        'ls ' + cmd\n    "))
    put(tmp_path, "logic.py", PY.replace("import json\nimport os\n", "import os\nimport json\n").replace("order.price", "order.price * 2"))
    asked = []

    def one(job, emit):
        from core.pr_reviewer import review_here
        asked.append((job.path, job.static_only, job.change.logic, job.change.block))
        return review_here(job.model_copy(update={"static_only": True}), emit)
    with from_git(str(tmp_path)) as cs:
        r = review_change(cs, review_file=one)
        kinds = {c.path: [h.kind for h in c.hunks] for c in cs.files}
    assert kinds == {"layout.py": ["cosmetic"], "logic.py": ["cosmetic", "semantic"]}
    files = {f.path: f for f in r.files}
    assert files["layout.py"].change_kind == "cosmetic" and files["logic.py"].change_kind == "mixed"
    told = {p: (static, logic, block) for p, static, logic, block in asked}
    assert [a[0] for a in asked][0] == "logic.py" and told["layout.py"][0] is True and told["logic.py"][0] is False
    assert "total" in told["logic.py"][1] and "only layout, comments or names changed here" in told["logic.py"][2]
    assert files["layout.py"].review.findings == [] and files["layout.py"].outside >= 1 and not r.gate["blocked"]      # the shell call was there before
    assert any("AI agents did not read them: layout.py" in n for n in r.notes)


def test_a_reformatted_line_next_to_a_new_problem_is_still_reviewed(tmp_path):
    git(tmp_path, "init", "-q")
    put(tmp_path, "a.py", "import os\n\n\ndef run(cmd):\n    return cmd\n")
    commit(tmp_path)
    put(tmp_path, "a.py", "import os\n\n\ndef run(  cmd  ):\n    os.system('ls ' + cmd)\n    return cmd\n")
    with from_git(str(tmp_path)) as cs:
        assert review_change(cs, static_only=True).gate["blocked"]
