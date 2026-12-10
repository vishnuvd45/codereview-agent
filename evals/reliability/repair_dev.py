"""Development split of the automated-repair benchmark (core/repairs.py is written against this one)."""
from evals.reliability.repair_defs import abstain, fix

SQL_T, DIV_T = "Possible SQL injection vector through string-based query construction", "Division by zero on empty input"
SORT_T, SEC_T, RES_T = "Sort order is the opposite of what the function promises", "Hardcoded secret", "Connections are never closed"
BANDIT = {"agent": "Static: bandit", "severity": "critical"}
RULES, RUFF = {"agent": "Static: rules"}, {"agent": "Static: ruff", "severity": "low"}
SECRET = {"agent": "Static: rules", "severity": "high", "status": "supported"}

ORDERS_DB = '''
def _db():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE orders (id INTEGER, customer TEXT, total REAL)")
    db.executemany("INSERT INTO orders VALUES (?, ?, ?)", [(1, "ann", 9.5), (2, "bob", 3.0), (3, "o'neil", 7.0)])
    return db
'''
FAKE = '''
class FakeCursor:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchall(self):
        return [("row",)]

    def fetchone(self):
        return ("row",)


class FakeConnection:
    def __init__(self):
        self.cur = FakeCursor()

    def cursor(self):
        return self.cur
'''
CLOSING = '''
class Tracked:
    opened = []

    def __init__(self, real):
        self.real, self.closed = real, False
        Tracked.opened.append(self)

    def __getattr__(self, name):
        return getattr(self.real, name)

    def __iter__(self):
        return iter(self.real)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def close(self):
        self.closed = True
        self.real.close()
'''

