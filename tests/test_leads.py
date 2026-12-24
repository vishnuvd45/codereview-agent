"""Questions for the agents (core/leads.py) and the false alarms of the static tools that framework code used to cause."""
import shutil

import pytest

from core import leads, prompts, static
from core.graph import _answered_yes
from core.models import FunctionCheck, RawFinding, SpecialistResult

API = '''from fastapi import APIRouter, Depends

router = APIRouter()


@router.get("/files/{file_id}")
def read_file(file_id: int, db=Depends(get_db), user=Depends(current_user)):
    record = db.get(File, file_id)
    return record


@router.delete("/files/{file_id}")
def delete_file(file_id: int, db=Depends(get_db), admin=Depends(require_admin)):
    db.delete(db.get(File, file_id))


@router.get("/mine")
def my_files(db=Depends(get_db), user=Depends(current_user)):
    return db.query(File).filter(File.owner_id == user.id).all()
'''


def keys(code: str, language: str = "python") -> set[tuple[int, str]]:
    return {(q.line, q.key) for q in leads.find(code, language)}


def test_entry_points_show_which_checks_each_one_has():
    table = leads.entry_points(API)
    assert "read_file: guards: get_db, current_user; checks in the body: none" in table
    assert "delete_file: guards: get_db, require_admin" in table and "my_files" in table and "owner_id == user" in table
    assert leads.entry_points("def f():\n    return 1\n") == ""


def test_a_record_loaded_by_id_gets_a_question_about_its_owner():
    found = [q for q in leads.find(API, "python") if q.key == "owner" and q.line == 8]
    assert found and "belongs to the caller" in found[0].question and found[0].role == "security"


@pytest.mark.parametrize("code, language, want", [
    ("class C:\n    def add(self, x):\n        with self._lock:\n            self._n[x] = 1\n\n    def drop(self, x):\n        self._n.pop(x)\n", "python", (7, "lock")),
    ("function A() {\n  useEffect(() => {\n    window.addEventListener('x', f);\n  });\n}\n", "javascript", (3, "listener")),
    ("async def send(m):\n    await post(m)\n\n\nasync def run(m):\n    send(m)\n", "python", (6, "await")),
    ("def check(sig, body):\n    return digest(body) == signature\n", "python", (2, "compare")),
    ("def f(url):\n    return requests.get(url)\n", "python", (2, "ssrf")),
    ("operations = [\n    migrations.RemoveField(model_name='a', name='b'),\n]\n", "python", (2, "migration")),
    ("func (s *S) A() {\n\ts.mu.Lock()\n\ts.rates[k] = v\n\ts.mu.Unlock()\n}\n\nfunc (s *S) B() int {\n\treturn s.rates[k]\n}\n", "go", (8, "lock")),
])
def test_constructs_that_often_go_wrong_get_a_question(code, language, want):
    assert want in keys(code, language)


def test_questions_come_first_and_only_for_files_that_have_them():
    asked = leads.for_role(leads.find(API, "python"), "security")
    text = prompts.specialist_prompt("security", "a.py", "python", API, None, None, leads=asked, entries=leads.entry_points(API))
    assert f"Q1 to Q{len(asked)}" in text and text.index("Entry points") < text.index("Q1. Line") < text.index("Step 1")
    plain = prompts.specialist_prompt("security", "a.py", "python", "x = 1\n", None, None)
    assert "Q1" not in plain and "ONE FUNCTION AT A TIME, in order" in plain
    for word in ("access control", "cross-site scripting", "SSRF", "mass assignment"):
        assert word in plain
    assert "LOOK ONLY" not in plain.upper()


def test_the_number_of_questions_is_limited():
    code = "".join(f"def f{i}(url):\n    requests.get(url)\n    redirect(url)\n\n" for i in range(60))
    assert len(leads.for_role(leads.find(code, "python"), "security")) <= leads.MAX_PER_PROMPT


