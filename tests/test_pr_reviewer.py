"""Reviews of a whole change: git sources, cross-file checks, scope, batches, and the command line."""
import json
import os
import subprocess

import httpx
import pytest
from conftest import FakeLLM
from test_diff_parser import commit, git, put

import cli
import core.graph as graph
from core import change_source, cross_file
from core.change_source import ChangeError, from_diff_text, from_git
from core.diff_parser import parse_diff
from core.models import Finding, RawFinding, Review
from core.pr_reviewer import review_change

USERS = '''import sqlite3


def get_user(db, user_id):
    """Return one user row."""
    return db.execute("SELECT id, name FROM users WHERE id = ?", (user_id,)).fetchone()


def transfer(db, src, dst, amount):
    """Move money. The amount must be positive."""
    if amount <= 0:
        raise ValueError("amount must be positive")
    db.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (amount, src))
    db.commit()


class Store:
    def __init__(self, path):
        self.path = path

    def load(self, key):
        return self.path, key

    def twice(self, key):
        return self.load(key), self.load(key)
'''
API = '''from fastapi import FastAPI

from app.users import Store, get_user, transfer

app = FastAPI()


@app.get("/users/{user_id}")
def read_user(user_id: int):
    return get_user(None, user_id)


@app.post("/transfers")
def pay(src: int, dst: int, amount: int):
    transfer(None, src, dst, amount)
    return Store("x")
'''


@pytest.fixture
def shop(tmp_path):
    """A small repository with one commit."""
    git(tmp_path, "init", "-q", "-b", "main")
    put(tmp_path, "app/__init__.py", "")
    put(tmp_path, "app/users.py", USERS)
    put(tmp_path, "app/api.py", API)
    put(tmp_path, "app/report.py", "from app import users\n\n\ndef show(db, ids):\n    return [users.get_user(db, i) for i in ids]\n\n\n"
                                   "def refund(db, *a):\n    users.transfer(db, *a)\n")
    put(tmp_path, "app/models.py", 'class User(Base):\n    __tablename__ = "users"\n    id = Column(Integer)\n')
    put(tmp_path, "tests/test_api.py", 'def test_user(client):\n    assert client.get("/users/1").status_code == 200\n')
    put(tmp_path, "requirements.txt", "fastapi\npyyaml>=6\n")
    commit(tmp_path)
    return tmp_path


def rules_of(result):
    return {(p, f.rule_id.split(":")[1], f.line) for p, f in result.findings if f.agent == cross_file.AGENT}


def static(repo, ref="HEAD", **kw):
    with from_git(str(repo), ref) as cs:
        return review_change(cs, static_only=True, **kw)


# ---------------- cross-file checks ----------------

def test_renamed_function_is_found_in_changed_and_untouched_files(shop):
    put(shop, "app/users.py", USERS.replace("get_user", "fetch_user"))
    r = static(shop)
    assert {("app/api.py", "removed-name", 3), ("app/report.py", "removed-name", 5)} <= rules_of(r)
    f = next(f for p, f in r.findings if p == "app/report.py")
    assert f.status == "confirmed" and "renamed it to `fetch_user`" in f.message and f.related == ["app/users.py:4"]
    assert "- def get_user" in f.diff and "+ def fetch_user" in f.diff and f.fix.strip() == "return [users.fetch_user(db, i) for i in ids]"
    assert [a.filename for a in r.affected] == ["app/api.py", "app/report.py"] and r.gate["blocked"]


def test_changed_signature_reports_only_calls_that_really_break(shop):
    put(shop, "app/users.py", USERS.replace("dst, amount):", "dst, amount, currency):").replace("def load(self, key)", "def load(self, key, *, fresh)")
        .replace("def __init__(self, path)", 'def __init__(self, path, mode="r")'))
    r = static(shop)
    found = rules_of(r)
    assert ("app/api.py", "signature", 15) in found                       # misses `currency`
    assert ("app/users.py", "signature", 25) in found                     # self.load(key) in the same file
    assert not any(p == "app/report.py" for p, _, _ in found)             # *a may hold the value: unknown, so nothing is said
    assert not any(line == 16 for p, _, line in found if p == "app/api.py")   # Store("x") still fits: the new parameter has a default