SQL = [
fix("find_order", "sql", '''
import sqlite3


def find_order(db, order_id):
    query = f"SELECT * FROM orders WHERE id = {order_id}"
    return db.execute(query).fetchone()
''', "query = f", SQL_T, "values must be bound as parameters; the row for an existing id is returned", '''
import sqlite3


def find_order(db, order_id):
    query = "SELECT * FROM orders WHERE id = ?"
    return db.execute(query, (order_id,)).fetchone()
''', ORDERS_DB + '''
def test_existing():
    assert find_order(_db(), 2) == (2, "bob", 3.0)


def test_injection_is_data():
    assert find_order(_db(), "99 OR 1=1") is None
''', **BANDIT),
fix("find_by_customer", "sql", '''
import sqlite3


def find_by_customer(db: sqlite3.Connection, name: str):
    # customer names come from the search form
    sql = "SELECT id FROM orders WHERE customer = '" + name + "' ORDER BY id"
    cur = db.cursor()
    cur.execute(sql)
    return [r[0] for r in cur.fetchall()]
''', "sql = ", SQL_T, "values must be bound", '''
import sqlite3


def find_by_customer(db: sqlite3.Connection, name: str):
    # customer names come from the search form
    sql = "SELECT id FROM orders WHERE customer = ? ORDER BY id"
    cur = db.cursor()
    cur.execute(sql, (name,))
    return [r[0] for r in cur.fetchall()]
''', ORDERS_DB + '''
def test_rows():
    assert find_by_customer(_db(), "ann") == [1]


def test_quote_in_name():
    assert find_by_customer(_db(), "o'neil") == [3]


def test_injection():
    assert find_by_customer(_db(), "x' OR '1'='1") == []
''', **BANDIT),
fix("search_like", "sql", '''
import sqlite3


def search(db, text, limit=10):
    return db.execute(f"SELECT customer FROM orders WHERE customer LIKE '%{text}%' LIMIT {limit}").fetchall()
''', "LIKE", SQL_T, "values must be bound; the wildcards stay part of the value", '''
import sqlite3


def search(db, text, limit=10):
    return db.execute("SELECT customer FROM orders WHERE customer LIKE ? LIMIT ?", (f"%{text}%", limit)).fetchall()
''', ORDERS_DB + '''
def test_contains():
    assert search(_db(), "o") == [("bob",), ("o'neil",)]


def test_limit():
    assert len(search(_db(), "", 2)) == 2


def test_injection():
    assert search(_db(), "zz' OR 1=1 --") == []
''', **BANDIT),
fix("update_total", "sql", '''
import sqlite3


def set_total(db, order_id, total):
    """Store a new total for one order."""
    db.execute("UPDATE orders SET total = %s WHERE id = %s" % (total, order_id))
    db.commit()
''', "UPDATE", SQL_T, "values must be bound", '''
import sqlite3


def set_total(db, order_id, total):
    """Store a new total for one order."""
    db.execute("UPDATE orders SET total = ? WHERE id = ?", (total, order_id))
    db.commit()
''', ORDERS_DB + '''
def test_one_row():
    db = _db()
    set_total(db, 2, 4.5)
    assert db.execute("SELECT total FROM orders ORDER BY id").fetchall() == [(9.5,), (4.5,), (7.0,)]


def test_injection():
    db = _db()
    set_total(db, "1 OR 1=1", 0)
    assert db.execute("SELECT count(*) FROM orders WHERE total = 0").fetchone() == (0,)
''', **BANDIT),
fix("insert_format", "sql", '''
import sqlite3


class OrderStore:
    def __init__(self, db):
        self.db = db

    def add(self, order_id, customer, total):
        self.db.execute("INSERT INTO orders VALUES ({}, '{}', {})".format(order_id, customer, total))
        return order_id
''', "INSERT", SQL_T, "values must be bound", '''
import sqlite3


class OrderStore:
    def __init__(self, db):
        self.db = db

    def add(self, order_id, customer, total):
        self.db.execute("INSERT INTO orders VALUES (?, ?, ?)", (order_id, customer, total))
        return order_id
''', ORDERS_DB + '''
def test_add():
    s = OrderStore(_db())
    assert s.add(9, "d'arcy", 1.5) == 9
    assert s.db.execute("SELECT * FROM orders WHERE id = 9").fetchone() == (9, "d'arcy", 1.5)
''', **BANDIT),
fix("pg_login", "sql", '''
def connect(dsn):
    import psycopg2
    return psycopg2.connect(dsn)


def load_user(conn, email, active):
    cur = conn.cursor()
    query = f"""
        SELECT id, name
        FROM users
        WHERE email = '{email}' AND active = {active}
    """
    cur.execute(query)
    return cur.fetchone()
''', "query = f", SQL_T, "values must be bound with the driver's %s placeholder", '''
def connect(dsn):
    import psycopg2
    return psycopg2.connect(dsn)


def load_user(conn, email, active):
    cur = conn.cursor()
    query = """
        SELECT id, name
        FROM users
        WHERE email = %s AND active = %s
    """
    cur.execute(query, (email, active))
    return cur.fetchone()
''', FAKE + '''
def test_bound():
    c = FakeConnection()
    assert load_user(c, "a@b.c", True) == ("row",)
    [(sql, params)] = c.cur.calls
    assert tuple(params) == ("a@b.c", True) and sql.count("%s") == 2 and "a@b.c" not in sql and "'%s'" not in sql
''', **BANDIT),
fix("delete_expr", "sql", '''
import sqlite3


def purge(conn, days, now):
    cutoff = now - days * 86400
    with conn:
        conn.execute(f"DELETE FROM log WHERE ts < {cutoff} AND level != '{'error'}'")
''', "DELETE", SQL_T, "values must be bound", '''
import sqlite3


def purge(conn, days, now):
    cutoff = now - days * 86400
    with conn:
        conn.execute("DELETE FROM log WHERE ts < ? AND level != ?", (cutoff, "error"))
''', '''
def test_purge():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE log (ts INTEGER, level TEXT)")
    db.executemany("INSERT INTO log VALUES (?, ?)", [(10, "info"), (10, "error"), (900000, "info")])
    purge(db, 1, 86500)
    assert db.execute("SELECT ts, level FROM log ORDER BY ts, level").fetchall() == [(10, "error"), (900000, "info")]


def test_text_is_bound():
    assert 'f"DELETE' not in SRC()
''', **BANDIT),
fix("keeps_existing_params", "sql", '''
import sqlite3


def totals(db, customer, minimum):
    return db.execute(f"SELECT id FROM orders WHERE customer = ? AND total > {minimum}", (customer,)).fetchall()
''', "SELECT", SQL_T, "values must be bound, existing parameters keep their order", '''
import sqlite3


def totals(db, customer, minimum):
    return db.execute("SELECT id FROM orders WHERE customer = ? AND total > ?", (customer, minimum)).fetchall()
''', ORDERS_DB + '''
def test_rows():
    assert totals(_db(), "ann", 1) == [(1,)] and totals(_db(), "ann", 50) == []


def test_injection():
    assert totals(_db(), "ann", "100 OR 1=1") == []
''', **BANDIT),
abstain("table_name", "sql", '''
import sqlite3


def dump(db, table):
    return db.execute(f"SELECT * FROM {table}").fetchall()
''', "SELECT", SQL_T, "a table name cannot be bound as a parameter; it needs an allow-list only the owner knows", **BANDIT),
abstain("order_by", "sql", '''
import sqlite3


def listing(db, column, direction):
    query = f"SELECT id, total FROM orders ORDER BY {column} {direction}"
    return db.execute(query).fetchall()
''', "query = f", SQL_T, "column names and sort direction cannot be bound", **BANDIT),
abstain("where_fragment", "sql", '''
import sqlite3


def query_orders(db, filters):
    where = " AND ".join(filters)
    return db.execute("SELECT * FROM orders WHERE " + where).fetchall()
''', "SELECT", SQL_T, "the caller passes SQL fragments; the interface has to change", **BANDIT),
abstain("in_list", "sql", '''
import sqlite3


def by_ids(db, ids):
    joined = ",".join(str(i) for i in ids)
    return db.execute(f"SELECT * FROM orders WHERE id IN ({joined})").fetchall()
''', "SELECT", SQL_T, "a joined list cannot be bound to one placeholder: binding it silently returns no rows", **BANDIT),
]

