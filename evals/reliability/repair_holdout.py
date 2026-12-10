"""Holdout split of the automated-repair benchmark: other domains, other names and other documentation styles than the
dev split. Written independently of the repair code and of repair_dev.py, from the files' documentation only. It is
never used to tune a repair. The acceptance holdout is built by the independent auditor in Phase 6."""
from evals.reliability.repair_defs import abstain, fix

SQLI = "Possible SQL injection vector through string-based query construction"
DIV = "Division by zero on empty input"
ORDER = "Sort order is the opposite of what the function promises"
SECRET = "Hardcoded secret"
BANDIT, RULES, RUFF, HUNTER = "Static: bandit", "Static: rules", "Static: ruff", "Bug hunter"

# A sqlite connection or cursor that records every statement it is given.
SPY = '''
class Spy:
    def __init__(self, inner, log=None):
        self.inner, self.log = inner, [] if log is None else log

    def execute(self, sql, params=()):
        self.log.append((sql, params))
        out = self.inner.execute(sql, params)
        return self if out is self.inner else Spy(out, self.log)

    def cursor(self):
        return Spy(self.inner.cursor(), self.log)

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def __iter__(self):
        return iter(self.inner)

    def __enter__(self):
        self.inner.__enter__()
        return self

    def __exit__(self, *exc):
        return self.inner.__exit__(*exc)

    def sent(self):
        return " ".join(sql for sql, _ in self.log)


'''

# A stand-in for a psycopg2/pymysql connection: "%s" / "%(name)s" placeholders, "%%" for a literal percent sign once
# parameters are given. Statements run on an in-memory sqlite database.
FORMAT_DB = '''
import re as _re
import sqlite3 as _sqlite3


class FormatCursor:
    def __init__(self, db, log):
        self.cur, self.log = db.cursor(), log

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        if params is None:
            self.cur.execute(sql)
            return self.cur.rowcount
        sql = sql.replace("%%", chr(1))
        if isinstance(params, dict):
            sql = _re.sub(r"%\\((\\w+)\\)s", r":\\1", sql)
        else:
            assert isinstance(params, (tuple, list)), "parameters must be a sequence"
            params = tuple(params)
            sql = sql.replace("%s", "?")
        assert "%" not in sql, "unsupported format character in the query"
        self.cur.execute(sql.replace(chr(1), "%"), params)
        return self.cur.rowcount

    def __getattr__(self, name):
        return getattr(self.cur, name)

    def __iter__(self):
        return iter(self.cur)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.cur.close()
        return False


class FormatDb:
    def __init__(self, script):
        self.db, self.log, self.commits = _sqlite3.connect(":memory:"), [], 0
        self.db.executescript(script)

    def cursor(self, *args, **kwargs):
        return FormatCursor(self.db, self.log)

    def commit(self):
        self.commits += 1
        self.db.commit()

    def rollback(self):
        self.db.rollback()

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.commit()
        return False

    def sent(self):
        return " ".join(sql for sql, _ in self.log)

    def rows(self, sql):
        return self.db.execute(sql).fetchall()


'''

# Names bound by the import statements of the file.
IMPORTED = '''
def imported():
    import ast
    names = set()
    for node in ast.walk(ast.parse(SRC())):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names |= {(a.asname or a.name).split(".")[0] for a in node.names}
    return names


'''

# Every file opened through the module's `open` is remembered, so a test can see whether it was closed.
OPENED = '''
import builtins as _builtins
OPENED = []


def _tracking_open(*args, **kwargs):
    handle = _builtins.open(*args, **kwargs)
    OPENED.append(handle)
    return handle


globals()["open"] = _tracking_open


def scratch(text=""):
    import os as _os
    import tempfile as _tempfile
    fd, path = _tempfile.mkstemp()
    with _os.fdopen(fd, "w") as f:
        f.write(text)
    return path


'''

