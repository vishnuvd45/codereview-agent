"""Phase 4, feature 5: Jira and Linear tickets (integrations/, app/tickets.py). Both systems are replaced by servers that check what they get."""
import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import httpx
import pytest

import cli
from app import after_merge, pr_state, tickets
from core import config_file, post_merge, review_store
from core.graph import run_static_review
from integrations import base
from integrations.base import AutoCreate, Integrations, JiraConfig, LinearConfig, TicketError
from integrations.jira import Jira
from integrations.linear import Linear

CODE = "import os\n\n\ndef run(name):\n    os.system('ls ' + name)\n    return eval(name)\n"


@pytest.fixture
def jira(monkeypatch):
    """A Jira of our own on this machine."""
    seen, state = [], SimpleNamespace(status="new", refuse=0, n=0)

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, code, data):
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, dict(self.headers), body))
            if state.refuse:
                return self._answer(state.refuse, {"errorMessages": [], "errors": {"project": "project is required"}})
            state.n += 1
            return self._answer(201, {"id": "1", "key": f"CODE-{state.n}", "self": "x"})

        def do_GET(self):
            seen.append((self.path, dict(self.headers), None))
            self._answer(200, {"key": "CODE-1", "fields": {"status": {"name": "x", "statusCategory": {"key": state.status}}}})

        def log_message(self, *_a):
            pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("JIRA_URL", url)
    monkeypatch.setenv("JIRA_API_TOKEN", "secret")
    monkeypatch.delenv("JIRA_EMAIL", raising=False)
    yield SimpleNamespace(url=url, seen=seen, state=state, config=JiraConfig(url, "CODE"))
    server.shutdown()


def draft(**kw):
    return base.draft_of({"severity": "high", "title": "SQL injection", "path": "a.py", "line": 3, "message": "Bad {code} [x|http://evil] @ann", "code": "x = 1\n{code}\nh1. Hi", **kw}, "https://github.com/a/b/pull/1", "a/b#1", "y = 2")


# ---------------- Jira ----------------

def test_a_jira_ticket(jira, monkeypatch):
    t = Jira(jira.config)
    assert t.create(draft()) == f"{jira.url}/browse/CODE-1"
    path, headers, body = jira.seen[0]
    f = body["fields"]
    assert path == "/rest/api/2/issue" and headers["Authorization"] == "Bearer secret"
    assert (f["project"], f["issuetype"], f["labels"], f["summary"]) == ({"key": "CODE"}, {"name": "Bug"}, ["code-review", "ai-detected"], "[high] SQL injection (a.py)")
    d = f["description"]
    assert d.count("{code}") == 4 and "{ code}" in d and "\\[x\\|http" in d and "pull/1" in d and "a.py:3" in d and "y = 2" in d
    monkeypatch.setenv("JIRA_EMAIL", "me@x.org")
    assert t.closed(f"{jira.url}/browse/CODE-1") is False
    assert base64.b64decode(jira.seen[1][1]["Authorization"].split()[1]) == b"me@x.org:secret" and jira.seen[1][0] == "/rest/api/2/issue/CODE-1?fields=status"
    jira.state.status = "done"
    assert t.closed(f"{jira.url}/browse/CODE-1") is True and t.owns(f"{jira.url}/browse/CODE-1") and not t.owns("https://evil.example/browse/CODE-1")


def test_errors_have_a_message(jira, monkeypatch):
    t = Jira(jira.config)
    for code, words in ((400, "project is required"), (401, "refused the token"), (429, "slow down")):
        jira.state.refuse = code
        with pytest.raises(TicketError, match=words):
            t.create(draft())
    monkeypatch.delenv("JIRA_API_TOKEN")
    with pytest.raises(TicketError, match="set JIRA_API_TOKEN"):
        t.create(draft())


def test_a_settings_file_cannot_send_secrets_anywhere(monkeypatch):
    monkeypatch.setenv("JIRA_API_TOKEN", "secret")
    monkeypatch.delenv("JIRA_URL", raising=False)
    monkeypatch.setattr(httpx, "request", lambda *a, **k: pytest.fail("a request was sent"))
    for url in ("https://evil.example", "https://x.atlassian.net.evil.example", "http://x.atlassian.net", "https://127.0.0.1", "https://x.atlassian.net:8443"):
        with pytest.raises(TicketError, match="does not get a token"):
            Jira(JiraConfig(url, "A")).create(draft())
    assert base.trusted("https://x.atlassian.net/", "JIRA_URL") == "https://x.atlassian.net"
    with pytest.raises(TicketError, match="not the name"):
        base.token("GITHUB_PRIVATE_KEY")
    for bad in ("jira: {url: https://a.atlassian.net, project: A, api_token_env: AWS_SECRET}", "jira: {project: A}", "jira: {url: 'javascript:x', project: A}", "linear: {}", "trello: {}"):
        with pytest.raises(config_file.ConfigError):
            config_file.parse(f"integrations: {{{bad}}}")