def test_no_finding_when_the_caller_was_updated_or_a_default_exists(shop):
    put(shop, "app/users.py", USERS.replace("get_user", "fetch_user").replace("dst, amount):", 'dst, amount, currency="EUR"):')
        + "\n\nget_user = fetch_user\n")
    assert rules_of(static(shop)) == set()
    put(shop, "app/users.py", USERS.replace("get_user", "fetch_user"))
    put(shop, "app/api.py", API.replace("get_user", "fetch_user"))
    put(shop, "app/report.py", "from app import users\n\n\ndef show(db, ids):\n    return [users.fetch_user(db, i) for i in ids]\n")
    assert rules_of(static(shop)) == set()


def test_deleted_and_moved_modules(shop):
    put(shop, "app/jobs.py", "from app.report import show\nfrom . import report\ntry:\n    import app.report\nexcept ImportError:\n    pass\n")
    commit(shop)
    (shop / "app/report.py").rename(shop / "app/reports.py")
    git(shop, "add", "-A")
    r = static(shop)
    assert {("app/jobs.py", "removed-module", 1), ("app/jobs.py", "removed-module", 2)} == rules_of(r)
    assert "moved the file to app/reports.py" in r.affected[0].findings[0].message
    assert next(f for f in r.files if f.path == "app/reports.py").skipped == "renamed without changes"


def test_undeclared_package(shop):
    put(shop, "app/users.py", "import json\nimport yaml\nimport stripe\nfrom app import models\ntry:\n    import orjson\nexcept ImportError:\n    orjson = None\n" + USERS)
    put(shop, "app/bill.py", "import stripe\n")
    git(shop, "add", "-A")
    r = static(shop)
    found = [f for _, f in r.findings if f.rule_id == "crossfile:undeclared-package"]
    assert len(found) == 1 and "`stripe`" in found[0].title and "requirements.txt" in found[0].message    # yaml is pyyaml
    assert len([x for x in found[0].related if ".py:" in x]) == 1                                         # the second file is listed there


def test_undeclared_npm_package(tmp_path):
    git(tmp_path, "init", "-q")
    put(tmp_path, "package.json", json.dumps({"name": "web", "dependencies": {"react": "1", "@scope/ui": "1"}}))
    put(tmp_path, "src/a.js", "import React from 'react';\n")
    put(tmp_path, "src/util.js", "export function oldName() {}\nexport const kept = 1;\n")
    put(tmp_path, "src/b.js", "import { oldName, kept } from './util';\noldName();\n")
    commit(tmp_path)
    put(tmp_path, "src/a.js", "import React from 'react';\nimport fs from 'fs';\nimport { x } from '@scope/ui/button';\nimport _ from 'lodash';\n"
                              "import y from './util';\nimport z from '@/z';\n")
    put(tmp_path, "src/util.js", "export function newName() {}\nexport const kept = 1;\n")
    r = static(tmp_path)
    assert rules_of(r) == {("src/a.js", "undeclared-package", 4), ("src/b.js", "removed-export", 1)}


def test_route_and_migration(shop):
    put(shop, "app/api.py", API.replace('"/users/{user_id}"', '"/members/{user_id}"'))
    put(shop, "migrations/versions/2.py", 'from alembic import op\nimport sqlalchemy as sa\n\n\ndef upgrade():\n'
        '    op.add_column("users", sa.Column("phone", sa.String()))\n    op.add_column("other", sa.Column("x", sa.String()))\n')
    git(shop, "add", "-A")
    found = rules_of(static(shop))
    assert ("tests/test_api.py", "removed-route", 2) in found and ("app/models.py", "missing-column", 1) in found
    put(shop, "app/models.py", 'class User(Base):\n    __tablename__ = "users"\n    id = Column(Integer)\n    phone = Column(String)\n')
    put(shop, "app/old.py", '@router.get("/users/{id}")\ndef old(id):\n    return id\n')       # another module serves the route now
    git(shop, "add", "-A")
    assert not {x for x in rules_of(static(shop)) if x[1] in ("removed-route", "missing-column")}