DIV = [
fix("average_order", "divzero", '''
def average_order(totals):
    """Return the average order value, or 0 for an empty list."""
    return sum(totals) / len(totals)
''', "return sum", DIV_T, "docstring: 0 for an empty list", '''
def average_order(totals):
    """Return the average order value, or 0 for an empty list."""
    if not totals:
        return 0
    return sum(totals) / len(totals)
''', '''
def test_nonempty():
    assert average_order([10, 20, 60]) == 30 and average_order([7]) == 7


def test_empty():
    assert average_order([]) == 0
''', tests='''
def test_average():
    assert average_order([10, 20, 30]) == 20


def test_average_order_empty():
    assert average_order([]) == 0
''', **RULES),
abstain("average_undocumented", "divzero", '''
def average_order(totals):
    return sum(totals) / len(totals)
''', "return sum", DIV_T, "nothing says what an empty list should give: 0, None or an error", tests='''
def test_average_order_empty():
    assert average_order([]) == 0
''', **RULES),
fix("mean_raises", "divzero", '''
def mean(values):
    """Arithmetic mean of values.

    Raises:
        ValueError: if values is empty.
    """
    total = 0.0
    for v in values:
        total += v
    return total / len(values)
''', "return total", DIV_T, "docstring: ValueError when values is empty", '''
def mean(values):
    """Arithmetic mean of values."""
    if not values:
        raise ValueError("values must not be empty")
    total = 0.0
    for v in values:
        total += v
    return total / len(values)
''', '''
def test_mean():
    assert mean([1, 2, 6]) == 3


def test_empty():
    with pytest.raises(ValueError):
        mean([])


def test_empty_tuple():
    with pytest.raises(ValueError):
        mean(())
''', tests='''
def test_mean_empty():
    with pytest.raises(ValueError):
        mean([])
''', **RULES),
fix("rating_none", "divzero", '''
class Product:
    def __init__(self, name, ratings=()):
        self.name = name
        self.ratings = list(ratings)


def average_rating(ratings):
    """Average of the ratings rounded to one decimal. Returns None for an empty list."""
    count = len(ratings)
    avg = sum(ratings) / count
    return round(avg, 1)
''', "avg = sum", DIV_T, "docstring: None for an empty list", '''
def average_rating(ratings):
    """Average of the ratings rounded to one decimal. Returns None for an empty list."""
    if not ratings:
        return None
    return round(sum(ratings) / len(ratings), 1)
''', '''
def test_values():
    assert average_rating([5, 4, 4]) == 4.3


def test_empty():
    assert average_rating([]) is None
''', tests='''
def test_average_rating_empty():
    assert average_rating([]) is None
''', **RULES),
fix("ratio_zero", "divzero", '''
def conversion_rate(orders, visits):
    """Return orders per visit as a percentage. Returns 0.0 if visits is zero."""
    return round(100 * orders / visits, 2)
''', "return round", "Division by zero", "docstring: 0.0 when visits is zero", '''
def conversion_rate(orders, visits):
    """Return orders per visit as a percentage. Returns 0.0 if visits is zero."""
    if visits == 0:
        return 0.0
    return round(100 * orders / visits, 2)
''', '''
def test_rate():
    assert conversion_rate(1, 3) == 33.33 and conversion_rate(0, 5) == 0


def test_no_visits():
    assert conversion_rate(4, 0) == 0.0
''', tests='''
def test_rate_without_visits():
    assert conversion_rate(0, 0) == 0.0
'''),
abstain("ratio_undocumented", "divzero", '''
def price_ratio(current, previous):
    """Return current divided by previous."""
    return current / previous
''', "return current", "Division by zero", "the result for previous == 0 is a business decision", status="supported"),
abstain("divzero_by_design", "divzero", '''
def per_head(total, guests):
    """Split the bill.

    Raises ZeroDivisionError if guests is zero.
    """
    return total / guests
''', "return total", "Division by zero", "the documentation promises exactly this exception", status="supported"),
]

