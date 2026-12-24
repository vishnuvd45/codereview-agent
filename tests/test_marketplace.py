"""Phase 4, feature 6: packs of rules, agents and templates (marketplace/)."""
import json

import pytest
from test_diff_parser import commit, git

import cli
from core import config_file, rules_engine
from marketplace import installer, publisher, registry
from marketplace.packs import PackError, load, read_folder, render

MANIFEST = 'name: my-rules\nversion: 1.2.0\ndescription: Mine\ncompatibility: ">=2.0"\ntags: [mine]\n'
RULE = "rules:\n  - {id: no-foo, description: No foo, pattern: 'foo\\(', severity: high}\n"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEREVIEW_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MARKETPLACE_REGISTRY", raising=False)
    return tmp_path


def pack(folder, manifest=MANIFEST, **files):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "codereview-pack.yml").write_text(manifest)
    for name, text in (files or {"rules/a.yml": RULE}).items():
        p = folder / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return folder


def listed(tmp_path, monkeypatch, *rows):
    p = tmp_path / "registry.json"
    p.write_text(json.dumps({"packs": list(rows)}))
    monkeypatch.setenv("MARKETPLACE_REGISTRY", str(p))


# ---------------- the packs that come with the tool ----------------

HITS = {
    "django-raw-sql": ("a.py", 'x = User.objects.raw(f"SELECT {n}")', 'x = User.objects.raw("SELECT * FROM t WHERE a = %s", [n])'),
    "django-debug-on": ("site/settings.py", "DEBUG = True", "DEBUG = env.bool('DEBUG', False)"),
    "django-allowed-hosts-any": ("settings.py", "ALLOWED_HOSTS = ['*']", "ALLOWED_HOSTS = ['x.org']"),
    "django-mark-safe": ("a.py", "return mark_safe('<b>' + name)", "return mark_safe('<b>x</b>')"),
    "django-csrf-exempt": ("a.py", "@csrf_exempt", "x = 1  # csrf_exempt"),
    "django-form-all-fields": ("a.py", "    fields = '__all__'", "    fields = ['a']"),
    "django-null-on-text": ("a.py", "name = models.CharField(max_length=3, null=True)", "n = models.IntegerField(null=True)"),
    "fastapi-cors-any": ("a.py", "app.add_middleware(C, allow_origins=['*'])", "app.add_middleware(C, allow_origins=['https://x.org'])"),
    "fastapi-server-error-detail": ("a.py", "raise HTTPException(500, detail=str(e))", "raise HTTPException(500, detail='failed')"),
    "fastapi-on-event": ("a.py", '@app.on_event("startup")', '@app.get("/on_event")'),
    "react-raw-html": ("a.tsx", "<div dangerouslySetInnerHTML={{__html: x}} />", "<div>{x}</div>"),
    "react-index-as-key": ("a.jsx", "rows.map((r, i) => <li key={i}>{r}</li>)", "rows.map((r) => <li key={r.id}>{r}</li>)"),
    "react-javascript-url": ("a.jsx", '<a href="javascript:go()">x</a>', '<a href="/go">x</a>'),
    "react-target-blank": ("a.jsx", '<a href="/x" target="_blank">x</a>', '<a href="/x" target="_blank" rel="noopener">x</a>'),
    "aws-policy-any-action": ("p.py", 'p = {"Action": "*", "Resource": r}', 'p = {"Action": ["s3:GetObject"]}'),
    "aws-policy-any-principal": ("p.py", 'p = {"Principal": {"AWS": "*"}}', 'p = {"Principal": {"AWS": arn}}'),
    "aws-s3-public-acl": ("p.py", "s3.put_object(Bucket=b, ACL='public-read')", "s3.put_object(Bucket=b, ACL='private')"),
    "aws-verify-off": ("p.py", "c = boto3.client('s3', verify=False)", "c = boto3.client('s3')"),
    "aws-key-in-code": ("p.py", "aws_access_key_id = 'AKIAABCDEFGHIJKLMNOP'", "aws_access_key_id = os.environ['K']"),
}


