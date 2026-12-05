"""Runs inside the sandbox (Docker container or a local subprocess).

Loads target.py as module "target", runs every test_ function from tests_gen.py,
and prints the results as JSON after a marker line. Uses only the standard library.
"""
import contextlib
import io
import json
import os
import sys
import threading
import traceback
import types

MARKER = "__CRA_RESULTS__"
here = os.path.dirname(os.path.abspath(__file__))
repo_root = os.environ.get("REPO_ROOT")
if repo_root and os.path.isdir(repo_root):
    sys.path.insert(0, repo_root)  # lets the file import its sibling modules from the repo

# Minimal stand-in for pytest, so tests that use pytest.raises / pytest.approx still run without it.
try:
    import pytest  # noqa: F401
except ImportError:
    shim = types.ModuleType("pytest")

    class _Raises:
        def __init__(self, exc, match=None):
            self.exc, self.match, self.value = exc, match, None

        def __enter__(self):
            return self

        def __exit__(self, et, ev, tb):
            if et is None:
                raise AssertionError(f"DID NOT RAISE {self.exc}")
            if not issubclass(et, self.exc):
                return False
            self.value = ev
            return True

    def _approx(expected, rel=1e-6, abs=1e-12):  # noqa: A002
        class _A:
            def __eq__(self, other):
                return builtins_abs(other - expected) <= max(rel * builtins_abs(expected), abs)
        return _A()

    import builtins as _b
    builtins_abs = _b.abs
    shim.raises = lambda exc, match=None: _Raises(exc, match)
    shim.approx = _approx
    shim.fixture = lambda *a, **k: (a[0] if a and callable(a[0]) else (lambda f: f))
    shim.mark = type("M", (), {"__getattr__": lambda self, n: (lambda *a, **k: (a[0] if a and callable(a[0]) else (lambda f: f)))})()

    def _skip(reason=""):
        import unittest
        raise unittest.SkipTest(reason)
    shim.skip = _skip
    sys.modules["pytest"] = shim

results = []
module = types.ModuleType("target")
module.__file__ = os.path.join(here, "target.py")

try:
    with open(os.path.join(here, "target.py"), encoding="utf-8") as f:
        source = f.read()
    with contextlib.redirect_stdout(io.StringIO()):
        exec(compile(source, "target.py", "exec"), module.__dict__)
    sys.modules["target"] = module
    alias = os.environ.get("MODULE_NAME", "")
    if alias.isidentifier():
        sys.modules[alias] = module  # tests may write "from <file> import ..."
except Exception as e:  # noqa: BLE001
    kind = "environment" if isinstance(e, ImportError) else "error"
    results.append({"name": "load file", "ok": False, "error": f"{type(e).__name__}: {e}", "kind": kind})

# Tests run inside the module itself, so a test can patch module settings (for example DB_PATH)
# and the code under test sees the change.
namespace = module.__dict__
defined_by_file = set(namespace)
if not results:
    try:
        with open(os.path.join(here, "tests_gen.py"), encoding="utf-8") as f:
            exec(compile(f.read(), "tests_gen.py", "exec"), namespace)
    except Exception as e:  # noqa: BLE001
        results.append({"name": "load tests", "ok": False, "error": f"{type(e).__name__}: {e}", "kind": "test-error"})

def run_one(fn, box):
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            fn()
        box["ok"] = True
    except BaseException as e:  # noqa: BLE001
        box["exc"] = e


for name, fn in list(namespace.items()):
    if not (name.startswith("test_") and callable(fn)) or name in defined_by_file:
        continue
    box = {}
    worker = threading.Thread(target=run_one, args=(fn, box), daemon=True)
    worker.start()
    worker.join(3)
    if worker.is_alive():
        results.append({"name": name, "ok": False, "error": "Timeout: test ran longer than 3s"})
    elif box.get("ok"):
        results.append({"name": name, "ok": True, "error": ""})
    else:
        e = box.get("exc")
        if type(e).__name__ in ("SkipTest", "Skipped"):  # unittest.SkipTest / pytest.skip()
            results.append({"name": name, "ok": True, "error": f"skipped: {e}"[:200]})
        elif isinstance(e, AssertionError):
            results.append({"name": name, "ok": False, "error": "AssertionError: " + (str(e) or "assert failed")})
        else:
            tb = traceback.extract_tb(e.__traceback__)
            where = next((f"target.py line {fr.lineno}" for fr in reversed(tb) if fr.filename == "target.py"), "")
            msg = f"{type(e).__name__}: {e}"
            results.append({"name": name, "ok": False, "error": (msg + (f" ({where})" if where else ""))[:400]})

# write to the real stdout: a stuck test may still hold the redirect
sys.__stdout__.write("\n" + MARKER + json.dumps(results) + "\n")
sys.__stdout__.flush()
# exit code 1 when any test failed (do not wait for a test stuck in an infinite loop)
os._exit(1 if any(not r["ok"] for r in results) else 0)