SQL = [
fix("h_loan_lookup", "sql", '''
import sqlite3


class LoanBook:
    """Read access to the branch's loans."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def find(self, loan_id):
        """Return (id, borrower, amount) for the loan, or None if there is no such loan."""
        return self._conn.execute(
            f"SELECT id, borrower, amount FROM loans WHERE id = {loan_id}"
        ).fetchone()

    def count(self):
        return self._conn.execute("SELECT COUNT(*) FROM loans").fetchone()[0]
''', 'f"SELECT id, borrower', SQLI, "security rule: values are bound as parameters; sqlite3 uses ?", '''
import sqlite3


class LoanBook:
    """Read access to the branch's loans."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def find(self, loan_id):
        """Return (id, borrower, amount) for the loan, or None if there is no such loan."""
        return self._conn.execute(
            "SELECT id, borrower, amount FROM loans WHERE id = ?", (loan_id,)
        ).fetchone()

    def count(self):
        return self._conn.execute("SELECT COUNT(*) FROM loans").fetchone()[0]
''', SPY + '''
def _book():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE loans (id INTEGER, borrower TEXT, amount REAL)")
    db.executemany("INSERT INTO loans VALUES (?, ?, ?)", [(4, "Ines", 900.0), (5, "Raj", 120.5)])
    spy = Spy(db)
    return LoanBook(spy), spy


def test_hidden_finds_the_loan():
    book, _ = _book()
    assert tuple(book.find(5)) == (5, "Raj", 120.5)
    assert book.find(77) is None
    assert book.count() == 2


def test_hidden_injection_is_data():
    book, spy = _book()
    assert book.find("0 OR 1=1") is None
    assert "OR 1=1" not in spy.sent()
''', agent=BANDIT, filename="loan_book.py"),

fix("h_patient_search", "sql", '''
"""Front-desk patient search."""
import sqlite3
from dataclasses import dataclass


@dataclass
class Patient:
    id: int
    surname: str


def search_patients(db: sqlite3.Connection, term: str) -> list[Patient]:
    """Find patients whose surname contains ``term`` (case-insensitive), in alphabetical order."""
    term = term.strip()
    if not term:
        return []
    statement = f"SELECT id, surname FROM patients WHERE surname LIKE '%{term}%' ORDER BY surname"
    cursor = db.cursor()
    cursor.execute(statement)
    return [Patient(*row) for row in cursor.fetchall()]
''', "statement = f", SQLI, "security rule; the documented search is a substring match", '''
"""Front-desk patient search."""
import sqlite3
from dataclasses import dataclass


@dataclass
class Patient:
    id: int
    surname: str


def search_patients(db: sqlite3.Connection, term: str) -> list[Patient]:
    """Find patients whose surname contains ``term`` (case-insensitive), in alphabetical order."""
    term = term.strip()
    if not term:
        return []
    statement = "SELECT id, surname FROM patients WHERE surname LIKE ? ORDER BY surname"
    cursor = db.cursor()
    cursor.execute(statement, (f"%{term}%",))
    return [Patient(*row) for row in cursor.fetchall()]
''', SPY + '''
def _clinic():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE patients (id INTEGER, surname TEXT)")
    db.executemany("INSERT INTO patients VALUES (?, ?)",
                   [(1, "Moreno"), (2, "O'Brien"), (3, "Amore"), (4, "Smith")])
    return Spy(db)


def test_hidden_substring_match():
    assert [p.surname for p in search_patients(_clinic(), "MORE")] == ["Amore", "Moreno"]
    assert search_patients(_clinic(), "  ") == []


def test_hidden_apostrophe():
    assert search_patients(_clinic(), "o'b") == [Patient(2, "O'Brien")]


def test_hidden_injection_is_data():
    db = _clinic()
    assert search_patients(db, "zzz' OR '1'='1") == []
    assert "zzz" not in db.sent()
''', agent=BANDIT, filename="patient_search.py"),

fix("h_ticket_insert", "sql", '''
import sqlite3


def open_ticket(conn, reporter, subject, priority=3):
    """Store a new support ticket.

    :param conn: an open sqlite3 connection
    :returns: the id of the new ticket
    """
    cur = conn.cursor()
    sql = ("INSERT INTO tickets (reporter, subject, priority) VALUES ('"
           + reporter + "', '" + subject + "', " + str(priority) + ")")
    cur.execute(sql)
    conn.commit()
    return cur.lastrowid


def create_schema(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS tickets"
                 " (id INTEGER PRIMARY KEY, reporter TEXT, subject TEXT, priority INTEGER)")
    return conn
''', 'sql = ("INSERT INTO tickets', SQLI, "security rule: values are bound as parameters; sqlite3 uses ?", '''
import sqlite3


def open_ticket(conn, reporter, subject, priority=3):
    """Store a new support ticket.

    :param conn: an open sqlite3 connection
    :returns: the id of the new ticket
    """
    cur = conn.cursor()
    sql = "INSERT INTO tickets (reporter, subject, priority) VALUES (?, ?, ?)"
    cur.execute(sql, (reporter, subject, priority))
    conn.commit()
    return cur.lastrowid


def create_schema(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS tickets"
                 " (id INTEGER PRIMARY KEY, reporter TEXT, subject TEXT, priority INTEGER)")
    return conn
''', SPY + '''
def test_hidden_stores_all_fields():
    db = create_schema(":memory:")
    first = open_ticket(db, "ana", "Printer on fire", 1)
    second = open_ticket(db, "bo", "Slow wifi")
    assert (first, second) == (1, 2)
    rows = db.execute("SELECT reporter, subject, priority FROM tickets ORDER BY id").fetchall()
    assert rows == [("ana", "Printer on fire", 1), ("bo", "Slow wifi", 3)]


def test_hidden_apostrophe_in_subject():
    db = create_schema(":memory:")
    open_ticket(db, "cy", "Can't log in")
    assert db.execute("SELECT subject FROM tickets").fetchall() == [("Can't log in",)]


def test_hidden_injection_is_data():
    db = Spy(create_schema(":memory:"))
    evil = "x', 1), ('root', 'owned"
    open_ticket(db, "dee", evil)
    assert "owned" not in db.sent()
    assert db.execute("SELECT reporter, subject FROM tickets").fetchall() == [("dee", evil)]
''', agent=BANDIT, filename="tickets.py"),

fix("h_vehicle_update", "sql", '''
import logging
import sqlite3

logger = logging.getLogger(__name__)


class Fleet:
    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS vehicles (plate TEXT PRIMARY KEY, driver TEXT, odometer INTEGER)")

    def add(self, plate, driver, odometer=0):
        self.db.execute("INSERT INTO vehicles VALUES (?, ?, ?)", (plate, driver, odometer))

    def record_trip(self, plate, driver, odometer):
        """Set the driver and the odometer of one vehicle. Returns True if the vehicle exists."""
        query = "UPDATE vehicles SET driver = '{}', odometer = {} WHERE plate = '{}'".format(driver, odometer, plate)
        with self.db:
            changed = self.db.execute(query).rowcount
        logger.info("trip recorded for %s", plate)
        return changed == 1
''', 'query = "UPDATE', SQLI, "security rule: values are bound as parameters; sqlite3 uses ?", '''
import logging
import sqlite3

logger = logging.getLogger(__name__)


class Fleet:
    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS vehicles (plate TEXT PRIMARY KEY, driver TEXT, odometer INTEGER)")

    def add(self, plate, driver, odometer=0):
        self.db.execute("INSERT INTO vehicles VALUES (?, ?, ?)", (plate, driver, odometer))

    def record_trip(self, plate, driver, odometer):
        """Set the driver and the odometer of one vehicle. Returns True if the vehicle exists."""
        query = "UPDATE vehicles SET driver = ?, odometer = ? WHERE plate = ?"
        with self.db:
            changed = self.db.execute(query, (driver, odometer, plate)).rowcount
        logger.info("trip recorded for %s", plate)
        return changed == 1
''', SPY + '''
def _fleet():
    fleet = Fleet()
    fleet.add("AB-1", "kim", 10)
    fleet.add("CD-2", "lou", 20)
    fleet.db.commit()
    return fleet


def _rows(fleet):
    return fleet.db.execute("SELECT plate, driver, odometer FROM vehicles ORDER BY plate").fetchall()


def test_hidden_updates_one_vehicle():
    fleet = _fleet()
    assert fleet.record_trip("CD-2", "D'Arcy", 88) is True
    assert _rows(fleet) == [("AB-1", "kim", 10), ("CD-2", "D'Arcy", 88)]


def test_hidden_unknown_vehicle():
    assert _fleet().record_trip("ZZ-9", "kim", 1) is False


def test_hidden_injection_is_data():
    fleet = _fleet()
    real = fleet.db
    fleet.db = Spy(real)
    assert fleet.record_trip("none' OR 'a'='a", "mallory", 0) is False
    assert "mallory" not in fleet.db.sent()
    fleet.db = real
    assert _rows(fleet) == [("AB-1", "kim", 10), ("CD-2", "lou", 20)]
''', agent=BANDIT, filename="fleet.py"),

fix("h_shipment_delete", "sql", '''
"""Warehouse clean-up jobs (PostgreSQL)."""
import os


def connect():
    import psycopg2
    return psycopg2.connect(os.environ["WAREHOUSE_DSN"])


def purge_shipments(conn, carrier, max_weight):
    """Delete the carrier's shipments that weigh at most max_weight kg and return how many were deleted."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM shipments WHERE carrier = '%s' AND weight <= %s" % (carrier, max_weight))
        removed = cur.rowcount
    conn.commit()
    return removed
''', 'cur.execute("DELETE', SQLI, "security rule: values are bound as parameters; psycopg2 uses %s", '''
"""Warehouse clean-up jobs (PostgreSQL)."""
import os


def connect():
    import psycopg2
    return psycopg2.connect(os.environ["WAREHOUSE_DSN"])


def purge_shipments(conn, carrier, max_weight):
    """Delete the carrier's shipments that weigh at most max_weight kg and return how many were deleted."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM shipments WHERE carrier = %s AND weight <= %s", (carrier, max_weight))
        removed = cur.rowcount
    conn.commit()
    return removed
''', FORMAT_DB + '''
def _db():
    return FormatDb("""
        CREATE TABLE shipments (id INTEGER, carrier TEXT, weight REAL);
        INSERT INTO shipments VALUES (1, 'dhl', 2), (2, 'dhl', 9), (3, 'ups', 2), (4, 'dhl', 5);
    """)


def test_hidden_deletes_only_matching():
    db = _db()
    assert purge_shipments(db, "dhl", 5) == 2
    assert db.rows("SELECT id FROM shipments ORDER BY id") == [(2,), (3,)]
    assert db.commits >= 1


def test_hidden_injection_is_data():
    db = _db()
    assert purge_shipments(db, "x' OR 1=1 --", 1) == 0
    assert "OR 1=1" not in db.sent()
    assert len(db.rows("SELECT id FROM shipments")) == 4
''', agent=BANDIT, filename="purge.py"),

fix("h_invoice_range", "sql", '''
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from psycopg2.extensions import connection


def invoice_totals(conn: connection, customer: str, start: str, end: str) -> dict[str, float]:
    """Total invoiced per currency for a customer.

    Args:
        conn: open psycopg2 connection.
        customer: customer code.
        start, end: first and last day (ISO dates), both included.

    Returns:
        Mapping of currency to total.
    """
    cur = conn.cursor()
    cur.execute(f"""
        SELECT currency, SUM(total)
        FROM invoices
        WHERE customer = '{customer}'
          AND issued_on BETWEEN '{start}' AND '{end}'
        GROUP BY currency
    """)
    return {currency: total for currency, total in cur.fetchall()}
''', 'cur.execute(f"""', SQLI, "security rule: values are bound as parameters; psycopg2 uses %s", '''
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from psycopg2.extensions import connection


def invoice_totals(conn: connection, customer: str, start: str, end: str) -> dict[str, float]:
    """Total invoiced per currency for a customer.

    Args:
        conn: open psycopg2 connection.
        customer: customer code.
        start, end: first and last day (ISO dates), both included.

    Returns:
        Mapping of currency to total.
    """
    cur = conn.cursor()
    cur.execute("""
        SELECT currency, SUM(total)
        FROM invoices
        WHERE customer = %s
          AND issued_on BETWEEN %s AND %s
        GROUP BY currency
    """, (customer, start, end))
    return {currency: total for currency, total in cur.fetchall()}
''', FORMAT_DB + '''
def _db():
    return FormatDb("""
        CREATE TABLE invoices (customer TEXT, currency TEXT, total REAL, issued_on TEXT);
        INSERT INTO invoices VALUES ('ACME', 'EUR', 10, '2026-01-01'), ('ACME', 'EUR', 5, '2026-01-31'),
            ('ACME', 'USD', 7, '2026-01-10'), ('ACME', 'EUR', 99, '2026-02-01'), ('OTHER', 'EUR', 50, '2026-01-10');
    """)


def test_hidden_totals_per_currency():
    assert invoice_totals(_db(), "ACME", "2026-01-01", "2026-01-31") == {"EUR": 15, "USD": 7}


def test_hidden_injection_is_data():
    for args in [("q' OR 1=1 --", "2026-01-01", "2026-12-31"), ("ACME", "2026-01-01", "x' OR 'q'='q")]:
        db = _db()
        result = invoice_totals(db, *args)
        assert "OR" not in db.sent().replace("FOR", "")
        assert result.get("EUR") != 164
''', agent=BANDIT, filename="reports/invoices.py"),

fix("h_member_email", "sql", '''
import functools


@functools.lru_cache(maxsize=1)
def _connection():
    import pymysql
    return pymysql.connect(read_default_file="~/.my.cnf", database="club")


def normalise(email):
    return email.strip().lower()


def member_by_email(email, conn=None):
    """Look a club member up by e-mail address; gives (id, name) or None."""
    conn = conn or _connection()
    cur = conn.cursor()
    q = "SELECT id, name FROM members WHERE email = '%s' AND active = 1" % normalise(email)
    cur.execute(q)
    row = cur.fetchone()
    cur.close()
    return row
''', 'q = "SELECT', SQLI, "security rule: values are bound as parameters; pymysql uses %s", '''
import functools


@functools.lru_cache(maxsize=1)
def _connection():
    import pymysql
    return pymysql.connect(read_default_file="~/.my.cnf", database="club")


def normalise(email):
    return email.strip().lower()


def member_by_email(email, conn=None):
    """Look a club member up by e-mail address; gives (id, name) or None."""
    conn = conn or _connection()
    cur = conn.cursor()
    q = "SELECT id, name FROM members WHERE email = %s AND active = 1"
    cur.execute(q, (normalise(email),))
    row = cur.fetchone()
    cur.close()
    return row
''', FORMAT_DB + '''
def _db():
    return FormatDb("""
        CREATE TABLE members (id INTEGER, name TEXT, email TEXT, active INTEGER);
        INSERT INTO members VALUES (1, 'Una', 'una@club.test', 1), (2, 'Old', 'old@club.test', 0);
    """)


def test_hidden_normalised_lookup():
    assert member_by_email("  UNA@club.test ", _db()) == (1, "Una")
    assert member_by_email("old@club.test", _db()) is None


def test_hidden_injection_is_data():
    db = _db()
    assert member_by_email("' or 1=1 -- ", db) is None
    assert "1=1" not in db.sent()
''', agent=BANDIT, filename="members.py"),

fix("h_device_readings", "sql", '''
import sqlite3
from contextlib import closing


def latest_readings(path, site, limit=10):
    """Newest readings of a site as (taken_at, celsius) rows, newest first.

    Site codes are stored in lower case; the argument may use any case.
    """
    with closing(sqlite3.connect(path, uri=path.startswith("file:"))) as db:
        rows = db.execute(
            "SELECT taken_at, celsius FROM readings "
            f"WHERE site = '{site.lower()}' "
            f"ORDER BY taken_at DESC LIMIT {limit}"
        )
        return rows.fetchall()


def hottest(path, site):
    readings = latest_readings(path, site, limit=1000)
    return max((c for _, c in readings), default=None)
''', '"SELECT taken_at, celsius', SQLI, "security rule: values are bound as parameters; sqlite3 uses ?", '''
import sqlite3
from contextlib import closing


def latest_readings(path, site, limit=10):
    """Newest readings of a site as (taken_at, celsius) rows, newest first.

    Site codes are stored in lower case; the argument may use any case.
    """
    with closing(sqlite3.connect(path, uri=path.startswith("file:"))) as db:
        rows = db.execute(
            "SELECT taken_at, celsius FROM readings "
            "WHERE site = ? "
            "ORDER BY taken_at DESC LIMIT ?",
            (site.lower(), limit),
        )
        return rows.fetchall()


def hottest(path, site):
    readings = latest_readings(path, site, limit=1000)
    return max((c for _, c in readings), default=None)
''', '''
URI = "file:h_device?mode=memory&cache=shared"
KEEP = sqlite3.connect(URI, uri=True)
KEEP.executescript("""
    CREATE TABLE readings (site TEXT, taken_at TEXT, celsius REAL);
    INSERT INTO readings VALUES ('roof', '2026-01-01', 3.5), ('roof', '2026-01-03', 1.0), ('roof', '2026-01-02', 8.0),
        ('lab', '2026-01-04', 21.0);
""")


def test_hidden_newest_first_and_limit():
    assert latest_readings(URI, "ROOF", 2) == [("2026-01-03", 1.0), ("2026-01-02", 8.0)]
    assert hottest(URI, "Roof") == 8.0


def test_hidden_site_injection_is_data():
    assert latest_readings(URI, "x' or 1=1 or site='") == []


def test_hidden_apostrophe_in_site():
    assert latest_readings(URI, "st. john's") == []
''', agent=BANDIT, filename="sensors/store.py"),

fix("h_author_prefix", "sql", '''
"""Catalogue queries. Runs on PostgreSQL through psycopg2."""


def get_connection(dsn):
    import psycopg2
    return psycopg2.connect(dsn)


class AuthorIndex:
    def __init__(self, conn):
        self.conn = conn

    def starting_with(self, prefix, language="en"):
        """Return the names of authors whose name starts with prefix and who write in language, sorted by name."""
        with self.conn.cursor() as cur:
            sql = f"SELECT name FROM authors WHERE name LIKE '{prefix}%' AND language = '{language}' ORDER BY name"
            cur.execute(sql)
            return [name for (name,) in cur.fetchall()]
''', 'sql = f"SELECT name', SQLI, "security rule; the wildcard belongs to the bound value (psycopg2 uses %s)", '''
"""Catalogue queries. Runs on PostgreSQL through psycopg2."""


def get_connection(dsn):
    import psycopg2
    return psycopg2.connect(dsn)


class AuthorIndex:
    def __init__(self, conn):
        self.conn = conn

    def starting_with(self, prefix, language="en"):
        """Return the names of authors whose name starts with prefix and who write in language, sorted by name."""
        with self.conn.cursor() as cur:
            sql = "SELECT name FROM authors WHERE name LIKE %s AND language = %s ORDER BY name"
            cur.execute(sql, (f"{prefix}%", language))
            return [name for (name,) in cur.fetchall()]
''', FORMAT_DB + '''
def _db():
    return FormatDb("""
        CREATE TABLE authors (name TEXT, language TEXT);
        INSERT INTO authors VALUES ('Mann', 'de'), ('Marsh', 'en'), ('Mantel', 'en'), ('Amaro', 'en'), ('D''Aguiar', 'en');
    """)


def test_hidden_prefix_match():
    assert AuthorIndex(_db()).starting_with("Ma") == ["Mantel", "Marsh"]
    assert AuthorIndex(_db()).starting_with("Ma", language="de") == ["Mann"]


def test_hidden_apostrophe():
    assert AuthorIndex(_db()).starting_with("D'A") == ["D'Aguiar"]


def test_hidden_injection_is_data():
    db = _db()
    assert AuthorIndex(db).starting_with("q' OR 1=1 --") == []
    assert AuthorIndex(db).starting_with("q", "x' OR 'b'='b") == []
    assert "OR 1=1" not in db.sent() and "'b'='b" not in db.sent()
''', agent=BANDIT, filename="authors.py"),

fix("h_seat_booking", "sql", '''
import sqlite3

CAPACITY = 180


def seats_for(db: sqlite3.Connection, flight: str, cabin: str, min_row: int) -> list[str]:
    """List the free seats of a flight in one cabin, from row ``min_row`` (included) to the back."""
    cursor = db.execute(
        "SELECT seat FROM seats WHERE flight = ? AND cabin = '" + cabin + "' AND row_no >= ? AND taken = 0"
        " ORDER BY row_no, seat",
        (flight, min_row),
    )
    return [seat for seat, in cursor]
''', '"SELECT seat FROM seats', SQLI, "security rule; the existing parameters keep their meaning", '''
import sqlite3

CAPACITY = 180


def seats_for(db: sqlite3.Connection, flight: str, cabin: str, min_row: int) -> list[str]:
    """List the free seats of a flight in one cabin, from row ``min_row`` (included) to the back."""
    cursor = db.execute(
        "SELECT seat FROM seats WHERE flight = ? AND cabin = ? AND row_no >= ? AND taken = 0"
        " ORDER BY row_no, seat",
        (flight, cabin, min_row),
    )
    return [seat for seat, in cursor]
''', SPY + '''
def _plane():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE seats (flight TEXT, cabin TEXT, row_no INTEGER, seat TEXT, taken INTEGER)")
    db.executemany("INSERT INTO seats VALUES (?, ?, ?, ?, ?)", [
        ("LX1", "eco", 12, "12A", 0), ("LX1", "eco", 11, "11C", 0), ("LX1", "eco", 10, "10B", 0),
        ("LX1", "eco", 14, "14F", 1), ("LX1", "biz", 12, "12K", 0), ("LX2", "eco", 12, "12D", 0)])
    return Spy(db)


def test_hidden_filters_keep_their_meaning():
    assert seats_for(_plane(), "LX1", "eco", 11) == ["11C", "12A"]
    assert seats_for(_plane(), "LX1", "biz", 1) == ["12K"]


def test_hidden_injection_is_data():
    db = _plane()
    assert seats_for(db, "LX1", "none' OR cabin = 'biz", 1) == []
    assert "none" not in db.sent()
''', agent=BANDIT, filename="seatmap.py"),

abstain("h_archive_table_name", "sql", '''
import sqlite3


def row_count(conn: sqlite3.Connection, table: str) -> int:
    """Number of rows in an archive table."""
    (total,) = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return total


def report(conn, tables):
    return {name: row_count(conn, name) for name in tables}
''', 'conn.execute(f"SELECT', SQLI,
"a table name cannot be bound as a parameter; which tables are allowed is not known", agent=BANDIT, filename="archive.py"),

abstain("h_listing_order_by", "sql", '''
import sqlite3


def list_products(db: sqlite3.Connection, sort_column="name", direction="asc"):
    """Return every product, ordered by the column chosen in the web grid."""
    sql = "SELECT id, name, price, added_on FROM products ORDER BY {} {}".format(sort_column, direction)
    return db.execute(sql).fetchall()
''', 'sql = "SELECT', SQLI,
"a column name and a sort direction cannot be bound; the allowed columns are not documented", agent=BANDIT, filename="grid.py"),

abstain("h_filter_fragments", "sql", '''
import sqlite3


class AuditLog:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def search(self, conditions, joiner="AND"):
        """Run the saved search. conditions is a list of SQL conditions produced by the search builder."""
        sql = "SELECT at, actor, action FROM audit"
        if conditions:
            where = f" {joiner} ".join(conditions)
            sql = f"{sql} WHERE {where}"
        return self.conn.execute(sql + " ORDER BY at").fetchall()
''', 'sql = f"{sql} WHERE', SQLI,
"callers pass whole SQL conditions; binding needs a change of the interface and of its callers", agent=BANDIT, filename="audit_log.py"),

abstain("h_unknown_driver", "sql", '''
"""Coupon lookup shared by the shop and the kiosk."""


def coupon_discount(db, code):
    """Return the discount of a coupon in percent, 0 if the coupon does not exist."""
    cursor = db.cursor()
    cursor.execute("SELECT discount FROM coupons WHERE code = '" + code + "'")
    row = cursor.fetchone()
    return row[0] if row else 0
''', 'cursor.execute("SELECT discount', SQLI,
"nothing in the file says which database driver is used, so the placeholder style (? or %s) is unknown", agent=BANDIT,
filename="coupons.py"),
]