# ---------------- Linear ----------------

@pytest.fixture
def linear(monkeypatch):
    seen, state = [], SimpleNamespace(type="started", errors=None, teams=True)

    def request(method, url, **kw):
        q, v = kw["json"]["query"], kw["json"]["variables"]
        seen.append((q, v, kw["headers"]))
        assert (method, url, kw["follow_redirects"]) == ("POST", "https://api.linear.app/graphql", False)
        if state.errors:
            return httpx.Response(200, json={"errors": [{"message": state.errors}]})
        if "teams(" in q:
            nodes = [{"id": "T1", "labels": {"nodes": [{"id": "L1", "name": "Bug"}]}}] if state.teams else []
            return httpx.Response(200, json={"data": {"teams": {"nodes": nodes}}})
        if "issueCreate" in q:
            return httpx.Response(200, json={"data": {"issueCreate": {"success": True, "issue": {"url": "https://linear.app/acme/issue/ENG-7/sql"}}}})
        return httpx.Response(200, json={"data": {"issue": {"state": {"type": state.type}}}})
    monkeypatch.setattr(httpx, "request", request)
    monkeypatch.setenv("LINEAR_API_KEY", "lin")
    return SimpleNamespace(seen=seen, state=state)


def test_a_linear_ticket(linear):
    t = Linear(LinearConfig("Engineering", labels=("bug", "unknown")))
    url = t.create(draft())
    t.create(draft())
    assert url == "https://linear.app/acme/issue/ENG-7/sql" and t.owns(url) and not t.owns("https://linear.app.evil/acme/issue/ENG-7")
    i = linear.seen[1][1]["i"]
    assert (i["teamId"], i["priority"], i["labelIds"]) == ("T1", 2, ["L1"]) and "\\[x|http" in i["description"] and "```\nx = 1" in i["description"]
    assert sum("teams(" in q for q, _, _ in linear.seen) == 1 and linear.seen[0][2]["Authorization"] == "lin"
    assert t.closed(url) is False and linear.seen[-1][1] == {"id": "ENG-7"}
    linear.state.type = "completed"
    assert t.closed(url) is True
    linear.state.errors = "Entity not found"
    with pytest.raises(TicketError, match="Entity not found"):
        t.closed(url)
    linear.state.errors, linear.state.teams = None, False
    with pytest.raises(TicketError, match="no team called"):
        Linear(LinearConfig("Nope")).create(draft())


# ---------------- which findings ----------------

def rows(*outcomes, severity="high"):
    return [{"id": i, "fingerprint": f"f{i}", "path": "a.py", "line": i, "title": f"T{i}", "message": "m", "code": "c", "severity": severity, "outcome": o} for i, o in enumerate(outcomes, 1)]


class Tracker:
    name = "T"

    def __init__(self, fail=()):
        self.made, self.fail, self.asked = [], fail, []

    def create(self, d):
        if len(self.made) in self.fail:
            self.made.append("")
            raise TicketError("x refused the token (HTTP 401)")
        self.made.append(d.title)
        return f"https://t/{len(self.made)}"

    def owns(self, url):
        return url.startswith("https://t/")

    def closed(self, url):
        self.asked.append(url)
        return url.endswith("1")


def test_only_unsolved_findings_get_one_ticket_each():
    t, kept, some = Tracker(), [], rows("as_is", "fixed", "dismissed", "unclear", "resolved")
    m = base.create(t, some, ("high",), lambda r, u: kept.append((r["id"], u)))
    assert kept == [(1, "https://t/1"), (4, "https://t/2")] and len(m.created) == 2
    assert not base.create(t, some, ("high",), lambda *_a: None).created and not base.create(t, rows("as_is"), ("critical",), lambda *_a: None).created
    done, _ = base.solved([t], some)
    assert [r["id"] for r in done] == [1]


def test_a_refused_token_stops_the_run_and_what_was_made_is_kept():
    kept = []
    m = base.create(Tracker(fail=(1,)), rows("as_is", "as_is", "as_is", "as_is"), ("high",), lambda r, u: kept.append(u))
    assert len(kept) == 1 and len(m.failed) == 1 and m.left == 2 and "2 more" in m.text()
    assert base.create(Tracker(), rows(*["as_is"] * 30), ("high",), lambda *_a: None).left == 5


# ---------------- after a merge ----------------