def test_every_rule_that_comes_along_finds_what_it_says_and_leaves_good_code_alone():
    packs = [load(read_folder(e.folder)) for e in registry.bundled()]
    fixed = {r.id: r for p in packs for r in p.rules if r.kind != "words"}
    assert set(fixed) == set(HITS) and len(packs) == 8
    ids = [r.id for p in packs for r in p.rules]
    assert len(ids) == len(set(ids)) and not any(r.enforce for p in packs for r in p.rules)
    for name, (path, bad, good) in HITS.items():
        assert [f.rule_id for f in rules_engine.check(path, bad + "\n", [fixed[name]])] == [f"custom:{name}"], name
        assert not rules_engine.check(path, good + "\n", [fixed[name]]), name


@pytest.mark.parametrize("code", ["mark_safe('<p style=\"width:100%\">x</p>')", "mark_safe(render(x))", "User.objects.raw('SELECT 1')", "cursor.execute('SELECT * FROM t WHERE a = %s', [a])", "cursor.execute(QUERY, [a])"])
def test_good_django_code_is_left_alone(code):
    rules = load(read_folder(registry.BUNDLED / "django-rules")).rules
    assert not rules_engine.check("a.py", code + "\n", rules)


def test_search_needs_no_network(monkeypatch, capsys):
    monkeypatch.setattr(registry.httpx, "get", lambda *a, **k: pytest.fail("asked the network"))
    assert [e.name for e in registry.search("django")[0]] == ["django-rules"] and registry.search("security python")[0] and not registry.search("cobol")[0]
    assert cli.main(["marketplace", "search", "frontend"]) == 0
    out = capsys.readouterr().out
    assert "react-rules" in out and "accessibility-agent" in out and "comes with this tool" in out


# ---------------- installing, using, removing ----------------