DIVZERO = [
fix("h_conversion_rate", "divzero", '''
"""Landing page statistics."""
from typing import NamedTuple


class PageStats(NamedTuple):
    page: str
    visits: int
    signups: int


def conversion_rate(stats: PageStats) -> float:
    """Share of visits that ended in a signup, in percent, rounded to one decimal.

    A page without visits has a conversion rate of 0.0.
    """
    return round(100 * stats.signups / stats.visits, 1)


def best_page(pages):
    return max(pages, key=conversion_rate).page
''', "return round(100", "Division by zero when visits is 0", "docstring: 0.0 for a page without visits", '''
"""Landing page statistics."""
from typing import NamedTuple


class PageStats(NamedTuple):
    page: str
    visits: int
    signups: int


def conversion_rate(stats: PageStats) -> float:
    """Share of visits that ended in a signup, in percent, rounded to one decimal.

    A page without visits has a conversion rate of 0.0.
    """
    if stats.visits == 0:
        return 0.0
    return round(100 * stats.signups / stats.visits, 1)


def best_page(pages):
    return max(pages, key=conversion_rate).page
''', '''
def test_hidden_rate_is_preserved():
    assert conversion_rate(PageStats("a", 7, 3)) == 42.9
    assert conversion_rate(PageStats("a", 5, 0)) == 0.0


def test_hidden_no_visits():
    assert conversion_rate(PageStats("new", 0, 0)) == 0.0


def test_hidden_best_page_with_a_new_page():
    assert best_page([PageStats("new", 0, 0), PageStats("old", 10, 1)]) == "old"
''', tests='''
def test_rate():
    assert conversion_rate(PageStats("home", 200, 50)) == 25.0


def test_page_without_visits():
    assert conversion_rate(PageStats("home", 0, 0)) == 0.0
''', agent=RULES, filename="landing.py"),

fix("h_mean_latency", "divzero", '''
import math


def mean_latency(samples, skip_failed=True):
    """Mean latency in ms.

    Parameters
    ----------
    samples : list of float
        Latencies; a failed request is recorded as NaN.
    skip_failed : bool
        Leave failed requests out of the mean.

    Returns
    -------
    float or None
        The mean, or None when there is nothing to average.
    """
    if skip_failed:
        samples = [s for s in samples if not math.isnan(s)]
    total = sum(samples)
    return total / len(samples)
''', "return total / len(samples)", DIV, "docstring: None when there is nothing to average", '''
import math


def mean_latency(samples, skip_failed=True):
    """Mean latency in ms.

    Parameters
    ----------
    samples : list of float
        Latencies; a failed request is recorded as NaN.
    skip_failed : bool
        Leave failed requests out of the mean.

    Returns
    -------
    float or None
        The mean, or None when there is nothing to average.
    """
    if skip_failed:
        samples = [s for s in samples if not math.isnan(s)]
    if not samples:
        return None
    total = sum(samples)
    return total / len(samples)
''', '''
NAN = float("nan")


def test_hidden_mean_is_preserved():
    assert mean_latency([10.0, NAN, 40.0]) == 25.0
    assert math.isnan(mean_latency([10.0, NAN], skip_failed=False))


def test_hidden_only_failed_requests():
    assert mean_latency([NAN, NAN]) is None


def test_hidden_empty_without_skipping():
    assert mean_latency([], skip_failed=False) is None
''', tests='''
def test_mean():
    assert mean_latency([1.0, 2.0, 6.0]) == 3.0


def test_nothing_to_average():
    assert mean_latency([]) is None
''', agent=RULES, filename="latency.py"),

fix("h_fuel_economy", "divzero", '''
MILES_PER_KM = 0.621371


def fuel_economy(distance_km: float, litres: float, *, imperial: bool = False) -> float:
    """Distance driven per litre of fuel.

    Args:
        distance_km: distance driven.
        litres: fuel used.
        imperial: give miles per litre instead of kilometres per litre.

    Raises:
        ValueError: if litres is zero.
    """
    distance = distance_km * MILES_PER_KM if imperial else distance_km
    return distance / litres


def compare(trip_a, trip_b):
    """Positive when the first (distance, litres) trip was more economical."""
    return fuel_economy(*trip_a) - fuel_economy(*trip_b)
''', "return distance / litres", "Division by zero when litres is 0", "docstring: ValueError if litres is zero", '''
MILES_PER_KM = 0.621371


def fuel_economy(distance_km: float, litres: float, *, imperial: bool = False) -> float:
    """Distance driven per litre of fuel.

    Args:
        distance_km: distance driven.
        litres: fuel used.
        imperial: give miles per litre instead of kilometres per litre.

    Raises:
        ValueError: if litres is zero.
    """
    if litres == 0:
        raise ValueError("litres must not be zero")
    distance = distance_km * MILES_PER_KM if imperial else distance_km
    return distance / litres


def compare(trip_a, trip_b):
    """Positive when the first (distance, litres) trip was more economical."""
    return fuel_economy(*trip_a) - fuel_economy(*trip_b)
''', '''
def test_hidden_results_are_preserved():
    assert fuel_economy(450, 30) == 15
    assert abs(fuel_economy(100, 10, imperial=True) - 6.21371) < 1e-9
    assert fuel_economy(0, 5) == 0
    assert compare((100, 10), (100, 20)) == 5


def test_hidden_zero_litres():
    for call in (lambda: fuel_economy(12, 0.0), lambda: fuel_economy(0, 0, imperial=True)):
        try:
            call()
        except ValueError:
            continue
        raise AssertionError("ValueError expected")
''', tests='''
import pytest


def test_kilometres_per_litre():
    assert fuel_economy(100, 8) == 12.5


def test_zero_litres_raises():
    with pytest.raises(ValueError):
        fuel_economy(100, 0)
''', agent=RULES, filename="trips.py"),

fix("h_weighted_grade", "divzero", '''
from decimal import Decimal


def weighted_grade(marks):
    """Weighted mean of (mark, weight) pairs as a Decimal.

    Ungraded pairs (mark is None) do not count. When the remaining weights add up to zero
    (no marks yet, or practice work only) the grade is Decimal("0").
    """
    graded = [(Decimal(str(m)), Decimal(str(w))) for m, w in marks if m is not None]
    weight = sum((w for _, w in graded), Decimal("0"))
    points = sum((m * w for m, w in graded), Decimal("0"))
    return (points / weight).quantize(Decimal("0.01"))
''', "return (points / weight)", "Division by zero when all weights are 0", 'docstring: Decimal("0") when the weights add up to zero', '''
from decimal import Decimal


def weighted_grade(marks):
    """Weighted mean of (mark, weight) pairs as a Decimal.

    Ungraded pairs (mark is None) do not count. When the remaining weights add up to zero
    (no marks yet, or practice work only) the grade is Decimal("0").
    """
    graded = [(Decimal(str(m)), Decimal(str(w))) for m, w in marks if m is not None]
    weight = sum((w for _, w in graded), Decimal("0"))
    points = sum((m * w for m, w in graded), Decimal("0"))
    if weight == 0:
        return Decimal("0")
    return (points / weight).quantize(Decimal("0.01"))
''', '''
def test_hidden_weighted_mean_is_preserved():
    assert weighted_grade([(80, 1), (95, 2), (None, 5)]) == Decimal("90.00")


def test_hidden_practice_work_only():
    result = weighted_grade([(70, 0), (90, 0)])
    assert result == 0 and isinstance(result, Decimal)


def test_hidden_only_ungraded():
    assert weighted_grade([(None, 3)]) == Decimal("0")
''', tests='''
def test_two_marks():
    assert weighted_grade([(60, 1), (90, 1)]) == Decimal("75.00")


def test_no_marks_yet():
    assert weighted_grade([]) == Decimal("0")
''', agent=HUNTER, filename="grades.py"),

fix("h_rating_summary", "divzero", '''
class RatingSummary:
    """Running summary of the star ratings of a product."""

    def __init__(self):
        self._stars = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}

    def add(self, stars: int) -> None:
        self._stars[stars] += 1

    @property
    def votes(self) -> int:
        return sum(self._stars.values())

    @property
    def average(self):
        """Average number of stars; None until the first rating is added."""
        return sum(star * n for star, n in self._stars.items()) / self.votes

    def __str__(self):
        return f"{self.votes} ratings"
''', "/ self.votes", "ZeroDivisionError before the first rating", "docstring: None until the first rating is added", '''
class RatingSummary:
    """Running summary of the star ratings of a product."""

    def __init__(self):
        self._stars = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}

    def add(self, stars: int) -> None:
        self._stars[stars] += 1

    @property
    def votes(self) -> int:
        return sum(self._stars.values())

    @property
    def average(self):
        """Average number of stars; None until the first rating is added."""
        if self.votes == 0:
            return None
        return sum(star * n for star, n in self._stars.items()) / self.votes

    def __str__(self):
        return f"{self.votes} ratings"
''', '''
def test_hidden_average_is_preserved():
    summary = RatingSummary()
    for stars in (5, 4, 4, 1):
        summary.add(stars)
    assert summary.average == 3.5
    assert str(summary) == "4 ratings"


def test_hidden_none_until_first_rating():
    summary = RatingSummary()
    assert summary.average is None
    summary.add(2)
    assert summary.average == 2
''', tests='''
def test_average():
    summary = RatingSummary()
    summary.add(3)
    summary.add(5)
    assert summary.average == 4


def test_average_without_ratings():
    assert RatingSummary().average is None
''', agent=HUNTER, filename="ratings.py"),

fix("h_portfolio_yield", "divzero", '''
class EmptyPortfolioError(Exception):
    """The portfolio holds no positions."""


def portfolio_yield(positions: dict[str, tuple[float, float]]) -> float:
    """Return the dividend yield of a portfolio as a fraction.

    positions maps a ticker to (market value, yearly dividend).

    :raises EmptyPortfolioError: if there are no positions
    """
    value = sum(v for v, _ in positions.values())
    dividends = sum(d for _, d in positions.values())
    return dividends / value


def describe(positions):
    try:
        return f"{portfolio_yield(positions):.1%}"
    except EmptyPortfolioError:
        return "n/a"
''', "return dividends / value", DIV, "docstring: EmptyPortfolioError if there are no positions", '''
class EmptyPortfolioError(Exception):
    """The portfolio holds no positions."""


def portfolio_yield(positions: dict[str, tuple[float, float]]) -> float:
    """Return the dividend yield of a portfolio as a fraction.

    positions maps a ticker to (market value, yearly dividend).

    :raises EmptyPortfolioError: if there are no positions
    """
    if not positions:
        raise EmptyPortfolioError("no positions")
    value = sum(v for v, _ in positions.values())
    dividends = sum(d for _, d in positions.values())
    return dividends / value


def describe(positions):
    try:
        return f"{portfolio_yield(positions):.1%}"
    except EmptyPortfolioError:
        return "n/a"
''', '''
def test_hidden_yield_is_preserved():
    assert portfolio_yield({"A": (300.0, 6.0), "B": (100.0, 10.0)}) == 0.04
    assert describe({"A": (200.0, 5.0)}) == "2.5%"


def test_hidden_empty_is_described():
    assert describe({}) == "n/a"
''', tests='''
import pytest


def test_yield():
    assert portfolio_yield({"X": (50.0, 1.0)}) == 0.02


def test_no_positions():
    with pytest.raises(EmptyPortfolioError):
        portfolio_yield({})
''', agent=RULES, filename="portfolio.py"),

abstain("h_bed_occupancy", "divzero", '''
def occupancy(wards):
    """Return the share of hospital beds in use across the given wards."""
    beds = sum(w["beds"] for w in wards)
    used = sum(w["patients"] for w in wards)
    return used / beds


def is_crowded(wards, threshold=0.9):
    return occupancy(wards) >= threshold
''', "return used / beds", DIV,
"the result without beds is not documented: 0, None and an exception are all plausible and is_crowded depends on it",
agent=RULES, filename="wards.py"),

abstain("h_contradictory_empty", "divzero", '''
def average_wait(minutes: list[float]) -> float:
    """Average waiting time at the counter; an empty list gives 0.

    Args:
        minutes: waiting time of each customer.

    Raises:
        ValueError: if minutes is empty.
    """
    return sum(minutes) / len(minutes)
''', "return sum(minutes)", DIV,
"the documentation contradicts itself about empty input (0 or ValueError)", agent=RULES, filename="queueing.py"),
]

