"""Feature 4: the five tools with valid and invalid input, both protocol generations, stdio and HTTP; and writing fixes."""
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_diff_parser import commit, git, put

from core import apply_fixes
from core.models import Finding, Fix, FixEdit, Review
from mcp_server import tools
from mcp_server.http import create_app
from mcp_server.server import MODERN, Server, serve_stdio

ROOT = Path(__file__).resolve().parent.parent
BAD = "import os\n\n\ndef run(cmd):\n    os.system('ls ' + cmd)\n\n\ndef top(xs, n):\n    return xs[:n - 1]\n"
META = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}


def fix(finding, line, end, text, status="verified", edits=None):
    return Fix(id="FX-" + finding, finding_id=finding, finding_title="t", line=line, end_line=end, original="", replacement=text, diff="d",
               status=status, edits=edits or [])


@pytest.fixture
def project(tmp_path):
    git(tmp_path, "init", "-q")
    put(tmp_path, "app/a.py", BAD)
    put(tmp_path, ".env", "TOKEN=x\n")
    commit(tmp_path)
    return tmp_path


@pytest.fixture
def server(project):
    return Server(str(project))


def rpc(server, method, params=None, id_=1, **kw):
    return server.handle({"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}, **kw)


def call(server, name, **arguments):
    r = rpc(server, "tools/call", {"name": name, "arguments": arguments})["result"]
    return r["content"][0]["text"] if r["isError"] else r["structuredContent"]


def stub_review(monkeypatch, fixes, findings=("CR-1", "CR-2")):
    """A review with given fixes, as if the pipeline had made it."""
    def run(name, code, **kw):
        assert kw["options"].mode == "standard" and kw["repo_dir"]
        return Review(filename=name, language="python", risk="high", summary="", fixes=fixes, findings=[
            Finding(agent="a", line=5, end_line=5, severity="high", title="t", message="m", status="confirmed", id=i) for i in findings])
    monkeypatch.setattr(tools, "run_review", run)


# ---------------- tools ----------------

def test_review_file_and_get_findings(server):
    r = call(server, "review_file", path="app/a.py", mode="static")
    assert r["blocked"] and r["counts"]["verified"] >= 1 and r["findings"][0]["path"] == "app/a.py" and r["cost_usd"] == 0
    assert r["findings"][0]["verified"] is True and r["findings"][0]["evidence"]
    again = call(server, "get_findings", review_id=r["review_id"])
    assert again["findings"] == r["findings"] and again["applied"] == []


@pytest.mark.parametrize("name, arguments, says", [
    ("review_file", {"path": "missing.py"}, "file not found"), ("review_file", {"path": "../x.py"}, "outside"),
    ("review_file", {"path": "/etc/passwd"}, "outside"), ("review_file", {"path": ".env"}, "secrets"), ("review_file", {}, "missing argument: path"),
    ("review_file", {"path": "app/a.py", "mode": "turbo"}, "mode must be one of"), ("review_file", {"path": 5}, "path must be a string"),
    ("review_file", {"path": "app/a.py", "x": "1"}, "unknown argument: x"), ("review_diff", {"diff_text": "hello"}, "not a unified diff"),
    ("review_pr", {"pr_url": "https://example.com"}, "not a pull request address"), ("get_findings", {"review_id": "../../x"}, "review_id must be"),
    ("get_findings", {"review_id": "0123456789ab"}, "no review with the id"), ("apply_fix", {"review_id": "0123456789ab", "finding_id": "x"}, "no review")])
def test_invalid_input_is_a_tool_error_not_a_crash(server, name, arguments, says):
    assert says in call(server, name, **arguments)


def test_review_diff_sees_other_files(server, project):
    put(project, "app/b.py", "from app.a import run\n")
    commit(project)
    put(project, "app/a.py", BAD.replace("def run(", "def execute("))
    text = subprocess.run(["git", "diff"], cwd=project, capture_output=True, text=True).stdout
    r = call(server, "review_diff", diff_text=text, mode="static")
    assert any(f["path"] == "app/b.py" and "renamed" in f["title"] and "- def run(cmd):" in f["change"] for f in r["findings"])


def test_review_pr_uses_the_change_reviewer(server, project, monkeypatch):
    head = git(project, "rev-parse", "HEAD").strip()
    put(project, "app/a.py", BAD + "\n\ndef more():\n    os.system('x' + input())\n")
    commit(project)

    def source(url):
        return tools.change_source.from_git(str(project), f"{head}..HEAD")
    monkeypatch.setattr(tools.change_source, "from_pull_request", source)
    r = call(server, "review_pr", pr_url="https://github.com/o/r/pull/1", mode="static")
    assert r["blocked"] and all(f["line"] > 9 for f in r["findings"])
    assert "remote pull request" in call(server, "apply_fix", review_id=r["review_id"], finding_id=r["findings"][0]["finding_id"]) or \
           "no fix" in call(server, "apply_fix", review_id=r["review_id"], finding_id=r["findings"][0]["finding_id"])


def test_apply_fix_writes_only_verified_fixes_of_the_reviewed_text(server, project, monkeypatch):
    stub_review(monkeypatch, [fix("CR-1", 5, 5, "    subprocess.run(['ls', cmd])", edits=[
        FixEdit(line=1, end_line=1, replacement="import os\nimport subprocess"), FixEdit(line=5, end_line=5, replacement="    subprocess.run(['ls', cmd])")]),
        fix("CR-2", 9, 9, "    return xs[:n]"), fix("CR-3", 9, 9, "    return 0", status="unverified")], ("CR-1", "CR-2", "CR-3", "CR-4"))
    r = call(server, "review_file", path="app/a.py")
    assert r["findings"][0]["fix"]["status"] == "verified" and r["findings"][2]["fix"].get("diff") == ""
    rid = r["review_id"]
    assert "not verified" in call(server, "apply_fix", review_id=rid, finding_id="CR-3")
    assert "no fix for this finding" in call(server, "apply_fix", review_id=rid, finding_id="CR-4")
    assert "has no finding" in call(server, "apply_fix", review_id=rid, finding_id="nope")
    assert (project / "app/a.py").read_text() == BAD
    one = call(server, "apply_fix", review_id=rid, finding_id="CR-1")
    assert one["applied"] and "+    subprocess.run" in one["diff"] and Path(one["backup"]).read_text() == BAD
    assert "already applied" in call(server, "apply_fix", review_id=rid, finding_id="CR-1")
    call(server, "apply_fix", review_id=rid, finding_id="CR-2")             # its line moved by one: still right
    text = (project / "app/a.py").read_text()
    assert text == BAD.replace("import os\n", "import os\nimport subprocess\n").replace("os.system('ls ' + cmd)", "subprocess.run(['ls', cmd])").replace("n - 1", "n")
    assert call(server, "get_findings", review_id=rid)["applied"] == ["CR-1", "CR-2"]


def test_apply_fix_refuses_a_changed_file_and_read_only_servers(server, project, monkeypatch):
    stub_review(monkeypatch, [fix("CR-1", 9, 9, "    return xs[:n]")])
    rid = call(server, "review_file", path="app/a.py")["review_id"]
    assert "does not write files" in call(Server(str(project), may_write=False), "apply_fix", review_id=rid, finding_id="CR-1")
    put(project, "app/a.py", "# new\n" + BAD)
    assert "changed after the review" in call(server, "apply_fix", review_id=rid, finding_id="CR-1")


# ---------------- writing fixes ----------------

def test_write_keeps_line_ends_and_refuses_clashes(tmp_path):
    p = tmp_path / "a.py"
    p.write_bytes(b"a = 1\r\nb = 2\r\nc = 3")                                # CRLF, no newline at the end
    out = apply_fixes.write(str(p), "a = 1\nb = 2\nc = 3\n", [fix("1", 2, 2, "b = 20"), fix("2", 2, 3, "x = 0"), fix("3", 3, 3, "c = 30"),
                                                             fix("4", 1, 1, "z", status="failed")])
    assert p.read_bytes() == b"a = 1\r\nb = 20\r\nc = 30" and out.fixes == ["1", "3"]
    assert "same lines" in out.skipped["2"] and "not verified" in out.skipped["4"]


def test_write_keeps_the_file_when_the_result_does_not_parse(tmp_path):
    p = tmp_path / "a.py"
    p.write_text("def f():\n    return 1\n")
    with pytest.raises(apply_fixes.ApplyError, match="do not work together"):
        apply_fixes.write(str(p), p.read_text(), [fix("1", 2, 2, "return (")])
    assert p.read_text() == "def f():\n    return 1\n" and [x.name for x in tmp_path.iterdir()] == ["a.py"]


def test_insertions_and_deletions():
    code = "import os\nx = 1\ny = 2\n"
    a = fix("1", 1, 1, "", edits=[FixEdit(line=2, end_line=1, replacement="import re")])
    b = fix("2", 1, 1, "", edits=[FixEdit(line=2, end_line=1, replacement="import json"), FixEdit(line=3, end_line=3, replacement="")])
    assert apply_fixes.choose([a, b])[0] == [a, b]
    out = apply_fixes.patched(code, [a, b])
    assert sorted(out.split("\n")[1:3]) == ["import json", "import re"] and "y = 2" not in out and out.endswith("x = 1\n")


# ---------------- protocol ----------------

def test_older_clients_start_with_initialize(server):
    r = rpc(server, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})["result"]
    assert r["protocolVersion"] == "2025-06-18" and r["serverInfo"]["name"] == "codereview-agent" and "resultType" not in r
    assert rpc(server, "initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == "2025-11-25"
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None and rpc(server, "ping")["result"] == {}


def test_current_clients_send_metadata_with_every_request(server):
    d = rpc(server, "server/discover", {"_meta": META})["result"]
    assert MODERN in d["supportedVersions"] and d["resultType"] == "complete" and d["ttlMs"] and d["cacheScope"] == "public"
    assert d["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "codereview-agent"
    listed = rpc(server, "tools/list", {"_meta": META})["result"]
    assert [t["name"] for t in listed["tools"]] == ["review_file", "review_diff", "review_pr", "get_findings", "apply_fix", "chat", "chat_finding", "rate_finding"]
    e = rpc(server, "tools/list", {"_meta": {**META, "io.modelcontextprotocol/protocolVersion": "1900-01-01"}})["error"]
    assert e["code"] == -32022 and e["data"]["requested"] == "1900-01-01" and MODERN in e["data"]["supported"]
    assert rpc(server, "tools/list", {"_meta": {"io.modelcontextprotocol/protocolVersion": MODERN}})["error"]["code"] == -32602


def test_protocol_errors(server):
    assert rpc(server, "nope")["error"]["code"] == -32601
    assert rpc(server, "tools/call", {"name": "rm_rf"})["error"] == {"code": -32602, "message": "Unknown tool: rm_rf"}
    assert rpc(server, "tools/call", {"name": "review_file", "arguments": [1]})["error"]["code"] == -32602
    assert server.handle([1])["error"]["code"] == -32600 and server.handle({"jsonrpc": "1.0", "id": 3, "method": "ping"})["id"] == 3
    assert server.handle({"jsonrpc": "2.0", "id": 1, "result": {}}) is None


def test_only_the_writing_tool_is_marked_as_one(server):
    specs = {t["name"]: t for t in rpc(server, "tools/list")["result"]["tools"]}
    assert [n for n, t in specs.items() if not t["annotations"]["readOnlyHint"]] == ["apply_fix", "chat", "chat_finding", "rate_finding"]
    assert all(t["inputSchema"]["additionalProperties"] is False for t in specs.values())
    manifest = json.loads((ROOT / "mcp.json").read_text())
    assert manifest["tools"] == list(specs) and manifest["mcpServers"]["codereview-agent"]["args"] == ["-P", "-m", "mcp_server"]


def slow_tool(monkeypatch, seen):
    def run(name, code, cancelled=None, emit=None, **kw):
        emit({"type": "node", "node": "bug", "status": "start"})
        end = time.time() + 10
        while not cancelled() and time.time() < end:
            time.sleep(0.01)
        seen.append(cancelled())
        return Review(filename=name, language="python", risk="low", summary="")
    monkeypatch.setattr(tools, "run_review", run)


def test_stdio_answers_ping_during_a_review_and_cancels_it(server, monkeypatch):
    seen: list = []
    slow_tool(monkeypatch, seen)
    r, w = os.pipe()
    out = io.BytesIO()
    t = threading.Thread(target=serve_stdio, args=(server, os.fdopen(r, "rb"), out))
    t.start()

    def send(m):
        os.write(w, (m if isinstance(m, bytes) else json.dumps(m).encode()) + b"\n")

    def lines():
        return [json.loads(x) for x in out.getvalue().splitlines()]

    def until(check):
        end = time.time() + 10
        while not check() and time.time() < end:
            time.sleep(0.01)
        assert check()
    send({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "review_file", "arguments": {"path": "app/a.py"}, "_meta": {"progressToken": "p"}}})
    until(lambda: any(m.get("method") == "notifications/progress" for m in lines()))
    send(b"{broken")
    send(b"")
    send({"jsonrpc": "2.0", "id": 8, "method": "ping"})
    until(lambda: any(m.get("id") == 8 for m in lines()))
    send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7}})
    until(lambda: seen == [True])
    os.close(w)
    t.join(10)
    got = lines()
    assert not t.is_alive() and not any(m.get("id") == 7 for m in got) and any(m.get("error", {}).get("code") == -32700 for m in got)
    assert [m["params"]["message"] for m in got if m.get("method")] == ["bug start"]


