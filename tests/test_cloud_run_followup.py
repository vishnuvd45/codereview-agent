"""Defects of this tool shown by the cloud run with nine models on one 17-line file (2026-12-22). The answers of the models
are replayed; no model is called."""
import pytest

from core import fixes, repairs, static, testshape, testvalidity, verify
from core.models import Finding
from core.providers import ollama_provider

CODE = '''import os
import subprocess

def get_user_data(user_id):
    query = f"SELECT * FROM users WHERE id = {user_id}"
    result = os.popen(f"mysql -e '{query}'").read()
    return result

def process_file(filename):
    data = open(filename).read()
    result = eval(data)
    password = "admin123"
    subprocess.call(f"rm -rf {filename}", shell=True)
    return result

def calculate(x, y):
    return x / y
'''


def finding(line: int, category: str, title: str, fix: str = "") -> Finding:
    return Finding(agent="Security", line=line, end_line=line, severity="high", title=title, message=title, status="supported",
                   category=category, fix=fix, id=f"CR-{line}{category}")


def propose(f: Finding, code: str = CODE):
    return fixes.propose(filename="code.py", language="python", code=code, finding=f, tests=[], test_source="", repo_dir=None,
                         before_facts=fixes.facts("code.py", "python", code), client=None)


# ---------------- the fix shown next to a finding ----------------

@pytest.mark.parametrize("line, category, title, bad", [
    (17, "divzero", "Division by Zero", "if y == 0: return None; return x / y"),
    (13, "command", "Shell Injection", 'subprocess.call(f"rm -rf {filename}", shell=False)'),
    (12, "secret", "Hardcoded Password", 'password = "admin123"  # nosec'),
    (11, "eval", "Code Injection", "result = eval(data"),
])
def test_a_wrong_suggestion_is_never_shown(line, category, title, bad):
    f = finding(line, category, title, bad)
    fixes.settle_suggestions([f], [], "code.py", "python", CODE)
    assert f.fix == "" and f.idea == ""


def test_an_unchecked_suggestion_is_an_idea_and_a_verified_one_is_the_fix():
    idea, done = finding(11, "eval", "Code Injection", "import json\nresult = json.loads(data)"), finding(13, "command", "Shell Injection")
    fx = propose(done)
    fixes.settle_suggestions([idea, done], [fx], "code.py", "python", CODE)
    assert idea.fix == "" and "json.loads" in idea.idea
    assert done.fix == '    subprocess.call(["rm", "-rf", str(filename)])' and done.patch == fx.diff and done.fix_note
    assert done.model_dump()["description"] == done.message


# ---------------- repairs written by code ----------------

@pytest.mark.parametrize("line, category, title, has, has_not", [
    (6, "command", "Shell injection", ['subprocess.run(["mysql", "-e", query], stdout=subprocess.PIPE, text=True).stdout'], ["os.popen", "import os\n"]),
    (11, "eval", "Use of eval", ["import ast\n", "ast.literal_eval(data)"], []),
    (12, "secret", "Hardcoded Password", [], ["admin123", "password"]),
    (12, "unused", "Unused variable 'password'", [], ["password"]),
])
def test_defects_that_had_no_fix_get_a_verified_one(line, category, title, has, has_not):
    fx = propose(finding(line, category, title))
    assert fx.status == "verified", fx.reason
    after = repairs.analyze(finding(line, category, title), CODE, "python", "code.py").patched
    assert all(h in after for h in has) and not any(h in after for h in has_not)
    compile(after, "code.py", "exec")


def test_sql_for_a_command_line_client_and_an_undocumented_division_are_left_to_a_person():
    sql, div = propose(finding(5, "sql", "SQL Injection")), propose(finding(17, "divzero", "Division by Zero"))
    assert sql.status == "abstained" and "cannot bind values" in sql.reason and not sql.checks
    assert div.status == "abstained" and "raise ValueError" in div.reason


def _command(line: str, extra: str = "") -> repairs.Analysis:
    code = f"import os\nimport subprocess\n\n\ndef run(name, path):\n{extra}    {line}\n"
    n = code.split("\n").index(f"    {line}") + 1
    return repairs.analyze(finding(n, "command", "Shell injection"), code, "python", "a.py")