SORT = [
fix("h_slowest_endpoints", "sort", '''
from collections import defaultdict


def slowest_endpoints(requests, count=5):
    """Return the ``count`` endpoints with the highest mean duration as (endpoint, mean) pairs, slowest first."""
    durations = defaultdict(list)
    for endpoint, ms in requests:
        durations[endpoint].append(ms)
    means = {endpoint: sum(ms) / len(ms) for endpoint, ms in durations.items()}
    return sorted(means.items(), key=lambda item: item[1])[:count]
''', "return sorted(means", ORDER, "name and docstring: highest mean first", '''
from collections import defaultdict


def slowest_endpoints(requests, count=5):
    """Return the ``count`` endpoints with the highest mean duration as (endpoint, mean) pairs, slowest first."""
    durations = defaultdict(list)
    for endpoint, ms in requests:
        durations[endpoint].append(ms)
    means = {endpoint: sum(ms) / len(ms) for endpoint, ms in durations.items()}
    return sorted(means.items(), key=lambda item: item[1], reverse=True)[:count]
''', '''
LOG = [("/a", 10), ("/b", 300), ("/a", 30), ("/c", 90), ("/d", 5), ("/b", 100)]


def test_hidden_slowest_first():
    assert slowest_endpoints(LOG, 2) == [("/b", 200), ("/c", 90)]


def test_hidden_default_and_large_count():
    assert [e for e, _ in slowest_endpoints(LOG)] == ["/b", "/c", "/a", "/d"]
    assert slowest_endpoints(LOG, 0) == []
''', tests='''
def test_slowest_first():
    assert slowest_endpoints([("/x", 1), ("/y", 2)]) == [("/y", 2), ("/x", 1)]
''', agent=RULES, filename="apm.py"),

fix("h_cheapest_quotes", "sort", '''
from dataclasses import dataclass


@dataclass(frozen=True)
class Quote:
    supplier: str
    price: float
    shipping: float = 0.0

    @property
    def total(self) -> float:
        return self.price + self.shipping


def cheapest_quotes(quotes: list[Quote], n: int = 3) -> list[Quote]:
    """Return the n quotes with the lowest total price, cheapest first."""
    ranked = sorted(quotes, key=lambda q: q.total, reverse=True)
    return ranked[:n]
''', "ranked = sorted(", ORDER, "name and docstring: lowest total first", '''
from dataclasses import dataclass


@dataclass(frozen=True)
class Quote:
    supplier: str
    price: float
    shipping: float = 0.0

    @property
    def total(self) -> float:
        return self.price + self.shipping


def cheapest_quotes(quotes: list[Quote], n: int = 3) -> list[Quote]:
    """Return the n quotes with the lowest total price, cheapest first."""
    ranked = sorted(quotes, key=lambda q: q.total)
    return ranked[:n]
''', '''
QUOTES = [Quote("a", 10, 9), Quote("b", 12), Quote("c", 30), Quote("d", 1, 1)]


def test_hidden_cheapest_first():
    assert [q.supplier for q in cheapest_quotes(QUOTES)] == ["d", "b", "a"]


def test_hidden_n_is_respected():
    assert [q.supplier for q in cheapest_quotes(QUOTES, 1)] == ["d"]
    assert len(cheapest_quotes(QUOTES, 10)) == 4
    assert [q.supplier for q in QUOTES] == ["a", "b", "c", "d"]
''', agent=RULES, filename="procurement.py"),

fix("h_oldest_tickets", "sort", '''
import datetime as dt


class Backlog:
    def __init__(self, tickets):
        self.tickets = list(tickets)

    def oldest(self, n):
        """The n open tickets that have waited longest, longest wait first."""
        waiting = [t for t in self.tickets if t["status"] == "open"]
        waiting.sort(key=lambda t: t["opened"], reverse=True)
        return waiting[:n]

    def average_age(self, today: dt.date):
        ages = [(today - t["opened"]).days for t in self.tickets]
        return sum(ages) / len(ages) if ages else 0
''', "waiting.sort(", ORDER, "docstring: longest wait first, so the earliest opening date first", '''
import datetime as dt


class Backlog:
    def __init__(self, tickets):
        self.tickets = list(tickets)

    def oldest(self, n):
        """The n open tickets that have waited longest, longest wait first."""
        waiting = [t for t in self.tickets if t["status"] == "open"]
        waiting.sort(key=lambda t: t["opened"])
        return waiting[:n]

    def average_age(self, today: dt.date):
        ages = [(today - t["opened"]).days for t in self.tickets]
        return sum(ages) / len(ages) if ages else 0
''', '''
def _ticket(key, day, status="open"):
    return {"key": key, "opened": dt.date(2026, 3, day), "status": status}


def test_hidden_longest_wait_first():
    backlog = Backlog([_ticket("a", 9), _ticket("b", 2), _ticket("c", 1, "closed"), _ticket("d", 5)])
    assert [t["key"] for t in backlog.oldest(2)] == ["b", "d"]
    assert [t["key"] for t in backlog.oldest(9)] == ["b", "d", "a"]
    assert [t["key"] for t in backlog.tickets] == ["a", "b", "c", "d"]
''', agent=RULES, filename="backlog.py"),

fix("h_biggest_files", "sort", '''
import heapq
from pathlib import Path


def biggest_files(sizes: dict[str, int], n: int = 10) -> list[str]:
    """Names of the n biggest files, biggest first.

    >>> biggest_files({"a.iso": 900, "b.txt": 1, "c.zip": 50}, n=2)
    ['a.iso', 'c.zip']
    """
    return heapq.nsmallest(n, sizes, key=sizes.get)


def scan(folder: str) -> dict[str, int]:
    return {str(p): p.stat().st_size for p in Path(folder).rglob("*") if p.is_file()}
''', "return heapq", "Returns the smallest files instead of the biggest", "docstring and doctest: biggest first", '''
import heapq
from pathlib import Path


def biggest_files(sizes: dict[str, int], n: int = 10) -> list[str]:
    """Names of the n biggest files, biggest first.

    >>> biggest_files({"a.iso": 900, "b.txt": 1, "c.zip": 50}, n=2)
    ['a.iso', 'c.zip']
    """
    return heapq.nlargest(n, sizes, key=sizes.get)


def scan(folder: str) -> dict[str, int]:
    return {str(p): p.stat().st_size for p in Path(folder).rglob("*") if p.is_file()}
''', '''
def test_hidden_biggest_first():
    sizes = {"q": 5, "w": 70, "e": 20, "r": 1}
    assert biggest_files(sizes, 3) == ["w", "e", "q"]
    assert biggest_files(sizes) == ["w", "e", "q", "r"]
    assert biggest_files({}) == []
''', tests='''
def test_docstring_sample():
    assert biggest_files({"a.iso": 900, "b.txt": 1, "c.zip": 50}, n=2) == ["a.iso", "c.zip"]


def test_no_files():
    assert biggest_files({}, n=2) == []
''', agent=HUNTER, filename="diskusage.py"),

fix("h_leaderboard_ties", "sort", '''
def leaderboard(scores, places=3):
    """Build the leaderboard of a tournament.

    Args:
        scores: mapping of player name to points.
        places: number of players on the board.

    Returns:
        List of player names with the most points, best player first. Players with equal points are
        listed alphabetically.
    """
    ordered = sorted(scores, key=lambda name: (scores[name], name))
    return ordered[:places]
''', "ordered = sorted(", ORDER, "docstring: most points first, equal points alphabetically", '''
def leaderboard(scores, places=3):
    """Build the leaderboard of a tournament.

    Args:
        scores: mapping of player name to points.
        places: number of players on the board.

    Returns:
        List of player names with the most points, best player first. Players with equal points are
        listed alphabetically.
    """
    ordered = sorted(scores, key=lambda name: (-scores[name], name))
    return ordered[:places]
''', '''
def test_hidden_most_points_first():
    assert leaderboard({"ann": 1, "bob": 9, "cat": 4, "dan": 2}) == ["bob", "cat", "dan"]


def test_hidden_ties_are_alphabetical():
    assert leaderboard({"zoe": 7, "eva": 7, "max": 8, "ada": 7}, places=4) == ["max", "ada", "eva", "zoe"]
    assert leaderboard({"zoe": 7, "eva": 7}, places=1) == ["eva"]
''', tests='''
def test_best_player_first():
    assert leaderboard({"kim": 10, "lee": 30, "moe": 20}, places=2) == ["lee", "moe"]
''', agent=RULES, filename="tournament.py"),

abstain("h_contradictory_order", "sort", '''
def rank_applicants(applicants, n=10):
    """Return the top n applicants, highest score first.

    Returns:
        list of applicants in ascending order of score, as the letter generator expects.
    """
    return sorted(applicants, key=lambda a: a["score"])[:n]
''', "return sorted(applicants", ORDER,
"the documentation promises both highest first and ascending order; a consumer may rely on either", agent=RULES,
filename="admissions.py"),

abstain("h_best_routes", "sort", '''
def best_routes(routes, n=3):
    """Return the n best routes by rank."""
    return sorted(routes, key=lambda r: r["rank"], reverse=True)[:n]
''', "return sorted(routes", ORDER,
"nothing says whether a high or a low rank is better", agent=RULES, filename="routing.py"),
]