def test_conflict_marker_is_a_verified_finding(shop):
    put(shop, "app/report.py", "<<<<<<< HEAD\na = 1\n=======\na = 2\n>>>>>>> side\n")
    r = static(shop)
    assert ("app/report.py", "conflict-marker", 1) in rules_of(r) and r.gate["blocked"]


@pytest.mark.parametrize("old, new", [
    ("def f(a): pass\n", "from x import *\n"),                            # star import: f may still exist
    ("def f(a): pass\n", "def __getattr__(n): pass\n"),
    ("def f(a): pass\n", "__getattr__ = make()\n"),
    ("def f(a): pass\n", "if X:\n    def f(a): pass\nelse:\n    f = None\n"),
    ("def f(a): pass\n", "@decorated\ndef f(a, b): pass\n"),              # the decorator may supply b
    ("def f(a): pass\n", "def f(:\n"),                                    # does not parse: ruff reports that
])
def test_undecidable_cases_say_nothing(tmp_path, old, new):
    git(tmp_path, "init", "-q")
    put(tmp_path, "m.py", old)
    put(tmp_path, "use.py", "from m import f\nf(1)\n")
    commit(tmp_path)
    put(tmp_path, "m.py", new)
    assert rules_of(static(tmp_path)) == set()


# ---------------- which files, which findings ----------------

def test_scope_ignore_file_and_reasons(shop):
    put(shop, "app/users.py", USERS.replace("    db.commit()\n", "    db.commit()\n    unused = 1\n"))
    put(shop, "app/gen.py", "# Code generated by x. DO NOT EDIT.\nimport os\n")
    put(shop, "package-lock.json", "{}\n")
    put(shop, "docs/readme.md", "hi\n")
    put(shop, "secrets.py", "KEY = 'x'\n")
    put(shop, "local/x.py", "import os\n")
    put(shop, ".codereviewignore", "local/\n")
    git(shop, "add", "-A")
    r = static(shop)
    why = {f.path: f.skipped for f in r.files}
    assert why["app/users.py"] == "" and why["app/gen.py"] == "generated file" and "package-lock.json" in why["package-lock.json"]
    assert why["docs/readme.md"] == "not source code" and "secrets" in why["secrets.py"] and why["local/x.py"] == "ignored (local/)"
    users = next(f for f in r.files if f.path == "app/users.py")
    assert users.outside >= 1 and all(f.line in (14, 15) or f.line <= 15 <= f.end_line for f in users.review.findings)
    assert static(shop, scope="file").files[r.files.index(users)].outside == 0


def test_a_change_cannot_hide_files_from_its_own_review(shop):
    put(shop, ".codereviewignore", "nothing/\n")
    commit(shop)
    put(shop, ".codereviewignore", "app/\n")
    put(shop, "app/users.py", USERS.replace("get_user", "fetch_user"))
    r = static(shop)
    assert next(f for f in r.files if f.path == "app/users.py").review is not None


def test_removed_check_brings_the_whole_function_into_scope(shop):
    put(shop, "app/users.py", USERS.replace('    if amount <= 0:\n        raise ValueError("amount must be positive")\n', ""))
    r = static(shop)
    f = next(f for p, f in r.findings if p == "app/users.py" and "never validated" in f.title)
    assert "-     if amount <= 0:" in f.diff


def test_agents_get_the_diff_and_what_other_files_changed(shop, monkeypatch, fake):
    monkeypatch.setattr(graph, "get_client", lambda r, *a: FakeLLM(r, delay=0))
    put(shop, "app/users.py", USERS.replace("get_user", "fetch_user"))
    put(shop, "app/api.py", API.replace("return get_user(None, user_id)", "return get_user(None, int(user_id))"))
    events = []
    with from_git(str(shop)) as cs:
        r = review_change(cs, emit=events.append)
    assert not [f for f in r.files if f.error]
    prompts = [p for role, _, p in FakeLLM.calls if role == "bug"]
    api = next(p for p in prompts if "File: app/api.py" in p)
    assert "The change under review" in api and "return get_user(None, int(user_id))" in api and "- app/users.py: get_user renamed to fetch_user" in api
    done = [e for e in events if e["type"] == "file" and e["status"] == "done"]
    assert [e["done"] for e in done] == [1, 2] and all(e.get("file") for e in events if e["type"] == "node")