def test_a_question_answered_with_problem_becomes_a_finding_once():
    asked = [q for q in leads.find(API, "python") if q.key == "owner" and q.line == 8]
    row = FunctionCheck(function="Q1", promise="only the owner", verdict="problem", why="line 8: any signed-in user can read any file by its id")
    out = _answered_yes(asked, SpecialistResult(checks=[row], findings=[]), API)
    assert [(f.line, f.quote) for f in out] == [(8, "record = db.get(File, file_id)")]
    told = RawFinding(quote="", line=9, end_line=9, severity="high", title="No owner check", message="m")
    assert not _answered_yes(asked, SpecialistResult(checks=[row], findings=[told]), API)
    vague = row.model_copy(update={"why": "maybe"})
    assert not _answered_yes(asked, SpecialistResult(checks=[vague], findings=[]), API)


# ---------------- false alarms of the tools ----------------

def rules(code: str, name: str = "a.py", language: str = "python") -> set[str]:
    return {f.rule_id for f in static.analyze(name, language, code)[0]}


@pytest.mark.skipif(not shutil.which("ruff"), reason="ruff not installed")
def test_fastapi_parameters_are_no_mistake():
    assert "ruff:B008" not in rules(API) and "ruff:B008" in rules("def f(x=g()):\n    return x\n")


@pytest.mark.skipif(not shutil.which("tsc"), reason="TypeScript compiler not installed")
def test_decorators_are_valid_typescript():
    code = "import { Controller, Get } from '@nestjs/common';\n@Controller('a')\nexport class A {\n  @Get()\n  list(): number { return 1; }\n}\n"
    assert not {r for r in rules(code, "a.ts", "typescript") if r.startswith("tsc")}


def test_sql_with_constants_and_bound_values_is_no_injection():
    js = "const COLS = 'id, name';\nexport const get = (db, id) => db.query(`SELECT ${COLS} FROM t WHERE id = $1`, [id]);\n"
    assert not {r for r in rules(js, "a.js", "javascript") if "sql" in r}
    assert {r for r in rules(js.replace("$1", "${id}"), "a.js", "javascript") if "sql" in r}
    py = 'COLS = "id, name"\n\n\ndef get(db, x):\n    return db.execute(f"SELECT {COLS} FROM t WHERE id = ?", (x,))\n'
    assert not {r for r in rules(py) if "sql" in r or "B608" in r}
    assert {r for r in rules(py.replace("= ?", "= {x}")) if "sql" in r or "B608" in r}
    lookup = 'ORDER = {"new": "created DESC"}\n\n\ndef get(db, key):\n    sort = ORDER[key]\n    return db.execute(f"SELECT id FROM t ORDER BY {sort}")\n'
    assert "bandit:B608" not in rules(lookup)
    assert "bandit:B608" in rules(lookup.replace("ORDER[key]", "key")) or not shutil.which("bandit")


def test_nested_loops_are_reported_only_when_they_search():
    grid = "def f(rows):\n    for row in rows:\n        for cell in row:\n            print(cell)\n"
    search = "def f(a, b):\n    for x in a:\n        for y in b:\n            if x.id == y.id:\n                print(x)\n"
    name = "rules:quadratic-time-nested-loops-over-collections"
    assert name not in rules(grid) and name in rules(search)


def test_entries_of_a_fixed_table_and_imported_constants_are_fixed_text():
    py = ('SETS = {"a": Dataset("t", {"new": "id DESC"})}\n\n\ndef get(db, spec, x):\n    d = SETS[spec.name]\n'
          '    return db.execute(f"SELECT id FROM {d.table} WHERE id = ? ORDER BY {d.sorts[spec.sort]}", (x,))\n')
    assert "bandit:B608" not in rules(py) and ("bandit:B608" in rules(py.replace("SETS[spec.name]", "spec")) or not shutil.which("bandit"))
    ts = "import { COLS } from './db';\nexport const find = (db: any, q: string) => db.query(\n  `SELECT ${COLS} FROM t WHERE body ILIKE $1`,\n  [`%${q}%`],\n);\n"
    assert not {r for r in rules(ts, "a.ts", "typescript") if "sql" in r}
    assert {r for r in rules(ts.replace("$1", "'%${q}%'"), "a.ts", "typescript") if "sql" in r}


@pytest.mark.skipif(not shutil.which("go"), reason="Go not installed")
def test_a_go_file_that_needs_its_package_is_not_reported():
    assert not {r for r in rules("package a\n\ntype B struct {\n\tk Key\n}\n", "a.go", "go") if "govet" in r}
