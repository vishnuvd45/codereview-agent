"""GitLab merge requests and the one comment of `--pr URL --comment`. The hosts are stubs; git runs against a folder on this machine."""
import base64

import httpx
import pytest
from test_diff_parser import commit, git, put

import cli
from core import change_source
from core.change_source import ChangeError

URL = "https://gitlab.example.com/group/sub/shop/-/merge_requests/12"
TOKEN = "glpat-secret-123456"


class Host:
    """Answers the few GitLab and GitHub requests that are used, and keeps the comments."""

    def __init__(self, folder):
        self.start = git(folder, "rev-parse", "main").strip()
        self.head = git(folder, "rev-parse", "feature").strip()
        self.folder, self.notes, self.calls = folder, [{"id": 1, "body": "hello", "system": False}], []

    def __call__(self, method, url, headers=None, timeout=None, json=None):
        self.calls.append((method, url, headers, json))
        path = url.split("?")[0]
        if method == "GET" and path.endswith(("/notes", "/comments")):
            return self.reply(self.notes)
        if method == "POST":
            self.notes.append({"id": len(self.notes) + 1, "body": json["body"]})
            return self.reply({})
        if method in ("PUT", "PATCH"):
            next(n for n in self.notes if str(n["id"]) == path.rsplit("/", 1)[-1])["body"] = json["body"]
            return self.reply({})
        if path.endswith("/merge_requests/12"):
            return self.reply({"title": "Add search", "description": "Finds users by name.", "web_url": URL, "sha": self.head,
                               "diff_refs": {"head_sha": self.head, "base_sha": self.start}})
        return self.reply({"http_url_to_repo": self.folder.as_uri()})

    @staticmethod
    def reply(body, status=200):
        return httpx.Response(status, json=body)


@pytest.fixture
def host(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "uploadpack.allowAnySHA1InWant", "true")
    put(tmp_path, "app.py", "x = 1\n")
    commit(tmp_path)
    git(tmp_path, "checkout", "-qb", "feature")
    put(tmp_path, "app.py", 'x = 1\n\n\ndef search(db, name):\n    return db.execute(f"SELECT * FROM users WHERE name = \'{name}\'")\n')
    commit(tmp_path)
    h = Host(tmp_path)
    monkeypatch.setattr(httpx, "request", h)
    monkeypatch.setenv("GITLAB_TOKEN", TOKEN)
    return h


def test_a_merge_request_is_read_like_a_pull_request(host):
    with change_source.from_pull_request(URL) as cs:
        assert (cs.label, cs.title, cs.description) == ("group/sub/shop!12", "Add search", "Finds users by name.")
        assert [c.path for c in cs.files] == ["app.py"] and "def search" in cs.read("app.py")
    assert host.calls[0][1] == "https://gitlab.example.com/api/v4/projects/group%2Fsub%2Fshop/merge_requests/12"
    assert host.calls[0][2] == {"PRIVATE-TOKEN": TOKEN}
    env = change_source._auth_env("gitlab.example.com", TOKEN, "oauth2")
    assert base64.b64decode(env["GIT_CONFIG_VALUE_0"].split()[-1]).decode() == f"oauth2:{TOKEN}"


def test_the_result_becomes_one_comment(host, capsys):
    assert cli.main(["--pr", URL, "--static-only", "--comment"]) == 1
    assert cli.main(["--pr", URL, "--static-only", "--comment"]) == 1
    err = capsys.readouterr().err
    assert "comment created" in err and "comment updated" in err and len(host.notes) == 2 and host.notes[0]["body"] == "hello"
    body = host.notes[1]["body"]
    assert "SQL injection risk" in body and "adds `search`" in body and "| Tests | ⚠️ failed |" in body and TOKEN not in body


def test_nothing_is_posted_without_being_asked(host, monkeypatch, capsys):
    cli.main(["--pr", URL, "--static-only"])
    assert {c[0] for c in host.calls} == {"GET"}
    assert cli.main(["app.py", "--comment"]) == 2 and "--pr" in capsys.readouterr().err
    monkeypatch.delenv("GITLAB_TOKEN")
    assert cli.main(["--pr", URL, "--static-only", "--comment"]) == 2 and "GITLAB_TOKEN" in capsys.readouterr().err


def test_a_github_comment(host, monkeypatch):
    from app.host_comment import upsert
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_x")
    assert upsert("https://github.com/o/r/pull/7", "<!-- codereview-agent -->\nA") == "created"
    assert upsert("https://github.com/o/r/pull/7", "<!-- codereview-agent -->\nB") == "updated"
    assert [c[1] for c in host.calls if c[0] != "GET"] == ["https://api.github.com/repos/o/r/issues/7/comments", "https://api.github.com/repos/o/r/issues/comments/2"]
    assert host.notes[1]["body"].endswith("B")


@pytest.mark.parametrize("status, text", [(404, "not found"), (401, "GITLAB_TOKEN"), (500, "HTTP 500")])
def test_errors_are_explained_without_the_token(monkeypatch, status, text):
    monkeypatch.setattr(httpx, "request", lambda *a, **k: httpx.Response(status, json={}))
    with pytest.raises(ChangeError, match=text) as e:
        change_source.from_merge_request(URL, TOKEN)
    assert TOKEN not in str(e.value)


def test_addresses():
    assert change_source.gitlab_api("gitlab.com/a/b/-/merge_requests/3/diffs") == ("https://gitlab.com/api/v4/projects/a%2Fb", "a/b", 3)
    for bad in ("https://gitlab.com/a/-/merge_requests/3", "https://gitlab.com/a/b/-/issues/3", "https://gitlab.com/a/b/merge_requests/x"):
        with pytest.raises(ChangeError):
            change_source.gitlab_api(bad)
