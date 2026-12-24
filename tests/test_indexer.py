"""Phase 2, feature 6: the codebase index (core/indexer.py)."""
import json
import os
import time

import pytest
from test_diff_parser import commit, git, put

from core import indexer, supervisor
from core.change_source import from_git
from core.pr_reviewer import review_change

FILES = {
    "shop/db.py": 'from sqlalchemy.orm import relationship\n\n\nclass Order(Base):\n    __tablename__ = "orders"\n    id = Column(Integer, primary_key=True)\n'
                  '    user_id = Column(Integer, ForeignKey("users.id"))\n    user = relationship("User")\n',
    "shop/prices.py": 'def total(items: list, tax: float = 0.0) -> float:\n    return sum(items) * (1 + tax)\n\n\ndef old_total(items):\n    return sum(items)\n',
    "shop/service.py": 'from shop.prices import old_total, total\n\n\nclass Cart:\n    def checkout_all(self, items):\n        return total(items)\n\n\ndef invoice(items):\n    return old_total(items)\n',
    "shop/api.py": 'from fastapi import APIRouter\nfrom shop.service import Cart, invoice\n\nrouter = APIRouter(prefix="/shop")\n\n\n@router.get("/invoice/{number}")\n'
                   'def read_invoice(number: int):\n    return invoice([number])\n\n\n@router.post("/pay")\ndef pay(cart: Cart):\n    return cart.checkout_all([1])\n',
    "tests/test_prices.py": "from shop.prices import total\n\n\ndef test_total():\n    assert total([1, 2]) == 3\n",
    ".env": "SECRET=1\n",
}


@pytest.fixture
def repo(tmp_path):
    for name, text in FILES.items():
        put(tmp_path, name, text)
    return tmp_path


def test_what_the_index_knows(repo):
    ix = indexer.refresh(str(repo), indexer.store_of(str(repo)))
    total = ix.function("shop/prices.py::total")
    assert total["returns"] == "float" and [(p["name"], p["type"], p["required"]) for p in total["params"]] == [("items", "list", True), ("tax", "float", False)]
    assert {c["from"] for c in ix.callers("shop/prices.py::total", tests=False)} == {"shop/service.py::Cart.checkout_all"}
    assert ix.tests_of("shop/prices.py::total") == ["tests/test_prices.py::test_total"]
    assert [(e["method"], e["path"], e["handler"]) for e in ix.endpoints] == [("GET", "/shop/invoice/{number}", "read_invoice"), ("POST", "/shop/pay", "pay")]
    assert ix.models == [{"name": "Order", "table": "orders", "line": 4, "columns": ["id", "user_id"], "file": "shop/db.py",
                          "relations": [{"name": "user_id", "to": "users.id"}, {"name": "user", "to": "User"}]}]
    assert ix.importers("shop/prices.py") == ["shop/service.py", "tests/test_prices.py"]
    # a method on an object of unknown type is linked only because one class has it, and is marked
    assert ix.callers("shop/service.py::Cart.checkout_all") == [{"from": "shop/api.py::pay", "to": "shop/service.py::Cart.checkout_all", "possible": True}]
    assert (2, "shop/api.py::pay") in ix.reach("shop/prices.py::total")
    assert ix.tested("shop/prices.py::total") and not ix.tested("shop/service.py::invoice")


def test_files_are_written_and_kept_out_of_git(repo):
    git(repo, "init", "-q")
    indexer.refresh(str(repo), indexer.store_of(str(repo)))
    store = repo / ".codereview" / "index"
    assert {p.name for p in store.iterdir()} == {f"{n}.json" for n in (*indexer.FILES, "manifest")}
    assert json.loads((store / "functions.json").read_text())[0]["file"] == "shop/api.py"
    assert ".env" not in (store / "manifest.json").read_text()
    assert ".codereview" not in git(repo, "status", "--porcelain")


def test_only_changed_files_are_read_again(repo, monkeypatch):
    store = indexer.store_of(str(repo))
    assert indexer.refresh(str(repo), store).stats["parsed"] == 5
    parsed = []
    real = indexer._parsed
    monkeypatch.setattr(indexer, "_parsed", lambda rel, text, sha: parsed.append(rel) or real(rel, text, sha))
    assert indexer.refresh(str(repo), store).stats["parsed"] == 0 and parsed == []
    put(repo, "shop/prices.py", FILES["shop/prices.py"] + "\n\ndef vat(x):\n    return total([x], 0.2)\n")
    (repo / "shop/db.py").unlink()
    ix = indexer.refresh(str(repo), store)
    assert parsed == ["shop/prices.py"] and ix.stats["parsed"] == 1 and ix.stats["removed"] == 1 and ix.models == []
    assert "shop/prices.py::vat" in {c["from"] for c in ix.callers("shop/prices.py::total")}
    os.utime(repo / "shop/api.py", ns=(1, 1))                            # touched, same content
    assert indexer.refresh(str(repo), store).stats["parsed"] == 0
    assert indexer.refresh(str(repo), store, force=True).stats["parsed"] == 4