def test_a_pack_works_from_the_installation_to_the_review(tmp_path, capsys):
    project = tmp_path / "p"
    project.mkdir()
    (project / "a.py").write_text("from django.utils.safestring import mark_safe\n\n\ndef show(name):\n    return mark_safe('<b>' + name)\n")
    (project / ".codereview.yml").write_text("packs: [django-rules]\n")
    assert cli.main([str(project / "a.py"), "--static-only", "--repo", str(project)]) == 0
    said = capsys.readouterr()
    assert "not installed here" in said.out + said.err
    assert cli.main(["marketplace", "install", "django-rules"]) == 2 and "--yes" in capsys.readouterr().err       # nobody was there to say yes
    assert cli.main(["marketplace", "install", "django-rules", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "mark_safe\\(" in out and "packs: [django-rules]" in out
    assert cli.main([str(project / "a.py"), "--static-only", "--repo", str(project)]) == 1 and "mark_safe" in capsys.readouterr().out
    assert cli.main(["marketplace", "list"]) == 0 and "django-rules" in capsys.readouterr().out
    assert cli.main(["marketplace", "remove", "django-rules"]) == 0 and cli.main(["marketplace", "remove", "django-rules"]) == 2
    assert cli.main([str(project / "a.py"), "--static-only", "--repo", str(project)]) == 0


def test_saying_no_installs_nothing(monkeypatch):
    assert installer.install("react-rules", lambda _p: False) is None and installer.installed() == []


def test_a_pack_that_was_changed_later_is_not_used():
    installer.install("react-rules", lambda _p: True)
    assert len(installer.use(["react-rules"])[0]) == 6
    f = installer.folder() / "react-rules" / "rules" / "react.yml"
    f.write_text(f.read_text() + "\n")
    rules, notes = installer.use(["react-rules"])
    assert not rules and "was changed after it was installed" in notes[0] and "was changed" in installer.installed()[0][2]


def test_a_rule_of_the_project_wins(tmp_path):
    installer.install("django-rules", lambda _p: True)
    cfg = config_file.of_folder(config_file.parse("packs: [django-rules, nope-rules]\ncustom_rules:\n  - {id: django-debug-on, description: Mine, pattern: 'DEBUG', severity: low}\n"), str(tmp_path))
    assert [r.description for r in cfg.rules if r.id == "django-debug-on"] == ["Mine"] and len(cfg.rules) == 7 and "nope-rules is not installed" in cfg.pack_notes[0]
    for bad in ("packs: django-rules", "packs: ['../x']"):
        with pytest.raises(config_file.ConfigError):
            config_file.parse(bad)


def test_an_agent_is_checks_in_words_that_cannot_block():
    p = load(read_folder(registry.BUNDLED / "accessibility-agent"))
    assert p.agents == ["accessibility-agent"] and {r.kind for r in p.rules} == {"words"} and p.rules[0].applies("a/b.tsx") and not p.rules[0].applies("a.py") and "never block" in installer.contents(p)


# ---------------- what a pack must not be ----------------

@pytest.mark.parametrize("files,words", [
    ({"rules/a.yml": RULE, "setup.py": "x"}, "setup.py does not belong"), ({"rules/a.yml": RULE, "rules/run.sh": "x"}, "does not belong"), ({"rules/deep/a.yml": RULE}, "does not belong"), ({"README.md": "x"}, "is empty"),
    ({"rules/a.yml": "rules:\n  - {id: x-1, description: d, pattern: '(a+)+$'}\n"}, "repeat inside a repeat"), ({"rules/a.yml": "rules: !!python/object/apply:os.system ['ls']\n"}, "not valid YAML"), ({"rules/a.yml": RULE, "rules/b.yml": RULE}, "used twice"),
    ({"agents/a.yml": "id: a\ndescription: d\nchecks: [{id: a-1, description: d, pattern: x}]\n"}, "in words"), ({"agents/a.yml": "id: a\ndescription: d\ncode: import os\nchecks: [{id: a-1, description: d, check: x y}]\n"}, "unknown code"),
    ({"templates/a.html": "<script>1</script>"}, "no scripts"), ({"templates/a.html": '<img src="x" onerror="1">'}, "no scripts"), ({"templates/a.md": "{% include '/etc/passwd' %}"}, "cannot load"), ({"templates/a.md": "{% if %}"}, "line 1"),
    ({"rules/a.yml": "x" * 200_001}, "too large")])
def test_packs_that_are_refused(tmp_path, files, words):
    with pytest.raises(PackError, match=words.replace("(", "\\(")):
        load(read_folder(pack(tmp_path / "k", **files)))


@pytest.mark.parametrize("change,words", [(("my-rules", "../evil"), "a name has"), (("1.2.0", "latest"), "looks like"), ((">=2.0", ">=9.0"), "newer CodeReview"), (("tags: [mine]", "run: x"), "unknown run"), (("description: Mine", "description: ''"), "description must be"), ((">=2.0", "*"), "compatibility looks")])
def test_manifests_that_are_refused(tmp_path, change, words):
    with pytest.raises(PackError, match=words):
        load(read_folder(pack(tmp_path / "k", MANIFEST.replace(*change))))


def test_links_are_refused(tmp_path):
    k = pack(tmp_path / "k")
    try:
        (k / "rules" / "b.yml").symlink_to(k / "rules" / "a.yml")
    except OSError:
        pytest.skip("no right to make links here")
    with pytest.raises(PackError, match="is a link"):
        read_folder(k)
    with pytest.raises(PackError, match="not a pack"):
        read_folder(tmp_path)


def test_a_model_claim_of_a_pack_never_blocks(tmp_path):
    p = load(read_folder(pack(tmp_path / "k", **{"rules/a.yml": "rules:\n  - {id: w-1, description: d, check: every function is nice, enforce: true}\n"})))
    assert p.rules[0].enforce is False


# ---------------- other lists ----------------

def test_a_list_on_this_machine_and_what_it_must_not_do(tmp_path, monkeypatch):
    pack(tmp_path / "mine")
    sha = load(read_folder(tmp_path / "mine")).sha256
    listed(tmp_path, monkeypatch, {"name": "my-rules", "version": "1.2.0", "description": "Mine", "folder": "mine", "sha256": sha}, {"name": "django-rules", "version": "9.0.0", "folder": "mine"}, {"name": "bad name"},
           {"name": "no-commit", "version": "1.0.0", "repository": "https://github.com/a/b", "commit": "main"})
    found, notes = registry.entries()
    assert "my-rules" in [e.name for e in found] and "no-commit" not in [e.name for e in found] and next(e for e in found if e.name == "django-rules").version == "1.0.0" and len(notes) == 3
    assert installer.install("my-rules", lambda _p: True).version == "1.2.0"
    listed(tmp_path, monkeypatch, {"name": "my-rules", "version": "1.2.0", "folder": "mine", "sha256": "0" * 64})
    with pytest.raises(PackError, match="not what the list promises"):
        installer.install("my-rules", lambda _p: True)
    listed(tmp_path, monkeypatch, {"name": "my-rules", "version": "3.0.0", "folder": "mine"})
    with pytest.raises(PackError, match="the list says"):
        installer.install("my-rules", lambda _p: True)
    with pytest.raises(PackError, match="did you mean my-rules"):
        registry.find("my-rulez")


def test_a_list_on_the_web(monkeypatch):
    import httpx
    good = {"name": "web-rules", "version": "1.0.0", "description": "x", "repository": "https://github.com/a/web-rules", "commit": "a" * 40}
    monkeypatch.setenv("MARKETPLACE_REGISTRY", "https://x.org/registry.json")
    monkeypatch.setattr(registry.httpx, "get", lambda *a, **k: httpx.Response(200, text=json.dumps({"packs": [good, {**good, "name": "local-one", "folder": "/etc"}, {**good, "name": "odd-one", "repository": "file:///etc"}]})))
    found, _ = registry.entries()
    assert next(e for e in found if e.name == "web-rules").commit == "a" * 40 and next(e for e in found if e.name == "local-one").folder == "" and "odd-one" not in [e.name for e in found]
    monkeypatch.setattr(registry.httpx, "get", lambda *a, **k: httpx.Response(404))
    assert registry.entries()[1] == ["the list of packs answered HTTP 404: https://x.org/registry.json"] and len(registry.entries()[0]) == 8
    monkeypatch.setenv("MARKETPLACE_REGISTRY", "http://x.org/registry.json")
    assert "https address or a file" in registry.entries()[1][0]


def test_a_pack_from_a_repository_is_the_listed_commit(tmp_path, monkeypatch):
    k = pack(tmp_path / "repo")
    git(k, "init", "-q", "-b", "main")
    commit(k, "one")
    git(k, "config", "uploadpack.allowAnySHA1InWant", "true")
    first = git(k, "rev-parse", "HEAD").strip()
    pack(k, MANIFEST.replace("Mine", "Changed later"))
    commit(k, "two")
    e = registry.Entry("my-rules", "1.2.0", "", repository=str(k), commit=first)
    monkeypatch.setattr(installer, "find", lambda _n: e)
    assert installer.install("my-rules", lambda _p: True).description == "Mine"
    e.commit = "b" * 40
    with pytest.raises(PackError, match="could not be fetched"):
        installer.get(e)


# ---------------- templates and packs of one's own ----------------

def test_a_report_with_a_template(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.py").write_text("import os\n\n\ndef run(x):\n    os.system('ls ' + x)\n")
    cli.main(["a.py", "--static-only", "--report-template", "management-report"])
    assert "not installed here" in capsys.readouterr().err
    installer.install("management-report", lambda _p: True)
    cli.main(["a.py", "--static-only", "--report-template", "management-report"])
    text = (tmp_path / "codereview-management.md").read_text()
    assert "# Review of 1 file\n" in text and "serious problem" in text and "a.py, line 5" in text


def test_templates_cannot_reach_python(tmp_path):
    for bad in ("{{ ''.__class__.__mro__[1].__subclasses__() }}", "{{ findings.append(1) }}", "{{ nothing }}", "{{ cycler.__init__.__globals__.os.popen('id').read() }}"):
        p = load(read_folder(pack(tmp_path / "k", **{"templates/a.md": bad})))
        with pytest.raises(PackError, match="does not work"):
            render(p, "a.md", [], [])
    p = load(read_folder(pack(tmp_path / "h", **{"templates/a.html": "<p>{{ findings[0].title }}</p>"})))
    assert render(p, "a.html", [{"title": "<script>x</script>"}], []) == "<p>&lt;script&gt;x&lt;/script&gt;</p>"


def test_a_pack_of_ones_own(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["marketplace", "new", "shop-rules"]) == 0 and cli.main(["marketplace", "new", "shop-rules"]) == 2
    e = json.loads(publisher.entry("shop-rules"))
    assert e["name"] == "shop-rules" and len(e["sha256"]) == 64 and "40 CHARACTERS" in e["commit"]
    git(tmp_path / "shop-rules", "init", "-q", "-b", "main")
    git(tmp_path / "shop-rules", "remote", "add", "origin", "git@github.com:acme/shop-rules.git")
    with pytest.raises(PackError, match="commit the changes"):
        publisher.entry("shop-rules")
    commit(tmp_path / "shop-rules", "one")
    capsys.readouterr()
    assert cli.main(["marketplace", "check", "shop-rules"]) == 0
    e = json.loads(capsys.readouterr().out)
    assert e["repository"] == "https://github.com/acme/shop-rules" and len(e["commit"]) == 40