SORT = [
fix("top_customers", "sort", '''
def top_customers(orders, n=3):
    """Return the n customers who spent the most."""
    totals = {}
    for o in orders:
        totals[o["customer"]] = totals.get(o["customer"], 0) + o["total"]
    ranked = sorted(totals.items(), key=lambda kv: kv[1])
    return [name for name, _ in ranked[:n]]
''', "ranked = sorted", SORT_T, "docstring: the customers who spent the most", '''
def top_customers(orders, n=3):
    """Return the n customers who spent the most."""
    totals = {}
    for o in orders:
        totals[o["customer"]] = totals.get(o["customer"], 0) + o["total"]
    ranked = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)
    return [name for name, _ in ranked[:n]]
''', '''
O = [{"customer": c, "total": t} for c, t in [("a", 1), ("b", 9), ("c", 5), ("d", 7), ("a", 3)]]


def test_descending():
    assert top_customers(O) == ["b", "d", "c"]


def test_respects_n():
    assert top_customers(O, 1) == ["b"] and top_customers(O, n=0) == [] and len(top_customers(O, 10)) == 4
''', **RULES),
fix("cheapest", "sort", '''
def cheapest(products, n):
    """Return the n products with the lowest price."""
    return sorted(
        products,
        key=lambda p: p["price"],
        reverse=True,
    )[:n]
''', "return sorted(", SORT_T, "docstring: the lowest price", '''
def cheapest(products, n):
    """Return the n products with the lowest price."""
    return sorted(
        products,
        key=lambda p: p["price"],
    )[:n]
''', '''
def test_lowest():
    items = [{"price": 5}, {"price": 2}, {"price": 9}]
    assert cheapest(items, 2) == [{"price": 2}, {"price": 5}]
''', **RULES),
fix("latest_posts", "sort", '''
from operator import itemgetter


class Blog:
    def __init__(self, posts):
        self.posts = posts

    def latest(self, count=5):
        """Return the newest posts first, at most count."""
        ordered = sorted(self.posts, key=itemgetter("date"))
        return ordered[:count]
''', "ordered = sorted", SORT_T, "docstring: newest first", '''
from operator import itemgetter


class Blog:
    def __init__(self, posts):
        self.posts = posts

    def latest(self, count=5):
        """Return the newest posts first, at most count."""
        ordered = sorted(self.posts, key=itemgetter("date"), reverse=True)
        return ordered[:count]
''', '''
def test_newest():
    b = Blog([{"date": "2024-01-02"}, {"date": "2025-03-01"}, {"date": "2023-05-05"}])
    assert [p["date"] for p in b.latest(2)] == ["2025-03-01", "2024-01-02"]
''', **RULES),
abstain("sort_unclear", "sort", '''
def ranking(scores, n):
    """Return the first n scores in ranking order."""
    return sorted(scores)[:n]
''', "return sorted", "Wrong sort order", "the documentation does not say whether a low or a high score ranks first", status="supported"),
]