@pytest.mark.parametrize("line, wanted", [
    ("""subprocess.run(f"grep '{name}' log", shell=True)""", 'subprocess.run(["grep", str(name), "log"])'),
    ("""subprocess.run(f'grep "two words {name}" log', shell=True)""", 'subprocess.run(["grep", "two words " + str(name), "log"])'),
    ("""os.system("convert " + path + " out.png")""", 'subprocess.run(["convert", str(path), "out.png"], check=False)'),
    ("""os.system("convert %s out.png" % path)""", 'subprocess.run(["convert", str(path), "out.png"], check=False)'),
    ("""subprocess.run("convert {} out.png".format(path), shell=True, check=True)""", 'subprocess.run(["convert", str(path), "out.png"], check=True)'),
    ("""subprocess.run(f"convert {shlex.quote(path)} out.png", shell=True)""", 'subprocess.run(["convert", str(path), "out.png"])'),
])
def test_every_way_to_build_a_command_becomes_an_argument_list(line, wanted):
    out = _command(line)
    assert out.decision == "repair" and wanted in out.patched


def test_a_command_built_in_a_variable_is_repaired_where_it_is_built():
    out = _command("subprocess.run(cmd, shell=True)", '    cmd = f"convert {path} out.png"\n')
    assert 'cmd = ["convert", str(path), "out.png"]' in out.patched and "subprocess.run(cmd)" in out.patched


@pytest.mark.parametrize("line", ['subprocess.run(f"cat {path} | wc -l", shell=True)', 'subprocess.run(f"ls {path}/*.txt", shell=True)',
                                  'subprocess.run(f"echo {name}", shell=True)', 'subprocess.run(f\'grep "$HOME{name}" log\', shell=True)',
                                  'subprocess.run(f"{name} --version", shell=True)', 'code = os.system(f"convert {path} out.png")',
                                  'pipe = os.popen(f"convert {path} out.png")'])
def test_a_command_that_needs_the_shell_is_not_patched(line):
    assert _command(line).decision != "repair"


def test_eval_stays_a_decision_when_the_code_calculates_expressions():
    code = 'def calculate_formula(text):\n    """Evaluate an arithmetic formula."""\n    return eval(text)\n'
    out = repairs.analyze(finding(3, "eval", "Use of eval"), code, "python", "a.py")
    assert out.decision == "abstain" and "expressions" in out.reason
    code = "def read(text, names):\n    return eval(text, names)\n"
    assert repairs.analyze(finding(2, "eval", "Use of eval"), code, "python", "a.py").decision == "model"


def test_an_unused_variable_keeps_the_call_behind_it():
    code = "def f(job):\n    result = job.start()\n    return 1\n"
    assert repairs.analyze(finding(2, "unused", "Unused variable 'result'"), code, "python", "a.py").patched == "def f(job):\n    job.start()\n    return 1\n"


# ---------------- findings ----------------

def test_static_findings_name_the_real_thing_once():
    found = static.analyze("code.py", "python", CODE)[0]
    titles = [f.title for f in found]
    assert "File is never closed" in titles and "Connections are never closed" not in titles
    assert len([f for f in found if f.line == 11]) == 1                    # bandit and the built-in rule both report the eval
    assert not any("possible injection detected" in t or "possibly insecure" in t for t in titles)
    db = "import sqlite3\n\ndef f(p):\n    con = sqlite3.connect(p)\n    con.execute('select 1')\n"
    assert "Connections are never closed" in [f.title for f in static.analyze("a.py", "python", db)[0]]


# ---------------- tests in other styles ----------------

UNITTEST = '''import unittest
from unittest.mock import patch, mock_open
from your_module import calculate, process_file, get_user_data


class TestCode(unittest.TestCase):
    def setUp(self):
        self.ten = 10

    @patch("your_module.os.popen")
    def test_user(self, popen):
        popen.return_value.read.return_value = "row"
        self.assertEqual(get_user_data("1"), "row")

    @patch("your_module.subprocess.call")
    def test_file(self, call):
        with patch("builtins.open", mock_open(read_data="123")):
            self.assertEqual(process_file("x.txt"), 123)

    def test_divide(self):
        self.assertEqual(calculate(self.ten, 2), 5)
        with self.assertRaises(ZeroDivisionError):
            calculate(1, 0)


if __name__ == "__main__":
    unittest.main()
'''