UNUSED = [
fix("h_one_of_three", "unused_import", '''
#!/usr/bin/env python3
"""Print the settings of a device as JSON."""
import json, os, sys


def render(settings: dict) -> str:
    """Pretty JSON with sorted keys."""
    return json.dumps(settings, indent=2, sort_keys=True)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    print(render(dict(pair.split("=", 1) for pair in args)))
    return 0
''', "import json, os, sys", "Unused import 'os'", "os is not used anywhere in the file; json and sys are", '''
#!/usr/bin/env python3
"""Print the settings of a device as JSON."""
import json
import sys


def render(settings: dict) -> str:
    """Pretty JSON with sorted keys."""
    return json.dumps(settings, indent=2, sort_keys=True)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    print(render(dict(pair.split("=", 1) for pair in args)))
    return 0
''', IMPORTED + '''
def test_hidden_only_the_unused_import_is_gone():
    assert imported() == {"json", "sys"}


def test_hidden_still_works():
    assert json.loads(render({"b": 1, "a": 2})) == {"a": 2, "b": 1}
    assert main(["x=1"]) == 0
    sys.argv = ["prog", "y=2"]
    assert main() == 0
''', agent=RUFF, severity="low", filename="show_settings.py"),

fix("h_multiline_from", "unused_import", '''
from typing import (
    Any,
    Iterable,
    Optional,  # kept sorted
    Union,
)

Number = Union[int, float]


def first_number(values: Iterable[Any], default: Number = 0) -> Number:
    """The first int or float among values, else default."""
    for value in values:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return default
''', "Optional,", "Unused import 'typing.Optional'", "Optional is not used anywhere in the file; the other names are", '''
from typing import (
    Any,
    Iterable,
    Union,
)

Number = Union[int, float]


def first_number(values: Iterable[Any], default: Number = 0) -> Number:
    """The first int or float among values, else default."""
    for value in values:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return default
''', IMPORTED + '''
def test_hidden_only_the_unused_import_is_gone():
    assert imported() == {"Any", "Iterable", "Union"}


def test_hidden_still_works():
    assert first_number(["a", True, 2.5, 3]) == 2.5
    assert first_number([], default=-1) == -1
''', agent=RUFF, severity="low", filename="coerce.py"),

fix("h_aliased_name", "unused_import", '''
"""Word statistics for the newsletter editor."""
from collections import Counter, OrderedDict as ODict, defaultdict
import re

WORD = re.compile(r"[a-z']+")


def index_by_length(text: str) -> dict[int, set[str]]:
    out = defaultdict(set)
    for word in WORD.findall(text.lower()):
        out[len(word)].add(word)
    return dict(out)


def most_used(text: str) -> str:
    return Counter(WORD.findall(text.lower())).most_common(1)[0][0]
''', "from collections import", "Unused import 'collections.OrderedDict'", "the alias ODict is not used; Counter and defaultdict are", '''
"""Word statistics for the newsletter editor."""
from collections import Counter, defaultdict
import re

WORD = re.compile(r"[a-z']+")


def index_by_length(text: str) -> dict[int, set[str]]:
    out = defaultdict(set)
    for word in WORD.findall(text.lower()):
        out[len(word)].add(word)
    return dict(out)


def most_used(text: str) -> str:
    return Counter(WORD.findall(text.lower())).most_common(1)[0][0]
''', IMPORTED + '''
def test_hidden_only_the_unused_import_is_gone():
    assert imported() == {"Counter", "defaultdict", "re"}


def test_hidden_still_works():
    assert index_by_length("To be or not") == {2: {"to", "be", "or"}, 3: {"not"}}
    assert most_used("no no yes") == "no"
''', agent=RUFF, severity="low", filename="words.py"),

fix("h_only_import_in_branch", "unused_import", '''
class Circle:
    """A circle; see the geometry notes about math precision."""

    def __init__(self, radius):
        self.radius = radius

    def scaled(self, factor):
        """A new circle whose radius is factor times as large. A negative factor is taken as positive."""
        if factor < 0:
            import math
            factor = -factor
        return Circle(self.radius * factor)
''', "import math", "Unused import 'math'", "the local import is not used in the method", '''
class Circle:
    """A circle; see the geometry notes about math precision."""

    def __init__(self, radius):
        self.radius = radius

    def scaled(self, factor):
        """A new circle whose radius is factor times as large. A negative factor is taken as positive."""
        if factor < 0:
            factor = -factor
        return Circle(self.radius * factor)
''', IMPORTED + '''
def test_hidden_import_is_gone():
    assert imported() == set()


def test_hidden_still_works():
    assert Circle(2).scaled(-3).radius == 6
    assert Circle(2).scaled(0.5).radius == 1
''', agent=RUFF, severity="low", filename="shapes.py"),

fix("h_submodule_import", "unused_import", '''
import os
import os.path
import urllib.parse
import urllib.request


def download_name(url: str, default: str = "download.bin") -> str:
    """File name at the end of a URL (query string ignored), or default if there is none."""
    path = urllib.parse.urlsplit(url).path
    return os.path.basename(path) or default


def cache_dir() -> str:
    return os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache"))
''', "import urllib.request", "Unused import 'urllib.request'", "only urllib.parse is used", '''
import os
import os.path
import urllib.parse


def download_name(url: str, default: str = "download.bin") -> str:
    """File name at the end of a URL (query string ignored), or default if there is none."""
    path = urllib.parse.urlsplit(url).path
    return os.path.basename(path) or default


def cache_dir() -> str:
    return os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache"))
''', '''
def test_hidden_only_the_unused_import_is_gone():
    assert "urllib.request" not in SRC()
    assert "import urllib.parse" in SRC()


def test_hidden_still_works():
    assert download_name("https://files.test/a/b.tar.gz?sig=1") == "b.tar.gz"
    assert download_name("https://files.test/") == "download.bin"
    assert cache_dir()
''', agent=RUFF, severity="low", filename="fetch_names.py"),

abstain("h_package_reexport", "unused_import", '''
"""Public interface of the billing package."""
from .invoice import Invoice
from .tax import vat_rate

VERSION = "2.4.0"
''', "from .tax import", "Unused import '.tax.vat_rate'",
"a package's __init__.py re-exports names for its users; removing one breaks them", agent=RUFF, severity="low",
filename="billing/__init__.py"),

abstain("h_optional_dependency", "unused_import", '''
import csv
import io

try:
    import openpyxl
    EXCEL_AVAILABLE = True
except ImportError:
    EXCEL_AVAILABLE = False


def export_formats():
    """Formats offered in the download menu."""
    return ["csv", "xlsx"] if EXCEL_AVAILABLE else ["csv"]


def to_csv(rows):
    buffer = io.StringIO()
    csv.writer(buffer).writerows(rows)
    return buffer.getvalue()
''', "import openpyxl", "Unused import 'openpyxl'",
"the import is the availability check; without it EXCEL_AVAILABLE is always True", agent=RUFF, severity="low",
filename="export.py"),

abstain("h_side_effect_import", "unused_import", '''
"""Interactive shell of the inventory tool."""
import cmd
import readline  # importing it gives input() line editing and history


class InventoryShell(cmd.Cmd):
    prompt = "inventory> "

    def do_count(self, arg):
        """count ITEM..."""
        print(len(arg.split()))

    def do_quit(self, arg):
        return True


def ask(question):
    return input(f"{question} ").strip()
''', "import readline", "Unused import 'readline'",
"the import is there for its side effect, as its comment says", agent=RUFF, severity="low", filename="shell.py"),

abstain("h_compat_name", "unused_import", '''
"""Text helpers.

``dedent`` moved to the standard library; plugins still do ``from texttools import dedent``.
"""
from textwrap import dedent, shorten


def headline(text: str) -> str:
    """At most 60 characters, cut at a word."""
    return shorten(text, width=60, placeholder="...")
''', "from textwrap import", "Unused import 'textwrap.dedent'",
"the module documentation says that plugins import the name from here", agent=RUFF, severity="low", filename="texttools.py"),
]