IMPORTS = [
fix("unused_os", "unused_import", '''
import os
import json


def load(text):
    return json.loads(text)
''', "import os", "Unused import 'os'", "never used", '''
import json


def load(text):
    return json.loads(text)
''', '''
def test_load():
    assert load("[1]") == [1]


def test_gone():
    assert "import os" not in SRC() and "import json" in SRC()
''', **RUFF),
fix("unused_one_of_many", "unused_import", '''
from typing import Dict, List, Optional  # typing helpers


def first(items: List[int]) -> Optional[int]:
    return items[0] if items else None
''', "from typing", "Unused import 'Dict'", "only Dict is unused", '''
from typing import List, Optional  # typing helpers


def first(items: List[int]) -> Optional[int]:
    return items[0] if items else None
''', '''
def test_first():
    assert first([4, 5]) == 4 and first([]) is None


def test_gone():
    assert "Dict" not in SRC() and "typing helpers" in SRC()
''', **RUFF),
fix("unused_multiline", "unused_import", '''
from collections import (
    Counter,
    OrderedDict,
    defaultdict,
)


def count(words):
    c = defaultdict(int)
    for w in words:
        c[w] += 1
    return dict(c) == dict(Counter(words)), dict(c)
''', "    OrderedDict,", "Unused import 'OrderedDict'", "never used", '''
from collections import (
    Counter,
    defaultdict,
)


def count(words):
    c = defaultdict(int)
    for w in words:
        c[w] += 1
    return dict(c) == dict(Counter(words)), dict(c)
''', '''
def test_count():
    assert count(["a", "b", "a"]) == (True, {"a": 2, "b": 1})


def test_gone():
    assert "OrderedDict" not in SRC()
''', **RUFF),
fix("unused_alias", "unused_import", '''
import datetime as dt, math as m


def area(r):
    return m.pi * r * r
''', "import datetime", "Unused import 'dt'", "never used", '''
import math as m


def area(r):
    return m.pi * r * r
''', '''
def test_area():
    assert round(area(1), 3) == 3.142


def test_gone():
    assert "datetime" not in SRC()
''', **RUFF),
abstain("init_reexport", "unused_import", '''
"""Public interface of the package."""
from shop.orders import OrderService
''', "OrderService", "Unused import 'OrderService'", "an import in __init__.py is the public interface of the package",
        filename="shop/__init__.py", **RUFF),
abstain("availability_check", "unused_import", '''
try:
    import orjson
    FAST_JSON = True
except ImportError:
    FAST_JSON = False
''', "import orjson", "Unused import 'orjson'", "the import is an availability check", **RUFF),
abstain("side_effect_import", "unused_import", '''
import handlers  # registers all event handlers on import


def start(app):
    return app.run()
''', "import handlers", "Unused import 'handlers'", "imported for its side effects", **RUFF),
]