def test_large_repository_uses_src_and_lib(tmp_path):
    for i in range(1000):
        put(tmp_path, f"src/m{i}.py", f"def f{i}():\n    return g{i}()\n\n\ndef g{i}():\n    return {i}\n")
    put(tmp_path, "tools/x.py", "def x():\n    return 1\n")
    start = time.time()
    ix = indexer.refresh(str(tmp_path), indexer.store_of(str(tmp_path)))
    assert ix.stats["files"] == 1000 and "only src/ and lib/" in ix.note and len(ix.calls) == 1000
    assert time.time() - start < 60
    assert indexer.refresh(str(tmp_path), indexer.store_of(str(tmp_path))).stats["unchanged"] == 1000


@pytest.mark.parametrize(("name", "code", "function", "endpoint"), [
    ("a.ts", "export async function load(id: string, size = 10): Promise<User> {\n  return find(id);\n}\nrouter.get('/users/:id', auth, load);\n",
     ("load", ["id", "size"], "Promise<User>"), ("GET", "/users/:id", "load")),
    ("a.go", 'package a\n\nfunc Load(id string, n int) (string, error) {\n\treturn "", nil\n}\n\nfunc init() {\n\tr.GET("/users", Load)\n}\n',
     ("Load", ["id", "n"], "(string, error)"), ("GET", "/users", "Load")),
    ("A.java", '@RequestMapping("/api")\npublic class A {\n    @GetMapping("/users")\n    public List<User> load(@PathVariable String id, int n) {\n        return repo.find(id);\n    }\n}\n',
     ("load", ["id", "n"], "List<User>"), ("GET", "/api/users", "load")),
])
def test_other_languages(name, code, function, endpoint):
    facts = indexer.facts_of(name, code)
    f = next(f for f in facts["functions"] if f["name"].split(".")[-1] == function[0])
    assert ([p["name"] for p in f["params"]], f["returns"]) == function[1:]
    e = facts["endpoints"][0]
    assert (e["method"], e["path"], e["handler"].split(".")[-1]) == endpoint


def test_effect_of_a_change(repo):
    git(repo, "init", "-q")
    commit(repo, "one")
    put(repo, "shop/prices.py", FILES["shop/prices.py"].replace("(1 + tax)", "(1 + tax / 100)") + "\n\ndef discount(x):\n    y = x * 0.9\n    return y\n")
    put(repo, "shop/service.py", FILES["shop/service.py"].replace("old_total(items)", "total(items)").replace("import old_total, total", "import total"))
    put(repo, "shop/api.py", FILES["shop/api.py"].replace('"/pay"', '"/payments"').replace("number: int", "number: int, tenant: str"))
    with from_git(str(repo)) as cs:
        r = review_change(cs, static_only=True, index_store=str(indexer.store_of(str(repo))))
    found = {f.rule_id: (p, f) for p, f in r.findings if f.rule_id.startswith("crossfile:")}
    assert found["crossfile:unused-now"][0] == "shop/prices.py" and "old_total" in found["crossfile:unused-now"][1].title
    assert "POST /shop/pay is gone" in found["crossfile:endpoint-removed"][1].title and "/shop/payments" in found["crossfile:endpoint-removed"][1].message
    assert "requires `tenant`" in found["crossfile:endpoint-required"][1].title
    text = "\n".join(r.impact)
    assert "`total` (shop/prices.py) is called from 2 other place(s)" in text and "`discount`" in text and "No test reaches 1 new" in text


def test_a_harmless_change_reports_nothing(repo):
    git(repo, "init", "-q")
    commit(repo, "one")
    put(repo, "shop/api.py", FILES["shop/api.py"].replace("number: int", "number: int, tenant: str = ''").replace("def pay", "async def pay"))
    with from_git(str(repo)) as cs:
        r = review_change(cs, static_only=True)
    assert not [f for _, f in r.findings if f.rule_id.startswith("crossfile:")]


def test_planner_is_told_the_place_of_a_file(repo):
    ix = indexer.refresh(str(repo))
    place = indexer.brief(ix, "shop/api.py")
    assert "GET /shop/invoice/{number} -> read_invoice" in place
    assert "Used by 2 file(s)" in indexer.brief(ix, "shop/prices.py")
    plain = "def shout(name):\n    return name.upper()\n"
    assert "security" not in supervisor.plan(plain, "python").agents
    assert "security" in supervisor.plan(plain, "python", "standard", place).agents


def test_command_line_builds_the_index(repo, capsys):
    import cli
    assert cli.main(["--index", "--repo", str(repo)]) == 0
    assert "5 files" in capsys.readouterr().out and (repo / ".codereview/index/calls.json").is_file()
