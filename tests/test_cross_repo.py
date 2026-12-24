"""Phase 3, feature 2: what a change in one service breaks in another (core/cross_repo.py)."""
import pytest
from test_diff_parser import commit, git, put

import cli
from core import config_file, cross_repo
from core.change_source import from_git
from core.cross_repo import ServiceError, configure
from core.pr_reviewer import review_change

SERVICES = [{"name": "api", "path": "services/api/", "depends_on": ["shared", "database"]}, {"name": "frontend", "path": "services/frontend/", "depends_on": ["api"]},
            {"name": "worker", "path": "services/worker", "depends_on": ["shared"]}, {"name": "shared", "path": "packages/shared/"}, {"name": "database", "path": "services/database/"},
            {"name": "alone", "path": "services/alone/"}]
FILES = {
    "services/api/app.py": 'from fastapi import FastAPI\nfrom shared.money import to_cents\n\napp = FastAPI()\n\n\n@app.get("/users/{user_id}")\ndef user(user_id: int):\n    return {"id": user_id, "name": "x", "email": "y"}\n\n\n'
                           '@app.get("/orders")\ndef orders():\n    return {"items": [to_cents(1.5)]}\n',
    "services/api/store.py": 'def add(db, name):\n    db.execute("INSERT INTO users (id, name) VALUES (?, ?)", (1, name))\n',
    "services/api/docker-compose.yml": "services:\n  api:\n    environment:\n      DATABASE_URL: x\n",
    "services/frontend/src/user.ts": "export async function showUser(id: string) {\n  const res = await fetch(`${API}/users/${id}`);\n  const user = await res.json();\n  return `${user.name} <${user.email}>`;\n}\n",
    "services/frontend/src/orders.ts": "export async function orders() {\n  const res = await fetch('/api/orders');\n  return (await res.json()).items;\n}\n",
    "services/worker/run.py": "from shared.money import to_cents\n\n\ndef pay(amount):\n    return to_cents(amount)\n",
    "services/worker/README.md": "Settings: RATE\n",
    "services/alone/x.py": "from shared.money import to_cents\n\n\ndef f(user):\n    return user['name'], to_cents(2)\n",
    "packages/shared/shared/__init__.py": "", "packages/shared/shared/money.py": "def to_cents(amount):\n    return round(amount * 100)\n",
    "services/database/migrations/0001.sql": "CREATE TABLE users (id INT, name TEXT);\n",
}


@pytest.fixture
def mono(tmp_path):
    git(tmp_path, "init", "-q")
    for name, text in FILES.items():
        put(tmp_path, name, text)
    commit(tmp_path)
    return tmp_path


def run(root, **kw):
    with from_git(str(root)) as cs:
        r = review_change(cs, static_only=True, services=configure("monorepo", SERVICES), **kw)
    return r, [(p, f.line, f.rule_id, f.severity) for p, f in r.findings if f.rule_id.startswith(("crossrepo:", "crossfile:"))]


def edit(root, path, old, new):
    text = (root / path).read_text()
    assert old in text
    put(root, path, text.replace(old, new))


def test_a_key_of_an_answer_that_another_service_reads(mono):
    edit(mono, "services/api/app.py", '"email": "y"', '"mail": "y"')
    r, found = run(mono)
    assert found == [("services/frontend/src/user.ts", 4, "crossrepo:response", "high")]
    f = r.findings[-1][1] if r.findings[-1][1].rule_id.startswith("crossrepo") else next(f for _, f in r.findings if f.rule_id.startswith("crossrepo"))
    assert "`email`" in f.title and "`mail` instead" in f.message and r.gate["blocked"] and any("frontend → api" in x for x in r.impact)


def test_a_route_that_another_service_requests(mono):
    edit(mono, "services/api/app.py", '"/orders"', '"/order-list"')
    _, found = run(mono)
    assert ("services/frontend/src/orders.ts", 2) in {(p, n) for p, n, _, _ in found}


def test_a_shared_function(mono):
    edit(mono, "packages/shared/shared/money.py", "def to_cents(amount):", "def to_cents(amount, currency):")
    _, found = run(mono)
    hit = {p for p, _, _, _ in found}
    assert {"services/api/app.py", "services/worker/run.py"} <= hit
    git(mono, "checkout", "-q", "--", ".")
    edit(mono, "packages/shared/shared/money.py", "def to_cents(amount):", "def to_cents(amount, currency='usd'):")
    assert run(mono)[1] == []                                            # the calls still fit
    git(mono, "checkout", "-q", "--", ".")
    edit(mono, "packages/shared/shared/money.py", "round(amount * 100)", "int(amount * 100)")
    r, found = run(mono)
    assert found == [] and any("logic of `to_cents` in shared changed; it is used by api, worker" in x or "used by alone, api, worker" in x for x in r.impact)


def test_a_required_column_that_an_insert_does_not_fill(mono):
    put(mono, "services/database/migrations/0002.sql", "ALTER TABLE users ADD COLUMN tenant_id INT NOT NULL;\n")
    git(mono, "add", "-A")
    _, found = run(mono)
    assert found == [("services/api/store.py", 2, "crossrepo:column", "high")]
    put(mono, "services/database/migrations/0002.sql", "ALTER TABLE users ADD COLUMN tenant_id INT NOT NULL DEFAULT 1;\n")
    assert run(mono)[1] == []