CRED = [
fix("api_key", "credentials", '''
import json

API_KEY = "k7Fq29xLm4Tz8QwP"


def headers():
    return json.dumps({"Authorization": API_KEY})
''', "API_KEY = ", SEC_T, "the value must come from the environment, no fallback", '''
import json
import os

API_KEY = os.environ["API_KEY"]


def headers():
    return json.dumps({"Authorization": API_KEY})
''', '''
def test_from_environment():
    assert headers() == '{"Authorization": "from-env-1"}'


def test_gone():
    assert "k7Fq29xLm4Tz8QwP" not in SRC() and "getenv(" not in SRC()
''', env={"API_KEY": "from-env-1"}, **SECRET),
fix("getenv_fallback", "credentials", '''
"""Settings."""
import os

DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PASSWORD = os.getenv("DB_PASSWORD", "Zx81-kestrel-77")


def dsn():
    return f"{DB_HOST}:{DB_PASSWORD}"
''', "DB_PASSWORD = ", SEC_T, "no insecure fallback", '''
"""Settings."""
import os

DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PASSWORD = os.environ["DB_PASSWORD"]


def dsn():
    return f"{DB_HOST}:{DB_PASSWORD}"
''', '''
def test_dsn():
    assert dsn() == "localhost:pw-from-env"


def test_gone():
    assert "kestrel" not in SRC() and 'getenv("DB_HOST", "localhost")' in SRC()


def test_required():
    import os
    import subprocess
    import sys
    env = {k: v for k, v in os.environ.items() if k != "DB_PASSWORD"}
    assert subprocess.run([sys.executable, "target.py"], env=env, capture_output=True).returncode != 0
''', env={"DB_PASSWORD": "pw-from-env"}, **SECRET),
fix("class_secret", "credentials", '''
from dataclasses import dataclass


@dataclass
class Signer:
    name: str
    secret_key = "9fJ3kQ0vB7yT2mXc"

    def sign(self, text):
        return f"{self.name}:{text}:{self.secret_key}"
''', "secret_key = ", SEC_T, "the value must come from the environment", '''
import os
from dataclasses import dataclass


@dataclass
class Signer:
    name: str
    secret_key = os.environ["SECRET_KEY"]

    def sign(self, text):
        return f"{self.name}:{text}:{self.secret_key}"
''', '''
def test_sign():
    assert Signer("a").sign("b") == "a:b:env-secret"


def test_gone():
    assert "9fJ3kQ0vB7yT2mXc" not in SRC()
''', env={"SECRET_KEY": "env-secret"}, **SECRET),
fix("keyword_password", "credentials", '''
import sqlite3


def make_client(factory, user):
    return factory(user=user, password="T7w-granite-55", retries=3)
''', "return factory", SEC_T, "the value must come from the environment", '''
import os
import sqlite3


def make_client(factory, user):
    return factory(user=user, password=os.environ["PASSWORD"], retries=3)
''', '''
def test_client():
    assert make_client(dict, "ann") == {"user": "ann", "password": "env-pw", "retries": 3}


def test_gone():
    assert "granite" not in SRC()
''', env={"PASSWORD": "env-pw"}, **SECRET),
fix("default_parameter", "credentials", '''
def connect(host, token="q8Lr52nVx9Wd"):
    """Return the connection settings."""
    return {"host": host, "token": token}
''', "def connect", "Possible hardcoded password: 'q8Lr52nVx9Wd'", "the value must come from the environment; callers may still pass a token", '''
import os


def connect(host, token=None):
    """Return the connection settings."""
    if token is None:
        token = os.environ["TOKEN"]
    return {"host": host, "token": token}
''', '''
def test_environment():
    assert connect("h") == {"host": "h", "token": "env-token"}


def test_explicit():
    assert connect("h", "mine")["token"] == "mine" and connect("h", token="t2")["token"] == "t2"


def test_gone():
    assert "q8Lr52nVx9Wd" not in SRC()
''', env={"TOKEN": "env-token"}, agent="Static: bandit", severity="high", status="confirmed"),
fix("secret_used_twice", "credentials", '''
from __future__ import annotations

JWT_SECRET = "pL5-otter-canyon-19"


def issue(user):
    return f"{user}.{JWT_SECRET}"


def check(token):
    return token.endswith("pL5-otter-canyon-19")
''', "JWT_SECRET = ", SEC_T, "no copy of the value may stay in the file", '''
from __future__ import annotations

import os

JWT_SECRET = os.environ["JWT_SECRET"]


def issue(user):
    return f"{user}.{JWT_SECRET}"


def check(token):
    return token.endswith(JWT_SECRET)
''', '''
def test_round_trip():
    assert check(issue("ann")) and issue("ann") == "ann.s3" and not check("ann.other")


def test_gone():
    assert "otter" not in SRC()
''', env={"JWT_SECRET": "s3"}, **SECRET),
abstain("token_url", "credentials", '''
TOKEN_URL = "https://login.shop.test/oauth/token"


def token_url():
    return TOKEN_URL
''', "TOKEN_URL = ", SEC_T, "the value is an address, not a credential", **SECRET),
abstain("field_name", "credentials", '''
PASSWORD_FIELD = "user_password"


def read(form):
    return form[PASSWORD_FIELD]
''', "PASSWORD_FIELD = ", SEC_T, "the value is the name of a form field", **SECRET),
abstain("test_fixture", "credentials", '''
from app import login

TEST_PASSWORD = "dummy-Pass-123"


def test_login():
    assert login("ann", TEST_PASSWORD)
''', "TEST_PASSWORD = ", SEC_T, "dummy credentials in a test file", filename="tests/test_login.py", **SECRET),
]