def test_a_unittest_class_runs_as_plain_tests():
    run = testvalidity.run_validated(CODE, UNITTEST, "python")
    assert [(r.name, r.outcome) for r in run.results] == [("test_user", "passed"), ("test_file", "passed"), ("test_divide", "passed")]
    assert "assert calculate(ten, 2) == 5" in run.tests and "class TestCode" not in run.tests


def test_a_class_that_cannot_be_converted_says_why():
    text = UNITTEST.replace("def setUp(self):", "@classmethod\n    def setUpClass(self):")
    run = testvalidity.run_validated(CODE, text, "python")
    assert {r.outcome for r in run.results} == {"invalid_test"} and all("setUpClass" in r.reason for r in run.results)


def test_assertions_keep_their_meaning():
    checks = {"self.assertTrue(f())": "assert f()", "self.assertFalse(f())": "assert not f()", "self.assertIsNone(f())": "assert f() is None",
              "self.assertIn(1, f())": "assert 1 in f()", "self.assertGreater(f(), 1, 'm')": "assert f() > 1, 'm'",
              "self.assertIsInstance(f(), int)": "assert isinstance(f(), int)", "self.assertAlmostEqual(f(), 1.5, places=2)": "assert f() == pytest.approx(1.5, abs=0.005)",
              "self.assertRaises(ValueError, f, 1)": "with pytest.raises(ValueError):", "self.assertCountEqual(f(), [1])": "sorted(f(), key=repr) == sorted([1], key=repr)"}
    for old, new in checks.items():
        out, lost = testshape.normalize("def f(x=0):\n    return x\n", f"class TestF:\n    def test_a(self):\n        {old}\n")
        assert new in out and not lost, old


def test_tests_that_need_no_change_are_returned_as_they_are():
    text = "import pytest\n\n\n# a comment\ndef test_a( ):\n    assert calculate( 4,2 ) == 2\n"
    assert testshape.normalize(CODE, text) == (text, {})


def test_an_unflushed_temporary_file_is_not_a_bug_of_the_code():
    text = ("def test_file():\n    import tempfile\n    with tempfile.NamedTemporaryFile(mode='w', delete=False) as f:\n"
            "        f.write('123')\n        assert process_file(f.name) == 123\n")
    run = testvalidity.run_validated(CODE, text, "python")
    assert "        f.flush()\n" in run.tests and [r.outcome for r in run.results] == ["passed"]


def test_text_that_is_no_python_proves_nothing_and_gets_no_invented_line():
    text = ("def test_file(tmp='bad.txt'):\n    with open(tmp, 'w') as f:\n        f.write('not python at all')\n    assert process_file(tmp) == 1\n")
    run = testvalidity.run_validated(CODE, text, "python")
    assert [r.outcome for r in run.results] != ["source_bug"]
    assert not [f for f in verify.protect([], [], run.results, CODE) if f.line == 1]


# ---------------- thinking models ----------------

@pytest.mark.parametrize("model, thinks", [("qwen3:32b", True), ("deepseek-r1:70b", True), ("gpt-oss:20b", True), ("kimi-k2-thinking:cloud", True),
                                           ("qwen3-coder:30b", False), ("qwen3:30b-a3b-instruct", False), ("qwen2.5-coder:7b", False), ("llama3.3:70b", False)])
def test_thinking_models_get_room_for_their_reasoning(model, thinks):
    assert bool(ollama_provider.OllamaClient(model=model)._room) is thinks


def test_a_model_that_used_its_whole_answer_for_reasoning_gets_room_next_time(monkeypatch):
    sent = []

    class R:
        status_code, text = 200, ""

        def __init__(self, first):
            self.first = first

        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": "", "thinking": "hmm"}, "done_reason": "length"} if self.first else \
                {"message": {"content": '{"tests": "x"}'}, "done_reason": "stop"}

    def post(url, json=None, timeout=None, **kw):
        sent.append(json["options"]["num_predict"])
        return R(len(sent) == 1)
    from core.models import TestSuite
    monkeypatch.setattr(ollama_provider.httpx, "post", post)
    monkeypatch.setattr(ollama_provider, "LEARNED", set())
    c = ollama_provider.OllamaClient(model="new-model", unload_on_switch=False)
    assert c.generate("p", TestSuite).tests == "x" and sent[1] > sent[0] and c._room == ollama_provider.THINKING_TOKENS
