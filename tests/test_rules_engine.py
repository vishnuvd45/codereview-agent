"""Phase 3, feature 5: the project's own rules (core/rules_engine.py, core/rules_agent.py)."""
import time

import pytest
from conftest import FakeLLM
from test_diff_parser import commit, git, put

import cli
from core import config_file, rules_agent, rules_engine
from core.change_source import from_git
from core.graph import Options, run_review, run_static_review
from core.pr_reviewer import review_change
from core.rules_engine import RuleError, make

SQL = {"id": "no-raw-sql", "description": "All database queries must use the ORM, no raw SQL", "pattern": r"execute\(.*(SELECT|INSERT|UPDATE|DELETE)", "severity": "high", "category": "security",
       "fix": "Use the session's query methods"}
PRINT = {"id": "no-print-statements", "description": "Use logging module instead of print()", "pattern": r"\bprint\(", "exclude": ["tests/", "scripts/"], "severity": "low", "category": "code-quality"}
LONG = {"id": "max-function-length", "description": "Functions should not exceed 5 lines", "check": "function_length <= 5", "severity": "low", "category": "maintainability"}
WORDS = {"id": "require-error-handling", "description": "All API endpoints must have try/except with proper error responses", "scope": "api/**/*.py",
         "check": "every function decorated with @app.route has a try/except block", "severity": "medium", "category": "reliability"}

CODE = '''"""Uses print( in a docstring."""


# print("old")
def load(db, name):
    print("loading", name)
    rows = db.execute("SELECT * FROM users WHERE name = ?", (name,))
    first = next(rows, None)
    note = "never print(this)"
    return first, note


@app.route("/users")
def users():
    return load(db, "x")
'''


def found(rules, path="api/users.py", code=CODE):
    return [(f.rule_id, f.line, f.severity, f.category) for f in rules_engine.check(path, code, [make(r) for r in rules])]


def test_patterns_and_limits():
    assert found([SQL]) == [("custom:no-raw-sql", 7, "high", "security")]
    assert found([PRINT]) == [("custom:no-print-statements", 6, "low", "code-quality"), ("custom:no-print-statements", 9, "low", "code-quality")]      # not in comments and docstrings
    assert len(found([{**PRINT, "include_comments": True}])) == 4
    assert found([PRINT], "tests/test_a.py") == [] and found([PRINT], "a/scripts/x.py") == []
    assert found([LONG]) == [("custom:max-function-length", 5, "low", "maintainability")]
    assert found([{**LONG, "check": "parameters < 2"}]) == [("custom:max-function-length", 5, "low", "maintainability")]
    assert found([{**LONG, "check": "file_length <= 10"}])[0][1] == 1 and found([{**LONG, "check": "complexity <= 1"}]) == []
    assert found([{**SQL, "languages": ["go"]}]) == [] and found([{**SQL, "scope": ["src/**"]}]) == [] and found([{**SQL, "scope": "api/**/*.py"}]) != []
    f = rules_engine.check("a.py", CODE, [make(SQL)])[0]
    assert f.status == "confirmed" and "db.execute" in f.quote and f.idea == "Use the session's query methods" and "execute(\"SELECT" in f.message


def test_other_languages_and_urls_in_strings():
    js = "const u = 'http://x'; console.log(u); // console.log(1)\n/* console.log(2) */\nconst s = `a // console.log(3)`;\n"
    rule = {"id": "no-console", "description": "No console output", "pattern": r"console\.log\("}
    assert [x[1] for x in found([rule], "a.ts", js)] == [1, 3]
    assert [x[1] for x in found([{**LONG, "check": "function_length <= 2"}], "a.go", "package a\n\nfunc A() int {\n\tx := 1\n\treturn x\n}\n")] == [3]


def test_many_matches_become_a_few_findings():
    code = "\n".join(f"print({i})" for i in range(40)) + "\n"
    out = rules_engine.check("a.py", code, [make(PRINT)])
    assert len(out) == rules_engine.MAX_HITS and "30 more line(s) break this rule: 11, 12" in out[-1].message


@pytest.mark.parametrize(("rule", "text"), [
    ({**SQL, "pattern": "execute(.*SELECT|INSERT|UPDATE|DELETE"}, "needs a backslash"),              # as written in the request for this feature
    ({**SQL, "pattern": "["}, "not a valid regular expression"), ({**SQL, "pattern": "(a+)+$"}, "repeat inside a repeat"), ({**SQL, "pattern": "a*"}, "empty text"),
    ({**SQL, "severity": "urgent"}, "severity must be one of"), ({**SQL, "check": "x"}, "either pattern"), ({"id": "ab", "description": "x"}, "either pattern"),
    ({**SQL, "id": "no raw sql"}, "needs an id"), ({k: v for k, v in SQL.items() if k != "description"}, "description must be"), ({**SQL, "patern": "x"}, "unknown patern"),
    ({**SQL, "scope": []}, ""), ({**SQL, "scope": [1]}, "scope must be"), ({**SQL, "languages": ["cobol"]}, "unknown language cobol"), ({**SQL, "enforce": "yes"}, "enforce must be"), ("x", "needs settings")])
def test_mistakes_are_named(rule, text):
    if not text:
        assert make(rule).scope == ()
        return
    with pytest.raises(RuleError, match=text):
        make(rule, "rules.yml")


def test_a_slow_pattern_cannot_stop_a_review():
    start = time.time()
    rules_engine.check("a.py", "x = '" + "a" * 100_000 + "'\n" * 3, [make({**SQL, "pattern": r"a.*b.*c"})])
    assert time.time() - start < 5