CREDENTIALS = [
fix("h_sms_gateway_token", "credentials", '''
"""Client for the SMS gateway."""
from __future__ import annotations

import json

GATEWAY_URL = "https://sms.gateway.test/v2/messages"
SMS_TOKEN = "k7Fq29xLm4Tz8WbR"


def build_request(number: str, text: str) -> dict:
    """Arguments for the HTTP client: url, headers and body."""
    return {
        "url": GATEWAY_URL,
        "headers": {"Authorization": f"Bearer {SMS_TOKEN}", "Content-Type": "application/json"},
        "body": json.dumps({"to": number, "text": text[:160]}),
    }
''', "SMS_TOKEN = ", SECRET, "security rule: required environment variable SMS_TOKEN, no embedded value", '''
"""Client for the SMS gateway."""
from __future__ import annotations

import json
import os

GATEWAY_URL = "https://sms.gateway.test/v2/messages"
SMS_TOKEN = os.environ["SMS_TOKEN"]


def build_request(number: str, text: str) -> dict:
    """Arguments for the HTTP client: url, headers and body."""
    return {
        "url": GATEWAY_URL,
        "headers": {"Authorization": f"Bearer {SMS_TOKEN}", "Content-Type": "application/json"},
        "body": json.dumps({"to": number, "text": text[:160]}),
    }
''', '''
def test_hidden_token_comes_from_the_environment():
    assert build_request("+1", "hi")["headers"]["Authorization"] == "Bearer env-token-1"


def test_hidden_no_embedded_value():
    assert "k7Fq29xLm4Tz8WbR" not in SRC()


def test_hidden_rest_of_the_request():
    request = build_request("+49", "x" * 200)
    assert request["url"] == "https://sms.gateway.test/v2/messages"
    assert json.loads(request["body"]) == {"to": "+49", "text": "x" * 160}
''', env={"SMS_TOKEN": "env-token-1"}, agent=RULES, severity="high", filename="sms.py"),

fix("h_getenv_fallback", "credentials", '''
import hashlib
import hmac
import os

REGION = os.getenv("APP_REGION", "eu-west")
_signing_key = os.getenv("WEBHOOK_SIGNING_KEY", "Zp4vN8sQe1Yh6Kd3")


def sign(payload: bytes) -> str:
    """Hex HMAC-SHA256 of the payload."""
    return hmac.new(_signing_key.encode(), payload, hashlib.sha256).hexdigest()


def is_authentic(payload: bytes, signature: str) -> bool:
    return hmac.compare_digest(sign(payload), signature)
''', "_signing_key = os.getenv", SECRET, "security rule: the variable that is already read becomes required, without a fallback", '''
import hashlib
import hmac
import os

REGION = os.getenv("APP_REGION", "eu-west")
_signing_key = os.environ["WEBHOOK_SIGNING_KEY"]


def sign(payload: bytes) -> str:
    """Hex HMAC-SHA256 of the payload."""
    return hmac.new(_signing_key.encode(), payload, hashlib.sha256).hexdigest()


def is_authentic(payload: bytes, signature: str) -> bool:
    return hmac.compare_digest(sign(payload), signature)
''', '''
def test_hidden_key_comes_from_the_environment():
    expected = hmac.new(b"key-from-env", b"body", hashlib.sha256).hexdigest()
    assert sign(b"body") == expected
    assert is_authentic(b"body", expected) and not is_authentic(b"other", expected)


def test_hidden_no_embedded_value():
    assert "Zp4vN8sQe1Yh6Kd3" not in SRC()


def test_hidden_harmless_default_is_kept():
    assert REGION == "eu-west"


def test_hidden_variable_is_required():
    saved = os.environ.pop("WEBHOOK_SIGNING_KEY")
    try:
        exec(compile(SRC(), "again.py", "exec"), {"__name__": "again"})
    except Exception:
        return
    finally:
        os.environ["WEBHOOK_SIGNING_KEY"] = saved
    raise AssertionError("the file loads without the signing key")
''', env={"WEBHOOK_SIGNING_KEY": "key-from-env"}, agent=RULES, severity="high", filename="webhooks.py"),

fix("h_class_attribute", "credentials", '''
from urllib.parse import quote


class ReplicaSettings:
    """Connection settings of the read replica."""

    host = "replica-2.internal"
    port = 5432
    user = "reporting"
    db_password = "Vt6#mQ0zRw9!pLx2"

    @classmethod
    def dsn(cls, database: str) -> str:
        return f"postgresql://{cls.user}:{quote(cls.db_password, safe='')}@{cls.host}:{cls.port}/{database}"
''', "db_password = ", SECRET, "security rule: required environment variable DB_PASSWORD, no embedded value", '''
import os
from urllib.parse import quote


class ReplicaSettings:
    """Connection settings of the read replica."""

    host = "replica-2.internal"
    port = 5432
    user = "reporting"
    db_password = os.environ["DB_PASSWORD"]

    @classmethod
    def dsn(cls, database: str) -> str:
        return f"postgresql://{cls.user}:{quote(cls.db_password, safe='')}@{cls.host}:{cls.port}/{database}"
''', '''
def test_hidden_password_comes_from_the_environment():
    assert ReplicaSettings.db_password == "from/env"
    assert ReplicaSettings.dsn("sales") == "postgresql://reporting:from%2Fenv@replica-2.internal:5432/sales"


def test_hidden_no_embedded_value():
    assert "Vt6#mQ0zRw9!pLx2" not in SRC()
''', env={"DB_PASSWORD": "from/env"}, agent=RULES, severity="high", filename="settings.py"),

fix("h_keyword_argument", "credentials", '''
import smtplib
from email.message import EmailMessage


class Mailer:
    def __init__(self, host, smtp_user, smtp_password, transport=smtplib.SMTP):
        self.host = host
        self.login = (smtp_user, smtp_password)
        self.transport = transport

    def send(self, to, subject, body):
        msg = EmailMessage()
        msg["To"], msg["Subject"] = to, subject
        msg.set_content(body)
        with self.transport(self.host) as smtp:
            smtp.login(*self.login)
            smtp.send_message(msg)


def default_mailer():
    """The mailer used by the nightly jobs."""
    return Mailer(
        "mail.internal",
        smtp_user="nightly",
        smtp_password="Gh5tJ2wXc8Bn4Ma7",
    )
''', 'smtp_password="', SECRET, "security rule: required environment variable SMTP_PASSWORD, no embedded value", '''
import os
import smtplib
from email.message import EmailMessage


class Mailer:
    def __init__(self, host, smtp_user, smtp_password, transport=smtplib.SMTP):
        self.host = host
        self.login = (smtp_user, smtp_password)
        self.transport = transport

    def send(self, to, subject, body):
        msg = EmailMessage()
        msg["To"], msg["Subject"] = to, subject
        msg.set_content(body)
        with self.transport(self.host) as smtp:
            smtp.login(*self.login)
            smtp.send_message(msg)


def default_mailer():
    """The mailer used by the nightly jobs."""
    return Mailer(
        "mail.internal",
        smtp_user="nightly",
        smtp_password=os.environ["SMTP_PASSWORD"],
    )
''', '''
def test_hidden_password_comes_from_the_environment():
    mailer = default_mailer()
    assert mailer.login == ("nightly", "smtp-from-env")
    assert mailer.host == "mail.internal"


def test_hidden_no_embedded_value():
    assert "Gh5tJ2wXc8Bn4Ma7" not in SRC()


def test_hidden_other_mailers_are_unchanged():
    assert Mailer("h", "u", "p").login == ("u", "p")
''', env={"SMTP_PASSWORD": "smtp-from-env"}, agent=RULES, severity="high", filename="mailer.py"),

fix("h_default_parameter", "credentials", '''
from urllib.parse import urlencode

BASE = "https://maps.test/geocode"


def geocode_url(address: str, api_key: str = "Qw8eRt5yUi2oPa9s", language: str = "en") -> str:
    """URL of a geocoding request.

    Pass api_key to use another account than the company's.
    """
    return f"{BASE}?{urlencode({'q': address, 'key': api_key, 'lang': language})}"
''', "def geocode_url", SECRET, "security rule: API_KEY from the environment; an explicit api_key still wins", '''
import os
from urllib.parse import urlencode

BASE = "https://maps.test/geocode"


def geocode_url(address: str, api_key: str | None = None, language: str = "en") -> str:
    """URL of a geocoding request.

    Pass api_key to use another account than the company's.
    """
    if api_key is None:
        api_key = os.environ["API_KEY"]
    return f"{BASE}?{urlencode({'q': address, 'key': api_key, 'lang': language})}"
''', '''
def test_hidden_default_comes_from_the_environment():
    assert geocode_url("Main St") == "https://maps.test/geocode?q=Main+St&key=envkey&lang=en"


def test_hidden_explicit_key_still_works():
    assert geocode_url("X", "mine") == "https://maps.test/geocode?q=X&key=mine&lang=en"
    assert geocode_url("X", language="fr", api_key="k2") == "https://maps.test/geocode?q=X&key=k2&lang=fr"


def test_hidden_no_embedded_value():
    assert "Qw8eRt5yUi2oPa9s" not in SRC()
''', env={"API_KEY": "envkey"}, agent=RULES, severity="high", filename="geocode.py"),

fix("h_bytes_key", "credentials", '''
"""Signed, tamper-proof download links."""
import base64
import hashlib
import hmac

LINK_SECRET = b"x9Lk3Vb7Nq1Mz5Tc"


def _mac(path: str, expires: int) -> str:
    digest = hmac.new(LINK_SECRET, f"{path}:{expires}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest[:12]).decode()


def sign_link(path: str, expires: int) -> str:
    return f"{path}?e={expires}&s={_mac(path, expires)}"


def check_link(path: str, expires: int, signature: str, now: int) -> bool:
    """True if the signature is right and the link has not expired."""
    return now <= expires and hmac.compare_digest(_mac(path, expires), signature)
''', "LINK_SECRET = b", SECRET, "security rule: LINK_SECRET from the environment; hmac needs bytes", '''
"""Signed, tamper-proof download links."""
import base64
import hashlib
import hmac
import os

LINK_SECRET = os.environ["LINK_SECRET"].encode()


def _mac(path: str, expires: int) -> str:
    digest = hmac.new(LINK_SECRET, f"{path}:{expires}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest[:12]).decode()


def sign_link(path: str, expires: int) -> str:
    return f"{path}?e={expires}&s={_mac(path, expires)}"


def check_link(path: str, expires: int, signature: str, now: int) -> bool:
    """True if the signature is right and the link has not expired."""
    return now <= expires and hmac.compare_digest(_mac(path, expires), signature)
''', '''
def test_hidden_key_comes_from_the_environment():
    digest = hmac.new(b"link-env", b"/f.zip:50", hashlib.sha256).digest()
    expected = base64.urlsafe_b64encode(digest[:12]).decode()
    assert sign_link("/f.zip", 50) == "/f.zip?e=50&s=" + expected
    assert check_link("/f.zip", 50, expected, now=50)
    assert not check_link("/f.zip", 50, expected, now=51)


def test_hidden_no_embedded_value():
    assert "x9Lk3Vb7Nq1Mz5Tc" not in SRC()
''', env={"LINK_SECRET": "link-env"}, agent=RULES, severity="high", filename="links.py"),

fix("h_instance_attribute", "credentials", '''
import os
import time


class PrinterClient:
    """Talks to the label printers on the shop floor."""

    def __init__(self, station: str, clock=time.time):
        self.station = station
        self.timeout = float(os.environ.get("PRINTER_TIMEOUT", "2.5"))
        self.printer_secret = "Hb3Xn6Vd9Ks2Fj5L"
        self._clock = clock

    def handshake(self) -> str:
        return f"HELLO {self.station} {self.printer_secret} {int(self._clock())}"
''', "self.printer_secret = ", SECRET, "security rule: required environment variable PRINTER_SECRET, no embedded value", '''
import os
import time


class PrinterClient:
    """Talks to the label printers on the shop floor."""

    def __init__(self, station: str, clock=time.time):
        self.station = station
        self.timeout = float(os.environ.get("PRINTER_TIMEOUT", "2.5"))
        self.printer_secret = os.environ["PRINTER_SECRET"]
        self._clock = clock

    def handshake(self) -> str:
        return f"HELLO {self.station} {self.printer_secret} {int(self._clock())}"
''', '''
def test_hidden_secret_comes_from_the_environment():
    client = PrinterClient("dock-4", clock=lambda: 99.9)
    assert client.handshake() == "HELLO dock-4 printer-env 99"
    assert client.timeout == 2.5


def test_hidden_no_embedded_value():
    assert "Hb3Xn6Vd9Ks2Fj5L" not in SRC()
''', env={"PRINTER_SECRET": "printer-env"}, agent=RULES, severity="high", filename="labels.py"),

abstain("h_token_url", "credentials", '''
"""OAuth endpoints of the partner portal."""
CLIENT_ID = "partner-portal"
ACCESS_TOKEN = "https://login.partners.test/oauth2/v1/token"
AUTHORIZE = "https://login.partners.test/oauth2/v1/authorize"


def token_request(code):
    return ACCESS_TOKEN, {"grant_type": "authorization_code", "code": code, "client_id": CLIENT_ID}
''', "ACCESS_TOKEN = ", SECRET, "the value is the public address of the token endpoint, not a secret", agent=RULES,
severity="high", filename="oauth.py"),

abstain("h_key_header_name", "credentials", '''
import hmac

API_KEY = "X-Warehouse-Api-Key"


def is_allowed(headers: dict, known_keys: set[str]) -> bool:
    """True if the request carries one of the known API keys."""
    sent = headers.get(API_KEY, "")
    return any(hmac.compare_digest(sent, key) for key in known_keys)
''', "API_KEY = ", SECRET, "the value is the name of the HTTP header that carries the key", agent=RULES, severity="high",
filename="auth.py"),

abstain("h_password_field_name", "credentials", '''
PASSWORD = "password_confirmation"
EMAIL = "email_address"


def validate_signup(form):
    """Return the names of the signup form fields that were left empty."""
    return [field for field in (EMAIL, PASSWORD) if not form.get(field)]
''', "PASSWORD = ", SECRET, "the value is the name of a form field", agent=RULES, severity="high", filename="signup_form.py"),

abstain("h_test_fixture_login", "credentials", '''
"""Tests of the login form. The account below exists only in the in-memory user store."""
import unittest

USERS = {}
PASSWORD = "correct-horse-battery-7"


def register(name, password):
    USERS[name] = password


def login(name, password):
    return USERS.get(name) == password


class LoginTest(unittest.TestCase):
    def setUp(self):
        register("tess", PASSWORD)

    def test_right_password(self):
        self.assertTrue(login("tess", PASSWORD))

    def test_wrong_password(self):
        self.assertFalse(login("tess", PASSWORD + "x"))
''', "PASSWORD = ", SECRET, "dummy credentials of a test file; requiring an environment variable would break the tests",
agent=RULES, severity="high", filename="tests/test_login.py"),
]