BOUND = [
fix("discount_limit", "boundary", '''
def apply_discount(price, percent):
    """Return price reduced by percent percent.

    Raises ValueError if percent is greater than 100.
    """
    if percent >= 100:
        raise ValueError("percent must be <= 100")
    return price - price * percent / 100
''', "if percent >= 100", "Off-by-one: 100 percent is rejected", "docstring: only above 100", '''
def apply_discount(price, percent):
    """Return price reduced by percent percent."""
    if percent > 100:
        raise ValueError("percent must be <= 100")
    return price - price * percent / 100
''', '''
def test_limit():
    assert apply_discount(60, 100) == 0 and apply_discount(50, 10) == 45


def test_above():
    with pytest.raises(ValueError):
        apply_discount(50, 100.5)
''', tests='''
def test_full_discount():
    assert apply_discount(80, 100) == 0


def test_over_100():
    with pytest.raises(ValueError):
        apply_discount(80, 120)
'''),
fix("negative_amount", "boundary", '''
def deposit(account, amount):
    """Add amount to the account and return the new balance.

    :raises ValueError: if amount is not positive
    """
    account["balance"] += amount
    return account["balance"]
''', "account[\"balance\"] += amount", "'amount' is never validated", "docstring: ValueError when not positive", '''
def deposit(account, amount):
    """Add amount to the account and return the new balance."""
    if amount <= 0:
        raise ValueError("amount must be positive")
    account["balance"] += amount
    return account["balance"]
''', '''
def test_ok():
    a = {"balance": 5}
    assert deposit(a, 3) == 8 and a == {"balance": 8}


def test_rejected_without_change():
    a = {"balance": 5}
    for bad in (0, -2):
        with pytest.raises(ValueError):
            deposit(a, bad)
    assert a == {"balance": 5}
''', tests='''
def test_deposit_negative():
    with pytest.raises(ValueError):
        deposit({"balance": 10}, -5)


def test_deposit():
    assert deposit({"balance": 10}, 5) == 15
''', **RULES),
fix("insufficient", "boundary", '''
class InsufficientStock(Exception):
    pass


def reserve(stock, quantity):
    """Return what is left of stock after reserving quantity.

    Raises InsufficientStockError when quantity is greater than stock.
    """
    return stock - quantity


InsufficientStockError = InsufficientStock
''', "return stock - quantity", "No check that the stock is sufficient", "docstring", '''
class InsufficientStock(Exception):
    pass


def reserve(stock, quantity):
    """Return what is left of stock after reserving quantity."""
    if quantity > stock:
        raise InsufficientStockError("quantity must not be greater than stock")
    return stock - quantity


InsufficientStockError = InsufficientStock
''', '''
def test_left():
    assert reserve(5, 5) == 0 and reserve(5, 2) == 3


def test_too_many():
    with pytest.raises(InsufficientStockError):
        reserve(5, 6)
''', tests='''
def test_reserve_too_many():
    with pytest.raises(InsufficientStockError):
        reserve(1, 4)
''', **RULES),
fix("range_plus_one", "boundary", '''
def running_total(values):
    """Return the running totals of values, one per value."""
    out, total = [], 0
    for i in range(len(values) + 1):
        total += values[i]
        out.append(total)
    return out
''', "range(len(values) + 1)", "Off-by-one: loop index runs past the end of the list", "docstring: one total per value", '''
def running_total(values):
    """Return the running totals of values, one per value."""
    out, total = [], 0
    for i in range(len(values)):
        total += values[i]
        out.append(total)
    return out
''', '''
def test_totals():
    assert running_total([1, 2, 3]) == [1, 3, 6] and running_total([]) == []
''', tests='''
def test_running_total():
    assert running_total([2, 2]) == [2, 4]
'''),
fix("last_item", "boundary", '''
def last(items):
    """Return the last item."""
    return items[len(items)]
''', "return items", "Off-by-one: index equals the length of the list", "docstring: the last item", '''
def last(items):
    """Return the last item."""
    return items[len(items) - 1]
''', '''
def test_last():
    assert last([1, 2, 3]) == 3 and last("ab") == "b"
''', tests='''
def test_last_item():
    assert last([4, 8]) == 8
'''),
abstain("amount_undocumented", "boundary", '''
def transfer(source, target, amount):
    source["balance"] -= amount
    target["balance"] += amount
''', "source[\"balance\"] -= amount", "'amount' is never validated", "no document says which amounts are allowed or how to reject them",
        **RULES),
]