def test_single_file_prompts_are_unchanged():
    from core import prompts
    a = prompts.specialist_prompt("bug", "a.py", "python", "x = 1\n", None, None)
    assert a == prompts.specialist_prompt("bug", "a.py", "python", "x = 1\n", None, None, None) and "change under review" not in a


def test_large_change_runs_in_batches_and_says_what_got_no_agents(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    put(tmp_path, "README", "x")
    commit(tmp_path)
    for i in range(24):
        put(tmp_path, f"m{i:02}.py", f"def f{i}(x: int) -> int:\n    return x + {i}\n")
    put(tmp_path, "z_risky.py", 'def q(db, n):\n    return db.execute(f"SELECT * FROM t WHERE n = {n}")\n')
    git(tmp_path, "add", "-A")
    monkeypatch.setenv("PR_BATCH_SIZE", "10")
    monkeypatch.setenv("PR_PARALLEL_FILES", "3")
    jobs, events = [], []

    def run(job, emit):
        jobs.append(job)
        if job.path == "m03.py":
            raise RuntimeError("model went away")
        return Review(filename=job.path, language="python", risk="low", summary="ok")
    with from_git(str(tmp_path)) as cs:
        r = review_change(cs, emit=events.append, review_file=run, max_files=5)
    assert len(jobs) == 25 and sum(not j.static_only for j in jobs) == 5
    assert "z_risky.py" in {j.path for j in jobs if not j.static_only}                 # the risky file is among the first
    assert any("20 of 25 files got the static tools" in n for n in r.notes)
    assert [e["msg"] for e in events if e.get("tag") == "batch"][0].startswith("batch 1 of 3: 10 files, 3 at a time")
    assert next(f for f in r.files if f.path == "m03.py").error == "model went away" and sum(f.review is not None for f in r.files) == 24


# ---------------- unproven claims about other files ----------------

def F(title, message, line=1, quote="", agent="Bug hunter"):
    return Finding(agent=agent, line=line, end_line=line, severity="medium", title=title, message=message, quote=quote)


def test_claims_about_other_files_are_settled(shop):
    put(shop, "app/users.py", USERS.replace("get_user", "fetch_user"))
    put(shop, "app/api.py", API + "\n# x\n")
    claims = {
        "app/users.py": [F("Renaming breaks callers", "Callers of `get_user` will fail", 4, "def fetch_user"),
                         F("Missing guard", "x may be None", 2, "x = 1")],
        "app/api.py": [F("transfer is undefined", "`transfer` is not defined in this file", 15), F("Missing guard", "x may be None", 5, "x  =  1")]}

    def run(job, emit):
        return Review(filename=job.path, language="python", risk="medium", summary="", findings=claims[job.path])
    with from_git(str(shop)) as cs:
        r = review_change(cs, review_file=run, scope="file")
    users, api = (next(f.review for f in r.files if f.path == p) for p in ("app/users.py", "app/api.py"))
    assert [f.title for f in users.findings if f.agent == "Bug hunter"] == ["Missing guard"] or \
           [f.title for f in api.findings if f.agent == "Bug hunter"] == ["Missing guard"]
    everything = [f for _, f in r.findings if f.agent == "Bug hunter"]
    assert len(everything) == 1 and len(everything[0].related) == 1                    # one finding, the other place listed
    reasons = " | ".join(x.reason for x in users.removed + api.removed)
    assert "the cross-file check reports it with proof" in reasons and "imported from app/users.py" in reasons


# ---------------- sources ----------------

def test_git_sources_staged_range_and_errors(shop, tmp_path_factory):
    put(shop, "app/users.py", USERS + "\nA = 1\n")
    git(shop, "add", "-A")
    put(shop, "app/users.py", USERS + "\nA = 1\nB = 2\n")
    put(shop, "app/new.py", "x = 1\n")
    with from_git(str(shop), staged=True) as cs:
        assert cs.read("app/users.py").endswith("A = 1\n") and cs.before("app/users.py") == USERS and cs.temp
        temp = cs.temp
    assert not os.path.exists(temp)                                                    # nothing is left behind
    with from_git(str(shop / "app")) as cs:                                            # from a sub-folder, like git
        assert cs.read("app/users.py").endswith("B = 2\n") and "app/new.py" in cs.notes[0]
    commit(shop, "two")
    put(shop, "app/users.py", "changed on disk\n")
    with from_git(str(shop), "HEAD~1..HEAD") as cs:
        assert cs.read("app/users.py").endswith("B = 2\n") and {c.path for c in cs.files} == {"app/users.py", "app/new.py"}
    for bad in ("nope", "--output=x", "HEAD~99", "a b"):
        with pytest.raises(ChangeError):
            from_git(str(shop), bad)
    with pytest.raises(ChangeError, match="not inside a git repository"):
        from_git(str(tmp_path_factory.mktemp("plain")))


def test_first_commit_of_a_repository(tmp_path):
    git(tmp_path, "init", "-q")
    put(tmp_path, "a.py", "x = 1\n")
    git(tmp_path, "add", "-A")
    with from_git(str(tmp_path), staged=True) as cs:
        assert [c.status for c in cs.files] == ["added"]


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need extra rights on Windows")
def test_links_and_paths_outside_the_repository_are_not_read(tmp_path):
    (tmp_path / "secret.txt").write_text("TOKEN")
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "a.py").symlink_to(tmp_path / "secret.txt")
    assert change_source.safe_read(str(repo), "a.py") is None and change_source.safe_read(str(repo), "../secret.txt") is None