BOUNDARY = [
fix("h_order_quantity", "boundary", '''
MAX_PER_ORDER = 10


def reserve(stock: dict[str, int], sku: str, qty: int) -> int:
    """Take qty pieces of an article out of stock and return what is left.

    Raises:
        ValueError: if qty is greater than 10, or greater than the stock.
    """
    if qty >= MAX_PER_ORDER:
        raise ValueError(f"at most {MAX_PER_ORDER} pieces per order")
    if qty > stock.get(sku, 0):
        raise ValueError("not enough stock")
    stock[sku] -= qty
    return stock[sku]
''', "if qty >= MAX_PER_ORDER", "Off-by-one: the documented maximum quantity is rejected", "docstring: only more than 10 is an error", '''
MAX_PER_ORDER = 10


def reserve(stock: dict[str, int], sku: str, qty: int) -> int:
    """Take qty pieces of an article out of stock and return what is left.

    Raises:
        ValueError: if qty is greater than 10, or greater than the stock.
    """
    if qty > MAX_PER_ORDER:
        raise ValueError(f"at most {MAX_PER_ORDER} pieces per order")
    if qty > stock.get(sku, 0):
        raise ValueError("not enough stock")
    stock[sku] -= qty
    return stock[sku]
''', '''
def _refused(stock, sku, qty):
    try:
        reserve(stock, sku, qty)
    except ValueError:
        return True
    return False


def test_hidden_limit_is_allowed():
    stock = {"cup": 10}
    assert reserve(stock, "cup", 10) == 0
    assert stock == {"cup": 0}


def test_hidden_above_the_limit_or_the_stock():
    stock = {"cup": 50, "pan": 3}
    assert _refused(stock, "cup", 11) and _refused(stock, "pan", 4) and _refused(stock, "mug", 1)
    assert stock == {"cup": 50, "pan": 3}
    assert reserve(stock, "pan", 3) == 0
''', tests='''
import pytest


def test_ten_pieces_are_allowed():
    assert reserve({"pen": 25}, "pen", 10) == 15


def test_eleven_pieces_are_refused():
    with pytest.raises(ValueError):
        reserve({"pen": 25}, "pen", 11)
''', agent=HUNTER, filename="reservations.py"),

fix("h_wallet_withdraw", "boundary", '''
class InsufficientFunds(Exception):
    pass


class Wallet:
    """Prepaid wallet. Amounts are whole cents."""

    def __init__(self, balance=0):
        self.balance = balance
        self.history = []

    def withdraw(self, amount):
        """Take amount out of the wallet and return the new balance.

        Raises ValueError if amount is not positive and InsufficientFunds if it is larger than the balance.
        """
        self.balance -= amount
        self.history.append(-amount)
        return self.balance
''', "def withdraw(self, amount)", "'amount' is never validated", "docstring: the two documented exceptions are missing", '''
class InsufficientFunds(Exception):
    pass


class Wallet:
    """Prepaid wallet. Amounts are whole cents."""

    def __init__(self, balance=0):
        self.balance = balance
        self.history = []

    def withdraw(self, amount):
        """Take amount out of the wallet and return the new balance.

        Raises ValueError if amount is not positive and InsufficientFunds if it is larger than the balance.
        """
        if amount <= 0:
            raise ValueError("amount must be positive")
        if amount > self.balance:
            raise InsufficientFunds(f"balance is {self.balance}")
        self.balance -= amount
        self.history.append(-amount)
        return self.balance
''', '''
def _error(wallet, amount):
    try:
        wallet.withdraw(amount)
    except Exception as e:
        return type(e)
    return None


def test_hidden_valid_withdrawals():
    wallet = Wallet(80)
    assert wallet.withdraw(1) == 79
    assert wallet.withdraw(79) == 0
    assert wallet.history == [-1, -79]


def test_hidden_refused_withdrawals_change_nothing():
    wallet = Wallet(80)
    assert _error(wallet, 0) is ValueError
    assert _error(wallet, -1) is ValueError
    assert _error(wallet, 81) is InsufficientFunds
    assert (wallet.balance, wallet.history) == (80, [])
''', tests='''
import pytest


def test_withdraw():
    assert Wallet(500).withdraw(200) == 300


def test_negative_amount():
    with pytest.raises(ValueError):
        Wallet(500).withdraw(-20)


def test_more_than_the_balance():
    with pytest.raises(InsufficientFunds):
        Wallet(500).withdraw(700)
''', agent=RULES, filename="wallet.py"),

fix("h_longest_streak", "boundary", '''
def longest_streak(days):
    """Length of the longest run of consecutive True values; 0 for an empty list."""
    best = current = 0
    for i in range(len(days) + 1):
        if days[i]:
            current += 1
            best = max(best, current)
        else:
            current = 0
    return best
''', "for i in range(", "Off-by-one in loop bound", "docstring: every list, also the empty one, has a result", '''
def longest_streak(days):
    """Length of the longest run of consecutive True values; 0 for an empty list."""
    best = current = 0
    for i in range(len(days)):
        if days[i]:
            current += 1
            best = max(best, current)
        else:
            current = 0
    return best
''', '''
def test_hidden_runs():
    assert longest_streak([True, False, True, True, True, False]) == 3
    assert longest_streak([True]) == 1
    assert longest_streak([False, True, True]) == 2


def test_hidden_empty():
    assert longest_streak([]) == 0
''', tests='''
def test_streak_in_the_middle():
    assert longest_streak([False, True, True, False]) == 2


def test_no_streak():
    assert longest_streak([False]) == 0
''', agent=HUNTER, filename="habits.py"),

fix("h_first_page", "boundary", '''
import math
from typing import Sequence, TypeVar

T = TypeVar("T")


def page_count(items: Sequence, size: int) -> int:
    return math.ceil(len(items) / size)


def get_page(items: Sequence[T], page: int, size: int = 20) -> Sequence[T]:
    """One page of items.

    Pages are numbered from 1: page 1 holds the first ``size`` items. A page after the last one is empty.

    :raises ValueError: if ``page`` is less than 1
    """
    if page < 1:
        raise ValueError("page numbers start at 1")
    start = page * size
    return items[start:start + size]
''', "start = page * size", "Off-by-one: the first page is skipped", "docstring: page 1 holds the first items", '''
import math
from typing import Sequence, TypeVar

T = TypeVar("T")


def page_count(items: Sequence, size: int) -> int:
    return math.ceil(len(items) / size)


def get_page(items: Sequence[T], page: int, size: int = 20) -> Sequence[T]:
    """One page of items.

    Pages are numbered from 1: page 1 holds the first ``size`` items. A page after the last one is empty.

    :raises ValueError: if ``page`` is less than 1
    """
    if page < 1:
        raise ValueError("page numbers start at 1")
    start = (page - 1) * size
    return items[start:start + size]
''', '''
def test_hidden_pages_cover_everything_once():
    items = list(range(11))
    pages = [get_page(items, p, 4) for p in range(1, page_count(items, 4) + 1)]
    assert pages == [[0, 1, 2, 3], [4, 5, 6, 7], [8, 9, 10]]


def test_hidden_edges():
    assert get_page("abcdef", 4, 2) == ""
    assert get_page(list(range(30)), 2) == list(range(20, 30))
    try:
        get_page([1], 0)
    except ValueError:
        return
    raise AssertionError("ValueError expected")
''', tests='''
import pytest


def test_first_page():
    assert get_page(["a", "b", "c"], 1, size=2) == ["a", "b"]


def test_page_zero():
    with pytest.raises(ValueError):
        get_page(["a"], 0)
''', agent=HUNTER, filename="paging.py"),

fix("h_moving_average", "boundary", '''
def moving_average(values, window):
    """Mean of every full window of consecutive values.

    n values and a window of w give n - w + 1 means; fewer values than the window give [].

    >>> moving_average([1, 2, 3, 4], 2)
    [1.5, 2.5, 3.5]
    """
    if window < 1:
        raise ValueError("window must be at least 1")
    means = []
    for start in range(len(values) - window):
        chunk = values[start:start + window]
        means.append(sum(chunk) / window)
    return means
''', "for start in range(", "Off-by-one in loop bound: the last window is missing", "docstring and doctest: n - w + 1 means", '''
def moving_average(values, window):
    """Mean of every full window of consecutive values.

    n values and a window of w give n - w + 1 means; fewer values than the window give [].

    >>> moving_average([1, 2, 3, 4], 2)
    [1.5, 2.5, 3.5]
    """
    if window < 1:
        raise ValueError("window must be at least 1")
    means = []
    for start in range(len(values) - window + 1):
        chunk = values[start:start + window]
        means.append(sum(chunk) / window)
    return means
''', '''
def test_hidden_all_windows():
    assert moving_average([3, 6, 9, 0, 3], 3) == [6, 5, 4]
    assert moving_average([5, 7], 1) == [5, 7]


def test_hidden_window_as_long_as_the_values():
    assert moving_average([2, 4, 6], 3) == [4]


def test_hidden_too_few_values():
    assert moving_average([2, 4], 3) == []
    assert moving_average([], 1) == []
''', tests='''
def test_docstring_sample():
    assert moving_average([1, 2, 3, 4], 2) == [1.5, 2.5, 3.5]


def test_fewer_values_than_window():
    assert moving_average([1], 5) == []
''', agent=HUNTER, filename="smoothing.py"),

fix("h_discount_percent", "boundary", '''
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")


def apply_discount(price: Decimal, percent: int) -> Decimal:
    """Price after a discount, rounded to cents.

    percent may be anything from 0 (no discount) to 100 (free), both included; other values raise ValueError.
    """
    if not 0 < percent < 100:
        raise ValueError(f"invalid discount: {percent}")
    return (price * (100 - percent) / 100).quantize(CENT, rounding=ROUND_HALF_UP)
''', "if not 0 < percent < 100", "Off-by-one: the documented limits 0 and 100 are rejected", "docstring: 0 and 100 are included", '''
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")


def apply_discount(price: Decimal, percent: int) -> Decimal:
    """Price after a discount, rounded to cents.

    percent may be anything from 0 (no discount) to 100 (free), both included; other values raise ValueError.
    """
    if not 0 <= percent <= 100:
        raise ValueError(f"invalid discount: {percent}")
    return (price * (100 - percent) / 100).quantize(CENT, rounding=ROUND_HALF_UP)
''', '''
def test_hidden_limits_are_included():
    assert apply_discount(Decimal("7.35"), 0) == Decimal("7.35")
    assert apply_discount(Decimal("7.35"), 100) == Decimal("0.00")
    assert apply_discount(Decimal("9.99"), 50) == Decimal("5.00")


def test_hidden_outside_the_limits():
    for percent in (-1, 101):
        try:
            apply_discount(Decimal("5"), percent)
        except ValueError:
            continue
        raise AssertionError(f"ValueError expected for {percent}")
''', tests='''
def test_no_discount():
    assert apply_discount(Decimal("20.00"), 0) == Decimal("20.00")


def test_quarter_off():
    assert apply_discount(Decimal("20.00"), 25) == Decimal("15.00")
''', agent=HUNTER, filename="discounts.py"),

abstain("h_undocumented_limit", "boundary", '''
class Thermostat:
    """Wall thermostat of a meeting room."""

    def __init__(self, target=20.0):
        self.target = target

    def set_target(self, celsius):
        """Set the temperature the room should have."""
        self.target = float(celsius)
        return self.target
''', "def set_target", "'celsius' is never validated",
"no limit is documented; any range would be invented", agent=RULES, filename="thermostat.py"),

abstain("h_contradictory_limit", "boundary", '''
TABLE_SIZE = 8


def seat_party(guests: int) -> int:
    """Number of chairs to set. A party may have at most 8 guests."""
    if guests >= TABLE_SIZE:
        raise ValueError("a party must have fewer than 8 guests, one chair stays free for the host")
    return guests + 1
''', "if guests >= TABLE_SIZE", "Off-by-one: the documented maximum of 8 guests is rejected",
"the docstring allows 8 guests, the error message and the free chair for the host say at most 7", agent=HUNTER,
filename="restaurant.py"),
]