def test_an_environment_variable_nobody_configured(mono):
    edit(mono, "packages/shared/shared/money.py", "def to_cents(amount):\n    return round(amount * 100)", 'import os\n\nRATE = os.environ["RATE"]\n\n\ndef to_cents(amount):\n    return round(amount * 100 * float(RATE))')
    r, found = run(mono)
    assert found == [("packages/shared/shared/money.py", 3, "crossrepo:environment", "medium")]
    f = next(f for _, f in r.findings if f.rule_id == "crossrepo:environment")
    assert "settings of api" in f.title                                  # worker names it, frontend does not import the module
    edit(mono, "packages/shared/shared/money.py", 'os.environ["RATE"]', 'os.environ.get("RATE", "1")')
    assert run(mono)[1] == []


def test_a_harmless_change_and_services_that_do_not_depend(mono):
    edit(mono, "services/api/app.py", '"email": "y"', '"email": "y", "phone": "z"')
    assert run(mono)[1] == []
    git(mono, "checkout", "-q", "--", ".")
    edit(mono, "services/frontend/src/user.ts", "user.name", "user.title")
    r, found = run(mono)
    assert found == [] and any("No other service depends on it" in x for x in r.impact)


def test_dependencies_through_others_and_from_imports():
    c = configure("monorepo", SERVICES)
    assert cross_repo.dependents(c, ["shared"]) == {"api": ["api", "shared"], "worker": ["worker", "shared"], "frontend": ["frontend", "api", "shared"]}
    assert "alone" in cross_repo.dependents(c, ["shared"], {"alone": {"shared"}})
    loop = configure("monorepo", [{"name": "a1", "path": "a", "depends_on": ["b1"]}, {"name": "b1", "path": "b", "depends_on": ["a1"]}])
    assert cross_repo.dependents(loop, ["a1"]) == {"b1": ["b1", "a1"]}
    assert cross_repo.owner_of(c, "services/api/x.py") == "api" and cross_repo.owner_of(c, "README.md") == ""


@pytest.mark.parametrize(("services", "text"), [
    ([{"name": "a", "path": "../x"}], "inside the repository"), ([{"name": "a", "path": "x"}, {"name": "A", "path": "y"}], "listed twice"), ([{"name": "a", "path": "x", "depends_on": ["b"]}], "not listed"),
    ([{"name": "a"}], "either path"), ([{"name": "a", "path": "x", "repo": "y"}], "either path"), ([{"name": "a", "repo": "file:///etc"}], "https address"), ([{"name": "a", "repo": "--upload-pack=x"}], "https address"),
    ([{"path": "x"}], "needs a name"), ([{"name": "a", "path": "x", "url": "y"}], "unknown url"), ("x", "must be a list")])
def test_mistakes_in_the_configuration(services, text):
    with pytest.raises(ServiceError, match=text):
        configure("monorepo", services)
    with pytest.raises(ServiceError, match="monorepo or multi-repo"):
        configure("galaxy", [])


def test_several_repositories(tmp_path, capsys, monkeypatch):
    api, web = tmp_path / "api", tmp_path / "web"
    for root in (api, web):
        root.mkdir()
        git(root, "init", "-q")
    put(api, "app.py", FILES["services/api/app.py"].replace("from shared.money import to_cents\n", "").replace("to_cents(1.5)", "1"))
    put(api, ".codereview.yml", "cross_repo:\n  type: multi-repo\n  services:\n    - {name: api}\n    - {name: web, repo: ../web, depends_on: [api]}\n    - {name: gone, repo: ../nowhere, depends_on: [api]}\n")
    put(web, "src/user.ts", FILES["services/frontend/src/user.ts"])
    commit(api)
    commit(web)
    edit(api, "app.py", '"email": "y"', '"mail": "y"')
    monkeypatch.chdir(api)
    assert cli.main(["--diff", "--static-only"]) == 1
    out = capsys.readouterr().out
    assert "web: src/user.ts" in out and "`email` is not in the answer" in out and "Service gone was not checked" in out
    assert (api / ".codereview/cross-index/web/endpoints.json").is_file() and ".codereview" not in git(api, "status", "--porcelain")


def test_the_app_reads_only_repositories_of_the_same_owner(monkeypatch):
    from app import github_bot
    from core.change_source import ChangeError
    asked = []
    monkeypatch.setattr("core.cross_repo.fetch", lambda url, cache, token="": asked.append((url, token)) or "/x")
    reach = github_bot._same_owner("acme/api", "tok")
    S = cross_repo.Service
    assert reach(S("b", repo="https://github.com/acme/billing")) == "/x" and asked == [("https://github.com/acme/billing", "tok")]
    for bad in ("https://github.com/other/x", "https://evil.example/acme/x", "https://github.com/acme/../other/x", "../secret", "https://github.com/acme/x/y"):
        with pytest.raises(ChangeError):
            reach(S("b", repo=bad))


def test_config_file():
    c = config_file.parse("cross_repo:\n  type: monorepo\n  services:\n    - name: api\n      path: services/api/\n      depends_on: [shared]\n    - name: shared\n      path: packages/shared/\n")
    assert [s.name for s in c.cross_repo.services] == ["api", "shared"] and config_file.parse("").cross_repo is None
    with pytest.raises(config_file.ConfigError, match="cross_repo: service api depends on"):
        config_file.parse("cross_repo: {services: [{name: api, path: a, depends_on: [b]}]}")