def test_diff_text_with_and_without_the_files(shop):
    put(shop, "app/users.py", USERS.replace("get_user", "fetch_user"))
    text = subprocess.run(["git", "diff"], cwd=shop, capture_output=True, text=True).stdout
    with from_diff_text(text, str(shop)) as cs:
        r = review_change(cs, static_only=True)
        assert cs.before("app/users.py") == USERS and ("app/report.py", "removed-name", 5) in rules_of(r)
    git(shop, "checkout", "-q", "--", ".")                                             # the folder no longer fits the diff
    seen = []

    def run(job, emit):
        seen.append(job)
        return Review(filename=job.path, language="python", risk="low", summary="")
    with from_diff_text(text, str(shop)) as cs:
        r = review_change(cs, review_file=run)
    assert seen[0].partial and seen[0].code.split("\n")[3] == "def fetch_user(db, user_id):" and any("only the part shown" in n for n in r.notes)
    with pytest.raises(ChangeError, match="not a unified diff"):
        from_diff_text("hello")


class Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def test_pull_request_url_is_fetched_with_git_and_never_shows_the_token(shop, monkeypatch, tmp_path_factory):
    base = git(shop, "rev-parse", "HEAD").strip()
    git(shop, "checkout", "-qb", "feature")
    put(shop, "app/users.py", USERS.replace("get_user", "fetch_user"))
    commit(shop, "rename")
    head = git(shop, "rev-parse", "HEAD").strip()
    git(shop, "checkout", "-q", "main")
    put(shop, "app/later.py", "x = 1\n")                      # moved on: must not show up as part of the pull request
    commit(shop, "later")
    now = git(shop, "rev-parse", "HEAD").strip()
    git(shop, "config", "uploadpack.allowAnySHA1InWant", "true")
    asked = []

    def get(url, headers=None, **kw):
        asked.append((url, headers))
        if "/compare/" in url:
            return Resp(200, {"merge_base_commit": {"sha": base}})
        return Resp(200, {"base": {"sha": now, "repo": {"clone_url": shop.as_uri()}}, "head": {"sha": head}, "title": "Rename", "html_url": "u"})
    monkeypatch.setattr(change_source.httpx, "get", get)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_value")
    with change_source.from_pull_request("https://github.com/o/r/pull/7/files") as cs:
        assert [c.path for c in cs.files] == ["app/users.py"] and cs.label == "o/r#7" and cs.title == "Rename"
        r = review_change(cs, static_only=True)
    assert ("app/api.py", "removed-name", 3) in rules_of(r)
    assert asked[0][0] == "https://api.github.com/repos/o/r/pulls/7" and asked[0][1]["Authorization"] == "Bearer ghp_secret_value"
    assert "ghp_secret_value" not in r.model_dump_json()
    monkeypatch.setattr(change_source.httpx, "get", lambda *a, **k: Resp(200, {
        "base": {"sha": now, "repo": {"clone_url": "file:///does/not/exist"}}, "head": {"sha": head}}))
    with pytest.raises(ChangeError) as e:
        change_source.from_pull_request("https://github.com/o/r/pull/7")
    assert "ghp_secret_value" not in str(e.value)