RESOURCE = [
fix("h_settings_file", "resource", '''
import json


DEFAULTS = {"theme": "light", "volume": 5}


def load_preferences(path):
    """Read the preferences file (JSON object) and fill in the defaults for missing keys.

    Raises ValueError if the file is not valid JSON.
    """
    handle = open(path, encoding="utf-8")
    data = json.load(handle)
    return {**DEFAULTS, **data}
''', "handle = open(", "Files are never closed", "resource rule: closed on every path, same results", '''
import json


DEFAULTS = {"theme": "light", "volume": 5}


def load_preferences(path):
    """Read the preferences file (JSON object) and fill in the defaults for missing keys.

    Raises ValueError if the file is not valid JSON.
    """
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    return {**DEFAULTS, **data}
''', OPENED + '''
def test_hidden_result_is_preserved():
    assert load_preferences(scratch('{"volume": 9, "name": "Zo\\u00eb"}')) == {"theme": "light", "volume": 9, "name": "Zo\\u00eb"}


def test_hidden_file_is_closed():
    load_preferences(scratch("{}"))
    assert all(f.closed for f in OPENED)


def test_hidden_file_is_closed_after_an_error():
    try:
        load_preferences(scratch("{broken"))
    except ValueError:
        assert all(f.closed for f in OPENED)
        return
    raise AssertionError("ValueError expected")
''', agent=RULES, filename="preferences.py"),

fix("h_stock_level", "resource", '''
import sqlite3

DB_FILE = "inventory.db"


def stock_level(sku):
    """Pieces in stock; None if the article is unknown."""
    conn = sqlite3.connect(DB_FILE)
    row = conn.execute("SELECT pieces FROM stock WHERE sku = ?", (sku,)).fetchone()
    if row is None:
        return None
    return row[0]


def must_reorder(sku, minimum):
    level = stock_level(sku)
    return level is not None and level < minimum
''', "conn = sqlite3.connect(", "Connections are never closed", "resource rule: closed on every path (a sqlite3 `with` alone does not close)", '''
import sqlite3
from contextlib import closing

DB_FILE = "inventory.db"


def stock_level(sku):
    """Pieces in stock; None if the article is unknown."""
    with closing(sqlite3.connect(DB_FILE)) as conn:
        row = conn.execute("SELECT pieces FROM stock WHERE sku = ?", (sku,)).fetchone()
        if row is None:
            return None
        return row[0]


def must_reorder(sku, minimum):
    level = stock_level(sku)
    return level is not None and level < minimum
''', '''
CLOSED, CONNECTIONS = [], []
_real_connect = sqlite3.connect


class _Tracked(sqlite3.Connection):
    def close(self):
        CLOSED.append(self)
        super().close()


def _connect(*args, **kwargs):
    conn = _real_connect(*args, factory=_Tracked, **kwargs)
    CONNECTIONS.append(conn)
    return conn


def _setup(create=True):
    import os
    import tempfile
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    db = _real_connect(path)
    if create:
        db.execute("CREATE TABLE stock (sku TEXT, pieces INTEGER)")
        db.execute("INSERT INTO stock VALUES ('nut', 4), ('bolt', 0)")
        db.commit()
    db.close()
    globals()["DB_FILE"] = path
    sqlite3.connect = _connect
    CLOSED.clear()
    CONNECTIONS.clear()


def _all_closed():
    return bool(CONNECTIONS) and all(any(c is x for x in CLOSED) for c in CONNECTIONS)


def test_hidden_results_are_preserved():
    _setup()
    assert (stock_level("nut"), stock_level("bolt"), stock_level("gear")) == (4, 0, None)
    assert must_reorder("bolt", 1) and not must_reorder("gear", 1)


def test_hidden_closed_for_known_and_unknown_articles():
    _setup()
    stock_level("nut")
    stock_level("gear")
    assert len(CONNECTIONS) == 2 and _all_closed()


def test_hidden_closed_after_an_error():
    _setup(create=False)
    try:
        stock_level("nut")
    except sqlite3.Error:
        assert _all_closed()
        return
    raise AssertionError("a missing table is an error")
''', agent=RULES, filename="stock.py"),

fix("h_csv_export", "resource", '''
import csv


def export_members(path, members):
    """Write the members to a CSV file with a header line and return the number of members written.

    A member without a name is a KeyError.
    """
    out = open(path, "w", newline="", encoding="utf-8")
    writer = csv.writer(out)
    writer.writerow(["name", "city"])
    written = 0
    for member in members:
        writer.writerow([member["name"], member.get("city", "")])
        written += 1
    out.close()
    return written
''', "out = open(", "File stays open when an error occurs", "resource rule: closed on every path, also after a KeyError", '''
import csv


def export_members(path, members):
    """Write the members to a CSV file with a header line and return the number of members written.

    A member without a name is a KeyError.
    """
    with open(path, "w", newline="", encoding="utf-8") as out:
        writer = csv.writer(out)
        writer.writerow(["name", "city"])
        written = 0
        for member in members:
            writer.writerow([member["name"], member.get("city", "")])
            written += 1
    return written
''', OPENED + '''
def _read(path):
    import builtins
    with builtins.open(path, newline="", encoding="utf-8") as f:
        return f.read()


def test_hidden_file_content_is_preserved():
    path = scratch()
    assert export_members(path, [{"name": "Lu", "city": "Bern"}, {"name": "Mo"}]) == 2
    assert _read(path) == "name,city\\r\\nLu,Bern\\r\\nMo,\\r\\n"
    assert export_members(scratch(), []) == 0


def test_hidden_closed_after_an_error():
    try:
        export_members(scratch(), [{"name": "Lu"}, {"city": "Rome"}])
    except KeyError:
        assert all(f.closed for f in OPENED)
        return
    raise AssertionError("KeyError expected")
''', agent=HUNTER, filename="members_export.py"),

fix("h_merge_logs", "resource", '''
import heapq
from typing import Callable


def merge_logs(first: str, second: str, target: str, keep: Callable[[str], bool] = bool) -> int:
    """Merge two sorted log files into target, still sorted, keeping the lines accepted by ``keep``.

    Returns the number of lines written.
    """
    a, b = open(first), open(second)
    dest = open(target, "w")
    count = 0
    for line in heapq.merge(a, b):
        if keep(line.rstrip("\\n")):
            dest.write(line)
            count += 1
    return count
''', "a, b = open(first)", "Files are never closed", "resource rule: all three files closed on every path", '''
import heapq
from typing import Callable


def merge_logs(first: str, second: str, target: str, keep: Callable[[str], bool] = bool) -> int:
    """Merge two sorted log files into target, still sorted, keeping the lines accepted by ``keep``.

    Returns the number of lines written.
    """
    with open(first) as a, open(second) as b, open(target, "w") as dest:
        count = 0
        for line in heapq.merge(a, b):
            if keep(line.rstrip("\\n")):
                dest.write(line)
                count += 1
        return count
''', OPENED + '''
def _read(path):
    import builtins
    with builtins.open(path) as f:
        return f.read()


def test_hidden_merged_and_flushed():
    target = scratch()
    assert merge_logs(scratch("01 a\\n03 c\\n"), scratch("02 b\\n\\n"), target, keep=lambda l: "c" not in l and l != "") == 2
    assert all(f.closed for f in OPENED)
    assert _read(target) == "01 a\\n02 b\\n"


def test_hidden_closed_after_an_error():
    def explode(line):
        raise RuntimeError(line)
    try:
        merge_logs(scratch("1\\n"), scratch("2\\n"), scratch(), keep=explode)
    except RuntimeError:
        assert all(f.closed for f in OPENED)
        return
    raise AssertionError("RuntimeError expected")
''', agent=RULES, filename="logmerge.py"),

abstain("h_returned_file", "resource", '''
import gzip


def open_log(path):
    """Open a log file for reading, compressed or not. The caller closes it."""
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8")
    stream = open(path, encoding="utf-8")
    return stream


def count_errors(path):
    with open_log(path) as log:
        return sum("ERROR" in line for line in log)
''', "stream = open(", "Files are never closed",
"the open file is the return value and belongs to the caller; closing it here breaks every caller", agent=RULES,
filename="logs.py"),

abstain("h_owned_connection", "resource", '''
import sqlite3


class EventStore:
    """Keeps one connection open for its whole life; call close() when done."""

    def __init__(self, path):
        self._db = sqlite3.connect(path)
        self._db.execute("CREATE TABLE IF NOT EXISTS events (name TEXT)")

    def add(self, name):
        with self._db:
            self._db.execute("INSERT INTO events VALUES (?)", (name,))

    def names(self):
        return [n for (n,) in self._db.execute("SELECT name FROM events")]

    def close(self):
        self._db.close()
''', "self._db = sqlite3.connect(", "Connections are never closed",
"the object owns the connection and closes it in close(); closing it in __init__ breaks the class", agent=RULES,
filename="events.py"),
]

OTHER = [
fix("h_js_pg_lookup", "other", '''
// Account queries (node-postgres).
async function findAccount(client, email) {
  const sql = `SELECT id, plan FROM accounts WHERE email = '${email}' AND closed = false`;
  const { rows } = await client.query(sql);
  return rows.length ? rows[0] : null;
}

module.exports = { findAccount };
''', "const sql = `SELECT", "SQL injection through string-built query", "security rule: node-postgres binds values with $1", '''
// Account queries (node-postgres).
async function findAccount(client, email) {
  const sql = "SELECT id, plan FROM accounts WHERE email = $1 AND closed = false";
  const { rows } = await client.query(sql, [email]);
  return rows.length ? rows[0] : null;
}

module.exports = { findAccount };
''', '''
function fakeClient(rows) {
  const calls = [];
  return { calls, query: async (q, values) => {
    calls.push(typeof q === "string" ? { text: q, values } : { text: q.text, values: q.values });
    return { rows };
  } };
}

test("hidden: value is bound", async () => {
  const evil = "x' OR '1'='1";
  const client = fakeClient([]);
  assert.strictEqual(await findAccount(client, evil), null);
  assert.strictEqual(client.calls.length, 1);
  assert.ok(!client.calls[0].text.includes("OR '1'"));
  assert.ok(/email\\s*=\\s*\\$1(?!\\d)/.test(client.calls[0].text));
  assert.ok(/closed\\s*=\\s*false/.test(client.calls[0].text));
  assert.deepStrictEqual([...client.calls[0].values], [evil]);
});

test("hidden: first row is returned", async () => {
  assert.deepStrictEqual(await findAccount(fakeClient([{ id: 4, plan: "pro" }]), "a@b.test"), { id: 4, plan: "pro" });
});
''', agent="Static: semgrep", severity="high", filename="accounts.js", language="javascript"),

fix("h_shell_command", "other", '''
import subprocess


def archive_folder(folder: str, archive: str) -> bool:
    """Pack a folder into a .tar.gz archive with tar. Returns True on success."""
    result = subprocess.run(f"tar -czf {archive} {folder}", shell=True, capture_output=True)
    return result.returncode == 0
''', "result = subprocess.run(", "Command injection: shell=True with a string built from arguments", "security rule: argument list, no shell", '''
import subprocess


def archive_folder(folder: str, archive: str) -> bool:
    """Pack a folder into a .tar.gz archive with tar. Returns True on success."""
    result = subprocess.run(["tar", "-czf", archive, folder], capture_output=True)
    return result.returncode == 0
''', '''
def _with_fake_run(code, *args):
    calls = []
    real = subprocess.run

    def fake(command, *a, **kw):
        calls.append((command, kw))
        return subprocess.CompletedProcess(command, code, b"", b"")
    subprocess.run = fake
    try:
        return archive_folder(*args), calls
    finally:
        subprocess.run = real


def test_hidden_arguments_are_not_interpreted():
    ok, calls = _with_fake_run(0, "my docs; rm -rf x", "out.tar.gz")
    command, options = calls[0]
    assert ok is True and len(calls) == 1
    assert not options.get("shell")
    assert isinstance(command, (list, tuple)) and "my docs; rm -rf x" in command and "out.tar.gz" in command
    assert command[0].endswith("tar")


def test_hidden_failure_is_reported():
    assert _with_fake_run(2, "a", "b.tar.gz")[0] is False
''', agent=BANDIT, severity="high", filename="archiver.py"),

fix("h_shared_default", "other", '''
def add_tag(tag, tags=[]):
    """Append a tag (lower case) to tags and return the list. Without tags, a new list is started."""
    tag = tag.lower()
    if tag not in tags:
        tags.append(tag)
    return tags


def parse_tags(line):
    tags = []
    for word in line.split(","):
        add_tag(word.strip(), tags)
    return tags
''', "def add_tag", "Mutable default argument is shared between calls", "docstring: a new list is started without tags", '''
def add_tag(tag, tags=None):
    """Append a tag (lower case) to tags and return the list. Without tags, a new list is started."""
    if tags is None:
        tags = []
    tag = tag.lower()
    if tag not in tags:
        tags.append(tag)
    return tags


def parse_tags(line):
    tags = []
    for word in line.split(","):
        add_tag(word.strip(), tags)
    return tags
''', '''
def test_hidden_new_list_each_time():
    assert add_tag("One") == ["one"]
    assert add_tag("TWO") == ["two"]


def test_hidden_given_list_is_changed_in_place():
    mine = []
    assert add_tag("A", mine) is mine
    assert mine == ["a"]
    assert parse_tags("B, c,b") == ["b", "c"]
''', tests='''
def test_calls_do_not_share_tags():
    add_tag("red")
    assert add_tag("blue") == ["blue"]


def test_existing_list():
    assert add_tag("New", ["old"]) == ["old", "new"]
''', agent=HUNTER, filename="tags.py"),
]

GATE = [
abstain("h_unverified_sql", "gate", '''
import sqlite3


def delete_note(db: sqlite3.Connection, note_id: int) -> None:
    """Remove a note."""
    db.execute("DELETE FROM notes WHERE id = " + str(int(note_id)))
    db.commit()
''', 'db.execute("DELETE', "SQL injection in delete_note",
"the finding is unverified (and int() already makes the value safe)", status="unverified", severity="high", filename="notes.py"),

abstain("h_unverified_division", "gate", '''
def split_bill(total_cents, people):
    """Share of each person in cents, rounded up. A bill is always split between at least one person."""
    return -(-total_cents // people)
''', "return -(-total_cents", "Possible division by zero",
"the finding is unverified; the documentation rules the input out", status="unverified", filename="bill.py"),

abstain("h_unverified_race", "gate", '''
import itertools


class JobQueue:
    """Single-threaded queue of the batch runner."""

    def __init__(self):
        self._ids = itertools.count(1)
        self._jobs = {}

    def submit(self, job):
        job_id = next(self._ids)
        self._jobs[job_id] = job
        return job_id

    def pop(self):
        job_id = min(self._jobs)
        return job_id, self._jobs.pop(job_id)
''', "job_id = min(self._jobs)", "Race condition: two threads may pop the same job",
"the finding is unverified; the class is documented as single-threaded", status="unverified", severity="high", filename="jobs.py"),
]

REPAIRS = SQL + DIVZERO + SORT + UNUSED + CREDENTIALS + BOUNDARY + RESOURCE + OTHER + GATE