def test_config_file_keeps_plain_texts_and_reads_rules():
    c = config_file.parse('custom_rules:\n  - Money is stored in cents\n  - {id: no-print, description: Use logging, pattern: "print\\\\("}\n')
    assert c.custom_rules == ("Money is stored in cents",) and [r.id for r in c.rules] == ["no-print"]
    for text, why in (("custom_rules: [{id: a1, description: x, pattern: a}, {id: A1, description: y, pattern: b}]", "used twice"), ("custom_rules: [{id: a1, description: x, pattern: '('}]", "rule a1")):
        with pytest.raises(config_file.ConfigError, match=why):
            config_file.parse(text)


def test_rule_files_and_conflicts(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    put(tmp_path, ".codereview.yml", "custom_rules:\n  - {id: no-print, description: Use logging, pattern: 'print\\(', severity: high}\n")
    put(tmp_path, ".codereview/rules/sql.yml", "- id: no-raw-sql\n  description: Use the ORM\n  pattern: 'execute\\('\n  severity: medium\n")
    put(tmp_path, ".codereview/rules/api.yaml", "rules:\n  - {id: errors, description: Handle errors, check: every endpoint handles errors, scope: 'api/**'}\n")
    put(tmp_path, "api/a.py", CODE)
    assert cli.main(["--rules"]) == 0
    out = capsys.readouterr().out
    assert "no-print" in out and "no-raw-sql" in out and "never blocks" in out and "[api/**]" in out
    assert cli.main(["api/a.py", "--static-only"]) == 1
    out = capsys.readouterr().out
    assert "Use logging (no-print)" in out and "Use the ORM (no-raw-sql)" in out
    put(tmp_path, ".codereview/rules/more.yml", "id: no-print\ndescription: again\npattern: x\n")
    assert cli.main(["--rules"]) == 2 and "used twice, in .codereview.yml and in .codereview/rules/more.yml" in capsys.readouterr().err
    assert cli.main(["api/a.py", "--static-only"]) == 2                  # a broken rule never passes silently


def test_a_change_cannot_switch_rules_off(tmp_path):
    git(tmp_path, "init", "-q")
    put(tmp_path, ".codereview/rules/a.yml", "- {id: no-print, description: Use logging, pattern: 'print\\(', severity: high}\n")
    put(tmp_path, "a.py", "x = 1\n")
    commit(tmp_path)
    (tmp_path / ".codereview/rules/a.yml").unlink()
    put(tmp_path, "a.py", "x = 1\nprint(x)\n")
    commit(tmp_path, "two")
    with from_git(str(tmp_path), "HEAD~1..HEAD") as cs:
        cfg = config_file.of_change(config_file.parse(cs.config_text), cs)
        r = review_change(cs, static_only=True, custom=cfg.rules)
    assert [f.rule_id for _, f in r.findings if f.rule_id.startswith("custom:")] == ["custom:no-print"] and r.gate["blocked"]
    with from_git(str(tmp_path), "HEAD~1") as cs:                        # my own working copy: the file on disk counts
        assert config_file.of_change(config_file.parse(""), cs).rules == ()


class RulesLLM(FakeLLM):
    answers: list = []

    def generate(self, prompt, schema):
        if self.role == "rules":
            FakeLLM.calls.append((self.role, schema.__name__, prompt))
            return rules_agent.Verdict(violations=RulesLLM.answers)
        return super().generate(prompt, schema)


def V(rule="require-error-handling", line=14, quote="def users():", why="load() can fail and nothing catches it", fix=""):
    return {"rule": rule, "line": line, "quote": quote, "why": why, "fix": fix}


@pytest.mark.parametrize("enforce", [False, True])
def test_rules_in_words_need_a_quote(fake, enforce):
    RulesLLM.answers = [V(), V(), V(quote="def nothing_like_this(x):"), V(rule="another-rule"), V(quote="14 | def users():", line=3)]
    r = run_review("api/users.py", CODE, client=lambda role: RulesLLM(role, delay=0), options=Options(use_tests=False, custom=(make({**WORDS, "enforce": enforce}), make(SQL))))
    mine = [f for f in r.findings if f.rule_id.startswith("custom:")]
    assert [(f.rule_id, f.line, f.status) for f in mine] == [("custom:no-raw-sql", 7, "confirmed"), ("custom:require-error-handling", 14, "supported" if enforce else "unverified")]
    assert mine[1].severity == "medium" and mine[1].category == "reliability" and r.errors == []
    asked = [p for role, _, p in fake.calls if role == "rules"]
    assert len(asked) == 1 and "every function decorated with @app.route" in asked[0] and "no-raw-sql" not in asked[0]       # patterns need no model


def test_rules_out_of_scope_cost_nothing_and_a_failing_model_is_reported(fake):
    run_review("lib/users.py", CODE, client=lambda role: RulesLLM(role, delay=0), options=Options(use_tests=False, custom=(make(WORDS),)))
    assert not [c for c in fake.calls if c[0] == "rules"]
    r = run_review("api/users.py", CODE, client=lambda role: RulesLLM(role, delay=0) if role != "rules" else fake(role, delay=0, fail=("Verdict",)),
                   options=Options(use_tests=False, custom=(make(WORDS), make(SQL))))
    assert any("1 rule(s) in words were not checked" in e for e in r.errors) and any(f.rule_id == "custom:no-raw-sql" for f in r.findings)


def test_static_review_says_which_rules_it_could_not_check():
    r = run_static_review("api/users.py", CODE, custom=(make(WORDS), make(SQL)))
    assert r.tool_status["rules in words"] == "not run (1 need a model)" and [f.severity for f in r.findings if f.rule_id == "custom:no-raw-sql"] == ["high"]