SETTINGS = Integrations(jira=JiraConfig("https://x.atlassian.net", "CODE", auto_create=AutoCreate(True, ("critical", "high"))))


def test_settings_survive_the_database():
    text = "integrations:\n  jira: {url: https://x.atlassian.net, project: CODE, auto_create: {on_merge_unresolved: true, severity: [critical, high]}}\n  linear: {team: Engineering, labels: [bug]}\n"
    i = config_file.parse(text).integrations
    assert i.jira == SETTINGS.jira and i.linear.team == "Engineering" and not i.linear.auto_create.on_merge_unresolved
    assert tickets.from_data(json.loads(json.dumps(tickets.as_data(i)))) == i and tickets.from_data(None) == Integrations()


def seed(repo, number, monkeypatch, tracker, policy=None):
    review = run_static_review("a.py", CODE)
    record = review_store.make([(review, CODE)], label=f"{repo}#{number}", mode="static")
    pr_state.save_review(repo, number, sha="s", record=record, policy=policy if policy is not None else {"threshold": "high", "integrations": tickets.as_data(SETTINGS)}, blocked=True, url=f"https://github.com/{repo}/pull/{number}")
    pr_state.note_findings(repo, number, [pr_state.entry_of(record, p, f) for _, p, f in review_store.findings(record)])
    monkeypatch.setattr(tickets, "trackers", lambda i: [(tracker, i.jira.auto_create)] if i.jira else [])


def test_a_merge_makes_tickets_and_a_closed_ticket_solves_the_finding(monkeypatch):
    t, repo = Tracker(), "acme/tickets"
    seed(repo, 5, monkeypatch, t)
    said = []
    pr = SimpleNamespace(number=5, merge_commit_sha="m", get_issue_comments=lambda: [], create_issue_comment=said.append, get_review_comments=lambda: [])
    gh = SimpleNamespace(full_name=repo, get_contents=lambda path, ref: SimpleNamespace(decoded_content=CODE.encode()) if path == "a.py" else (_ for _ in ()).throw(after_merge.GithubException(404, {}, {})))
    after_merge.merged(gh, pr)
    have = [r for r in pr_state.history(repo, 5) if r["ticket"]]
    assert len(have) == len(t.made) >= 2 and all(r["severity"] in ("critical", "high") and r["outcome"] == "as_is" for r in have)
    assert "([ticket](https://t/1))" in said[0]
    after_merge.merged(gh, pr)
    assert len(t.made) == len(have)                            # GitHub can send the same event twice
    n, problems = tickets.sync(repo)
    assert n == 1 and not problems and [r["outcome"] for r in pr_state.history(repo, 5) if r["ticket"].endswith("/1")] == ["resolved"]
    assert "solved with a ticket" in post_merge.line_of(pr_state.history(repo, 5))
    assert tickets.for_repo(repo, ("critical", "high"))[0].created == [] and tickets.for_repo("no/such", ("high",)) == []


def test_without_the_setting_nothing_is_made(monkeypatch):
    t = Tracker()
    seed("acme/quiet", 1, monkeypatch, t, {"integrations": tickets.as_data(Integrations(jira=JiraConfig("https://x.atlassian.net", "C")))})
    assert tickets.after_merge("acme/quiet", 1, pr_state.review_of("acme/quiet", 1)["policy"], "") == [] and tickets.after_merge("acme/quiet", 1, {}, "") == []
    assert tickets.after_merge("acme/quiet", 1, {"integrations": {"jira": {"url": "bad"}}}, "") == [] and not t.made


def test_tickets_for_a_review_on_the_command_line(jira, tmp_path, capsys):
    (tmp_path / "a.py").write_text(CODE)
    (tmp_path / ".codereview.yml").write_text(f"integrations: {{jira: {{url: '{jira.url}', project: CODE}}}}\n")
    record = review_store.make([(run_static_review("a.py", CODE), CODE)], label="a.py", mode="static", root=str(tmp_path))
    review_store.save(record)
    assert cli.main(["--tickets", record["review_id"]]) == 0
    out = capsys.readouterr().out
    n = len(jira.seen)
    assert f"{jira.url}/browse/CODE-1" in out and n >= 2
    assert cli.main(["--tickets", record["review_id"]]) == 0 and len(jira.seen) == n and "No finding needs a ticket" in capsys.readouterr().out
    (tmp_path / ".codereview.yml").write_text("")
    assert cli.main(["--tickets", record["review_id"]]) == 2 and "no ticket system" in capsys.readouterr().err
    assert cli.main(["--tickets", "nobody/here"]) == 2 and cli.main(["--sync-tickets"]) in (0, 1)