def test_runs_from_a_project_with_its_own_app_package_and_leaves_nothing_there(project):
    """`python -m` puts the project first on the import path: neither its packages nor its modules may be loaded."""
    put(project, "app/__init__.py", "raise SystemExit('project code was run')\n")
    put(project, "argparse.py", "raise SystemExit('project code was run')\n")
    before = sorted(p.name for p in project.iterdir())
    messages = [{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "review_file", "arguments": {"path": "app/a.py", "mode": "static"}}}]
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}
    p = subprocess.Popen([sys.executable, "-m", "mcp_server"], cwd=project, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p.stdin.write(b"".join(json.dumps(m).encode() + b"\n" for m in messages))
    p.stdin.flush()
    answer = json.loads(p.stdout.readline())
    p.stdin.close()
    p.wait(30)
    assert answer["result"]["structuredContent"]["reviewed"] == "app/a.py", p.stderr.read()[-500:]
    assert sorted(x.name for x in project.iterdir()) == before


# ---------------- HTTP ----------------

def modern(method, name=None, version=MODERN, **params):
    headers = {"MCP-Protocol-Version": version, "Mcp-Method": method, "Accept": "application/json, text/event-stream", **({"Mcp-Name": name} if name else {})}
    return {"json": {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, **({"name": name} if name else {}), "_meta": META}}, "headers": headers}


