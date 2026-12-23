"""Diffs as data: real `git diff` output, renames, binary files, merge commits, odd names, and .codereviewignore."""
import subprocess

import pytest

from core.change_source import undo
from core.diff_parser import ChangeContext, numbered_hunks, parse_diff, unquote
from core.diff_utils import added_lines, commentable_lines
from core.ignore import IgnoreRules, is_generated


def git(repo, *args):
    p = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                        "-c", "core.autocrlf=false", *args], cwd=repo, capture_output=True)
    return p.stdout.decode("utf-8", "replace")


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    return tmp_path


def put(repo, name, data):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())


def commit(repo, msg="c"):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", msg)


def test_real_git_diff_of_every_kind_of_change(repo):
    body = "".join(f"line {i}\n" for i in range(1, 31))
    put(repo, "keep.py", body)
    put(repo, "old name.py", body.replace("line", "row"))
    put(repo, "gone.py", "x = 1\n")
    put(repo, "logo.png", b"\x89PNG\0\1\2")
    put(repo, "empty.py", "")
    commit(repo)
    put(repo, "keep.py", body.replace("line 5\n", "LINE 5\nextra\n").replace("line 20\n", ""))
    (repo / "old name.py").rename(repo / "new name.py")
    put(repo, "new name.py", body.replace("line", "row").replace("row 3\n", "row three\n"))
    (repo / "gone.py").unlink()
    put(repo, "logo.png", b"\x89PNG\0\3\4\5")
    put(repo, "café/ünï.py", "a = 1\nb = 2")               # quoted name, no newline at the end
    git(repo, "add", "-A")
    text = git(repo, "diff", "--cached", "--find-renames")
    files = {c.path: c for c in parse_diff(text)}
    assert set(files) == {"keep.py", "new name.py", "gone.py", "logo.png", "café/ünï.py"}
    keep = files["keep.py"]
    assert keep.status == "modified" and keep.additions == 2 and keep.deletions == 2 and len(keep.hunks) == 2
    assert keep.added == {5, 6}
    assert keep.touched == {5, 6, 20, 21}                     # line 20 of the old file is gone: its neighbours count
    renamed = files["new name.py"]
    assert renamed.status == "renamed" and renamed.old_path == "old name.py" and renamed.added == {3}
    assert files["gone.py"].status == "deleted" and files["gone.py"].deletions == 1 and not files["gone.py"].added
    assert files["logo.png"].binary and not files["logo.png"].hunks
    new = files["café/ünï.py"]
    assert new.status == "added" and new.old_path == "" and new.added == {1, 2}
    # the older helpers read the same patch the same way
    assert added_lines(keep.patch) == keep.added
    assert commentable_lines(keep.patch) == {x.new for h in keep.hunks for x in h.lines if x.new}
    # taking the hunks back gives the old file
    assert undo(keep, (repo / "keep.py").read_text()) == body


def test_content_that_looks_like_diff_headers(repo):
    put(repo, "q.sql", "-- one\n-- two\nselect 1;\n")
    commit(repo)
    put(repo, "q.sql", "++ b/other.py\nselect 1;\n@@ -1 +1 @@\n")
    files = parse_diff(git(repo, "diff"))
    assert len(files) == 1 and files[0].path == "q.sql"       # "--- one" is a removed comment, not a file header
    assert files[0].deletions == 2 and files[0].additions == 2 and files[0].added == {1, 3}


def test_merge_commit_and_conflict(repo):
    put(repo, "a.py", "one\ntwo\nthree\n")
    commit(repo)
    git(repo, "checkout", "-qb", "side")
    put(repo, "a.py", "one\nSIDE\nthree\n")
    commit(repo)
    git(repo, "checkout", "-q", "main")
    put(repo, "a.py", "one\nMAIN\nthree\n")
    commit(repo)
    git(repo, "merge", "side")                                # conflict
    during = parse_diff(git(repo, "diff"))                    # diff --cc with conflict markers
    assert during[0].combined and during[0].path == "a.py"
    assert during[0].conflict_markers()[0] == 2
    against_head = parse_diff(git(repo, "diff", "HEAD"))
    assert against_head and any(c.conflict_markers() for c in against_head)
    put(repo, "a.py", "one\nBOTH\nthree\n")
    commit(repo, "merge")
    merged = parse_diff(git(repo, "show", "--cc"))
    assert merged[0].combined and merged[0].added == {2} and merged[0].deletions == 2
    assert [x.new for x in merged[0].hunks[0].lines if x.kind != "-"] == [1, 2, 3]
    assert merged[0].conflict_markers() == []