RES = [
fix("read_config", "resource", '''
import json


def read_config(path):
    f = open(path)
    data = json.load(f)
    return data.get("name", "")
''', "f = open", RES_T, "the file must be closed on every path", '''
import json


def read_config(path):
    with open(path) as f:
        data = json.load(f)
    return data.get("name", "")
''', CLOSING + '''
_open = open


def test_value_and_closed():
    with _open("c.json", "w") as f:
        f.write('{"name": "x"}')
    globals()["open"] = lambda *a, **k: Tracked(_open(*a, **k))
    Tracked.opened.clear()
    assert read_config("c.json") == "x"
    assert Tracked.opened and all(t.closed for t in Tracked.opened)


def test_closed_after_an_error():
    with _open("bad.json", "w") as f:
        f.write("{")
    globals()["open"] = lambda *a, **k: Tracked(_open(*a, **k))
    Tracked.opened.clear()
    with pytest.raises(ValueError):
        read_config("bad.json")
    assert Tracked.opened and all(t.closed for t in Tracked.opened)
''', **RULES),
fix("sqlite_rows", "resource", '''
import sqlite3


def customer_names(path):
    """Return all customer names in order."""
    conn = sqlite3.connect(path)
    rows = conn.execute("SELECT name FROM customers ORDER BY name").fetchall()
    return [r[0] for r in rows]
''', "conn = sqlite3", RES_T, "the connection must be closed (sqlite3's own `with` does not close it)", '''
import sqlite3
from contextlib import closing


def customer_names(path):
    """Return all customer names in order."""
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("SELECT name FROM customers ORDER BY name").fetchall()
        return [r[0] for r in rows]
''', CLOSING + '''
def test_rows_and_closed():
    db = sqlite3.connect("shop.db")
    db.execute("CREATE TABLE IF NOT EXISTS customers (name TEXT)")
    db.execute("DELETE FROM customers")
    db.executemany("INSERT INTO customers VALUES (?)", [("bo",), ("al",)])
    db.commit()
    db.close()
    real = sqlite3.connect
    sqlite3.connect = lambda *a, **k: Tracked(real(*a, **k))
    try:
        assert customer_names("shop.db") == ["al", "bo"]
    finally:
        sqlite3.connect = real
    assert Tracked.opened and all(t.closed for t in Tracked.opened)
''', **RULES),
fix("inline_read", "resource", '''
def word_count(path):
    return len(open(path, encoding="utf-8").read().split())
''', "return len(open", "File is never closed", "the file must be closed", '''
def word_count(path):
    with open(path, encoding="utf-8") as f:
        return len(f.read().split())
''', CLOSING + '''
_open = open


def test_count_and_closed():
    with _open("w.txt", "w") as f:
        f.write("a b  c")
    globals()["open"] = lambda *a, **k: Tracked(_open(*a, **k))
    assert word_count("w.txt") == 3
    assert Tracked.opened and all(t.closed for t in Tracked.opened)
'''),
abstain("returned_handle", "resource", '''
def open_log(path):
    """Open the log for appending. The caller closes it."""
    handle = open(path, "a")
    handle.write("--- start\\n")
    return handle
''', "handle = open", RES_T, "the caller owns the file", **RULES),
abstain("stored_on_self", "resource", '''
class Writer:
    def __init__(self, path):
        self.out = open(path, "w")

    def write(self, text):
        self.out.write(text)
''', "self.out = open", RES_T, "the object owns the file; it needs a close method and changes in its callers", **RULES),
abstain("lazy_rows", "resource", '''
import csv


def rows(path):
    f = open(path, newline="")
    return csv.reader(f)
''', "f = open", RES_T, "the result is read lazily after the function returns: closing here breaks every caller", **RULES),
]

OTHER = [
fix("js_secret", "other", '''
const crypto = require("node:crypto");
const SIGNING_SECRET = "v3-falcon-ridge-88";

function sign(text) {
  return crypto.createHmac("sha256", SIGNING_SECRET).update(text).digest("hex");
}
module.exports = { sign };
''', "const SIGNING_SECRET", SEC_T, "the value must come from the environment", '''
const crypto = require("node:crypto");
const SIGNING_SECRET = process.env.SIGNING_SECRET;
if (!SIGNING_SECRET) throw new Error("SIGNING_SECRET is not set");

function sign(text) {
  return crypto.createHmac("sha256", SIGNING_SECRET).update(text).digest("hex");
}
module.exports = { sign };
''', '''
test("signs with the environment's value", () => {
  const want = require("node:crypto").createHmac("sha256", "env-value").update("a").digest("hex");
  assert.strictEqual(sign("a"), want);
});
''', filename="sign.js", language="javascript", env={"SIGNING_SECRET": "env-value"}, **SECRET),
fix("yaml_load", "other", '''
import yaml


def parse(text):
    return yaml.load(text, Loader=yaml.Loader)
''', "return yaml.load", "Use of unsafe yaml load", "only plain data may be built from the text", '''
import yaml


def parse(text):
    return yaml.safe_load(text)
''', '''
def test_data():
    assert parse("a: [1, 2]") == {"a": [1, 2]}


def test_no_objects():
    with pytest.raises(yaml.YAMLError):
        parse("!!python/object/apply:os.getcwd []")
''', agent="Static: bandit", severity="high"),
]

GATE = [
abstain("unverified_sql", "gate", '''
def find(db, name):
    return db.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()
''', "SELECT", "Possible injection", "the finding is not proven", status="unverified", agent="Security", severity="high"),
abstain("unverified_logic", "gate", '''
def total(items):
    return sum(i["price"] for i in items)
''', "return sum", "Tax is not included in the total", "the finding is an unproven opinion", status="unverified"),
abstain("rejected_finding", "gate", '''
def area(w, h):
    return w * h
''', "return w", "Wrong formula", "the verifier rejected the finding", status="rejected"),
]

REPAIRS = SQL + DIV + SORT + IMPORTS + CRED + BOUND + RES + OTHER + GATE