def test_http_current_protocol(server):
    c = TestClient(create_app(server))
    assert c.post("/mcp", **modern("server/discover")).json()["result"]["resultType"] == "complete"
    r = c.post("/mcp", **modern("tools/call", "review_file", arguments={"path": "app/a.py", "mode": "static"}))
    assert r.headers["content-type"].startswith("text/event-stream")
    assert json.loads(r.text.split("data: ")[-1])["result"]["structuredContent"]["blocked"] is True
    assert c.post("/mcp", **modern("nope")).status_code == 404
    bad = modern("tools/call", "review_file", arguments={})
    bad["headers"]["Mcp-Name"] = "apply_fix"
    r = c.post("/mcp", **bad)
    assert r.status_code == 400 and r.json()["error"]["code"] == -32020
    bad = modern("ping")
    bad["json"]["params"]["_meta"] = {**META, "io.modelcontextprotocol/protocolVersion": "2020-01-01"}
    bad["headers"]["MCP-Protocol-Version"] = "2020-01-01"
    r = c.post("/mcp", **bad)
    assert r.status_code == 400 and r.json()["error"]["code"] == -32022
    assert c.get("/mcp").status_code == 405 and c.delete("/mcp").status_code == 405


def test_http_older_protocol_and_bad_requests(server):
    c = TestClient(create_app(server))
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
    assert r.json()["result"]["protocolVersion"] == "2025-03-26"
    assert c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    assert c.post("/mcp", content=b"{x").status_code == 400 and c.post("/mcp", json=[]).status_code == 400
    assert c.post("/messages?session_id=x", json={}).status_code == 404


def test_http_origin_and_key(server):
    c = TestClient(create_app(server, api_key="k1", allowed_origins=("https://ok.example",)))
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    key = {"Authorization": "Bearer k1"}
    assert c.post("/mcp", json=ping).status_code == 401 and c.get("/sse").status_code == 401
    assert c.post("/mcp", json=ping, headers=key).status_code == 200
    assert c.post("/mcp", json=ping, headers={**key, "Origin": "https://evil.example"}).status_code == 403
    assert c.post("/mcp", json=ping, headers={**key, "Origin": "http://localhost:3000"}).status_code == 200
    assert c.post("/mcp", json=ping, headers={**key, "Origin": "https://ok.example"}).status_code == 200


def test_http_on_other_addresses_needs_a_key(monkeypatch, capsys):
    from mcp_server import __main__ as entry
    monkeypatch.setattr(entry, "settle_paths", lambda: None)
    monkeypatch.chdir(ROOT)
    monkeypatch.delenv("MCP_API_KEY", raising=False)
    assert entry.main(["--http", "--host", "0.0.0.0"]) == 2 and "MCP_API_KEY" in capsys.readouterr().err
    assert entry.main(["--root", "/no/such/folder"]) == 2