@pytest.mark.parametrize("status, text", [(404, "not found"), (403, "refused"), (500, "HTTP 500")])
def test_github_errors_are_explained(monkeypatch, status, text):
    monkeypatch.setattr(change_source.httpx, "get", lambda *a, **k: Resp(status))
    with pytest.raises(ChangeError, match=text):
        change_source.from_pull_request("https://github.com/o/r/pull/7", token="")

    def down(*a, **k):
        raise httpx.ConnectError("no route")
    monkeypatch.setattr(change_source.httpx, "get", down)
    with pytest.raises(ChangeError, match="cannot reach GitHub"):
        change_source.from_pull_request("https://github.com/o/r/pull/7", token="")
    with pytest.raises(ChangeError, match="not a pull request address"):
        change_source.from_pull_request("https://github.com/o/r/issues/7")


# ---------------- command line ----------------

def test_cli_diff_staged_json_and_paths(shop, capsys):
    put(shop, "app/users.py", USERS.replace("get_user", "fetch_user"))
    assert cli.main(["--diff", "--repo", str(shop), "--static-only"]) == 1
    text = capsys.readouterr().out
    assert "Broken by this change in files it does not touch" in text and "app/report.py" in text and "- def get_user" in text
    assert cli.main(["--diff", "--staged", "--repo", str(shop), "--static-only"]) == 0
    assert "No changes" in capsys.readouterr().out
    git(shop, "add", "-A")
    assert cli.main(["--staged", "--repo", str(shop), "--static-only", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["files"][0]["path"] == "app/users.py" and data["gate"]["blocked"] and len(data["affected"]) == 2
    assert cli.main(["--diff", "--repo", str(shop), "--static-only", "tests"]) == 0           # nothing changed below tests/
    capsys.readouterr()
    out = shop / "r.sarif"
    assert cli.main(["--diff", "--repo", str(shop), "--static-only", "--report", "sarif", "--output", str(out)]) == 1
    assert "app/report.py" in out.read_text()


def test_cli_change_errors(tmp_path, capsys):
    assert cli.main([]) == 2 and cli.main(["--diff", "--repo", str(tmp_path)]) == 2
    assert cli.main(["--pr", "https://example.com/x"]) == 2 and cli.main(["--pr", "x", "--diff"]) == 2
    err = capsys.readouterr().err
    assert "not inside a git repository" in err and "not a pull request address" in err


# ---------------- with a real model ----------------

def _ollama():
    url = os.getenv("E2E_OLLAMA_URL", "")
    try:
        return url if url and httpx.get(url + "/api/tags", timeout=2).status_code == 200 else ""
    except httpx.HTTPError:
        return ""


@pytest.mark.skipif(not _ollama(), reason="needs a running Ollama: set E2E_OLLAMA_URL=http://localhost:11434")
def test_end_to_end_with_ollama(shop):
    """The whole path with real models, in a process of its own so it uses real settings: E2E_OLLAMA_URL=... pytest -k ollama"""
    put(shop, "app/users.py", USERS.replace("get_user", "fetch_user"))
    env = {**os.environ, "OLLAMA_BASE_URL": _ollama(), "LLM_PROVIDER": "ollama"}
    p = subprocess.run([os.sys.executable, "cli.py", "--diff", "--repo", str(shop), "--mode", "fast", "--json"], capture_output=True, text=True,
                       encoding="utf-8", env=env, timeout=1200, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    data = json.loads(p.stdout)
    review = data["files"][0]["review"]
    assert p.returncode == 1 and review["tokens"] > 0 and not review["errors"]
    assert {a["filename"] for a in data["affected"]} == {"app/api.py", "app/report.py"}


def test_raw_finding_schema_did_not_grow():
    """New fields of Finding must not reach the models' answer schema."""
    assert "diff" not in RawFinding.model_fields and "related" not in RawFinding.model_fields
    assert parse_diff("diff --git a/x b/x\n")[0].path == "x"