def test_equals_line_alone_is_not_a_conflict():
    d = "--- a/r.py\n+++ b/r.py\n@@ -0,0 +1,2 @@\n+Title\n+=======\n"
    assert parse_diff(d)[0].conflict_markers() == []


def test_mode_change_copy_and_plain_diff(repo):
    text = ("diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n"
            "diff --git a/x.py b/y.py\nsimilarity index 100%\ncopy from x.py\ncopy to y.py\n")
    a, b = parse_diff(text)
    assert a.status == "mode" and not a.hunks and b.status == "copied" and (b.old_path, b.path) == ("x.py", "y.py")
    plain = parse_diff("--- old/a.py\t2026-01-01\n+++ old/a.py\t2026-01-02\n@@ -1 +1 @@\n-a\n+b\n--- /dev/null\n+++ b/n.py\n@@ -0,0 +1 @@\n+x\n")
    assert [(c.path, c.status) for c in plain] == [("old/a.py", "modified"), ("n.py", "added")]
    assert parse_diff("") == [] and parse_diff("just some text\nwith lines") == []


def test_truncated_and_crlf_diffs_do_not_crash():
    d = parse_diff("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,9 +1,9 @@\n x\r\n+y\r\n")
    assert d[0].added == {2} and d[0].path == "a.py"
    assert unquote('"a\\tb\\303\\251"') == "a\tbé" and unquote("plain") == "plain"


def test_around_shows_before_and_after():
    c = parse_diff("--- a/a.py\n+++ b/a.py\n@@ -1,5 +1,5 @@\n def f(x):\n-    if x < 0:\n-        raise ValueError\n+    # any x\n"
                   "+    y = x\n     return x\n \n")[0]
    text = c.around(2, 2)
    assert text.startswith("  def f(x):\n-     if x < 0:") and "+     # any x" in text
    assert c.around(90, 90) == ""
    assert "   2 +     # any x" in numbered_hunks(c) and "     -     if x < 0:" in numbered_hunks(c)
    assert "size limit" in numbered_hunks(c, max_chars=30)


def test_change_context_scope_and_digest():
    a, b = ChangeContext("x", scope=((3, 5),)), ChangeContext("x", scope=((3, 6),))
    assert a.in_scope(5, 9) and not a.in_scope(6, 9) and ChangeContext().in_scope(1, 1)
    assert a.digest() != b.digest() and a.digest() == ChangeContext("x", scope=((3, 5),)).digest()


# ---------------- .codereviewignore ----------------

@pytest.mark.parametrize("pattern, path, hit", [
    ("*.log", "a/b/c.log", True), ("/build/", "build/x.py", True), ("/gen/", "src/gen/x.py", False), ("gen/", "src/gen/x.py", True),
    ("docs/**/*.py", "docs/a/b/c.py", True), ("docs/**/*.py", "docs/c.py", True), ("docs/*.py", "docs/a/c.py", False),
    ("*.test.*", "web/app.test.ts", True), ("migrations/", "app/migrations/0001.py", True), ("file?.py", "file1.py", True),
    ("[ab].py", "a.py", True), ("[!ab].py", "a.py", False), ("**/tmp", "x/y/tmp/z.py", True), ("a b.py", "a b.py", True),
    ("\\#x.py", "#x.py", True), ("# comment", "# comment", False), ("[", "[", True), ("app", "app/main.py", True), ("app", "myapp/main.py", False),
])
def test_ignore_patterns(pattern, path, hit):
    assert bool(IgnoreRules(pattern, defaults=False).match(path)) is hit


def test_defaults_negation_and_generated_files():
    rules = IgnoreRules("generated/\n!generated/keep.py\n!package-lock.json\n", extra=["*.tmp.py"])
    assert rules.match("vendor/lib/x.go") and rules.match("poetry.lock") and rules.match("api/user_pb2.py")
    assert rules.match("generated/a.py") == "generated/" and rules.match("generated/keep.py") == ""
    assert rules.match("package-lock.json") == "" and rules.match("a.tmp.py") and rules.match("src/app.py") == ""
    assert is_generated("// Code generated by protoc-gen-go. DO NOT EDIT.\npackage x\n")
    assert is_generated("# @generated by tool\n") and not is_generated("def generated():\n    pass\n")
