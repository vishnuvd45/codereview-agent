"""Varied development cases of the automated-repair benchmark (vocabulary: repair_defs.py).

Same kinds of finding as repair_dev.py, in the shapes a reviewer meets in real code: documentation in many phrasings and
places, classes, properties, async functions, guards for other inputs, helper variables. Visible to the developer: they
show brittleness, they are not an acceptance measure.

A reference is written as replacements on the code under review, so each case shows exactly what a right repair changes.
"""
from __future__ import annotations

from evals.reliability.repair_defs import Repair, abstain, fix

DIV = "Division by zero on empty input"
SORT = "Sort order is the opposite of what the function promises"
SQL = "Possible SQL injection vector through string-based query construction"
LEAK = "Connections are never closed"
SECRET = "Hardcoded secret"
RULES = {"agent": "Static: rules"}
BANDIT = {"agent": "Static: bandit"}
RUFF = {"agent": "Static: ruff", "severity": "low"}
HIGH = {"agent": "Static: rules", "severity": "high"}


def _fix(name: str, pattern: str, code: str, at: str, title: str, why: str, changes: list[tuple[str, str]],
         hidden: str, **kw) -> Repair:
    """`fix` whose reference is the code with `changes` applied; every old text must occur exactly once."""
    reference = code
    for old, new in changes:
        if reference.count(old) != 1:
            raise ValueError(f"{name}: {old!r} occurs {reference.count(old)} times, not once")
        reference = reference.replace(old, new)
    return fix(name, pattern, code, at, title, why, reference, hidden, **kw)


# ---------------- helpers of the hidden tests ----------------

# remembers every file opened through open(); a correct repair leaves none of them open
TRACK_OPEN = '''
import builtins
import tempfile

OPENED = []
_open = builtins.open


def tracking_open(*args, **kwargs):
    handle = _open(*args, **kwargs)
    OPENED.append(handle)
    return handle


builtins.open = tracking_open


def write_file(folder, name, text):
    path = os.path.join(folder, name)
    with _open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def all_closed():
    return all(h.closed for h in OPENED)

'''

# remembers every sqlite connection; `was_closed` is set by close()
TRACK_DB = '''
import tempfile

CONNECTIONS = []
_connect = sqlite3.connect


class TrackedConnection(sqlite3.Connection):
    was_closed = False

    def close(self):
        self.was_closed = True
        super().close()


def tracking_connect(*args, **kwargs):
    kwargs["factory"] = TrackedConnection
    conn = _connect(*args, **kwargs)
    CONNECTIONS.append(conn)
    return conn


sqlite3.connect = tracking_connect


def all_closed():
    return len(CONNECTIONS) > 0 and all(c.was_closed for c in CONNECTIONS)


def make_db(script):
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    conn = _connect(path)
    conn.executescript(script)
    conn.commit()
    conn.close()
    return path

'''

# stands in for psycopg2 / pymysql, which are not installed: records what is executed
FAKE_DB = '''
import sys
import types

CALLS = []
ROWS = [(7, "Ada"), (9, "Linus")]


class FakeCursor:
    rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        CALLS.append((sql, params))

    def fetchall(self):
        return list(ROWS)

    def fetchone(self):
        return ROWS[0]

    def close(self):
        pass


class FakeConnection:
    def cursor(self, *args, **kwargs):
        return FakeCursor()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


for _name in ("psycopg2", "pymysql"):
    _module = types.ModuleType(_name)
    _module.connect = lambda *args, **kwargs: FakeConnection()
    sys.modules[_name] = _module


def last_call():
    sql, params = CALLS[-1]
    assert params is not None, "values were not bound"
    values = list(params.values()) if isinstance(params, dict) else list(params)
    assert "'%" not in sql and "?" not in sql
    assert sql.count("%s") == len(values) or isinstance(params, dict)
    return sql, values

'''


# ---------------- division by zero ----------------

DIVZERO = [
    _fix("v_basket_average", "divzero", '''
"""Pricing helpers for the checkout service."""
from decimal import Decimal


def average_item_price(basket: list[dict]) -> Decimal:
    """Average price of one item in the basket, rounded to cents. An empty basket costs 0."""
    total = Decimal("0")
    items = 0
    for line in basket:
        total += Decimal(str(line["price"])) * line["quantity"]
        items += line["quantity"]
    average = total / items
    return average.quantize(Decimal("0.01"))
''', "average = total / items", DIV, "docstring: an empty basket costs 0",
         [("    average = total / items\n", "    if items == 0:\n        return Decimal(\"0\")\n    average = total / items\n")], '''
def test_empty_basket_costs_nothing():
    assert average_item_price([]) == 0


def test_average_is_weighted_by_quantity():
    basket = [{"price": "2.50", "quantity": 3}, {"price": 10, "quantity": 1}]
    assert str(average_item_price(basket)) == "4.38"


def test_result_stays_a_decimal():
    assert isinstance(average_item_price([{"price": 3, "quantity": 2}]), Decimal)
''', tests='''
def test_two_lines():
    assert average_item_price([{"price": 4, "quantity": 1}, {"price": 6, "quantity": 1}]) == 5


def test_empty_basket():
    assert average_item_price([]) == 0
''', **RULES),

    _fix("v_mean_latency", "divzero", '''
import logging

log = logging.getLogger(__name__)


def mean_latency(samples, skip_first=False):
    """Mean latency of a probe run.

    :param samples: latencies in milliseconds, oldest first
    :param skip_first: ignore the first sample (connection warm-up)
    :returns: mean, or ``None`` if *samples* is empty
    """
    if samples is None:
        raise TypeError("samples must be a list")
    if skip_first and len(samples) > 1:
        samples = samples[1:]
    log.debug("averaging %d samples", len(samples))
    return sum(samples) / len(samples)
''', "return sum(samples) / len(samples)", DIV, ":returns: None if samples is empty",
         [("    return sum(samples) / len(samples)", "    if not samples:\n        return None\n    return sum(samples) / len(samples)")], '''
def test_no_samples():
    assert mean_latency([]) is None


def test_no_samples_with_skip():
    assert mean_latency([], skip_first=True) is None


def test_skip_first():
    assert mean_latency([900, 10, 20], skip_first=True) == 15


def test_single_sample_is_kept():
    assert mean_latency([12], skip_first=True) == 12


def test_none_is_still_rejected():
    with pytest.raises(TypeError):
        mean_latency(None)
''', tests='''
def test_mean():
    assert mean_latency([10, 20, 30]) == 20


def test_empty():
    assert mean_latency([]) is None
''', **RULES),

    _fix("v_conversion_rate", "divzero", '''
def conversion_rate(*, signups: int, visits: int, digits: int = 4) -> float:
    """Share of visits that ended in a signup.

    Args:
        signups: Number of completed signups.
        visits: Number of landing page visits.
        digits: Decimals to keep.

    Returns:
        float: the ratio, 0.0 when visits is 0.

    Raises:
        ValueError: If one of the counts is negative.
    """
    if signups < 0 or visits < 0:
        raise ValueError("counts cannot be negative")
    return round(signups / visits, digits)
''', "return round(signups / visits, digits)", "Division by zero when visits is 0", "Returns: 0.0 when visits is 0",
         [("    return round(", "    if visits == 0:\n        return 0.0\n    return round(")], '''
def test_no_visits():
    assert conversion_rate(signups=0, visits=0) == 0.0


def test_no_visits_but_signups():
    assert conversion_rate(signups=3, visits=0, digits=2) == 0.0


def test_ratio_is_rounded():
    assert conversion_rate(signups=1, visits=3) == 0.3333
    assert conversion_rate(signups=2, visits=3, digits=1) == 0.7


def test_negative_counts():
    with pytest.raises(ValueError):
        conversion_rate(signups=-1, visits=0)
''', tests='''
def test_rate():
    assert conversion_rate(signups=5, visits=100) == 0.05


def test_zero_visits():
    assert conversion_rate(signups=0, visits=0) == 0.0
'''),

    _fix("v_weighted_score", "divzero", '''
class NoWeightError(ValueError):
    """The weights of a rubric add up to zero."""


def weighted_score(scores, weights):
    """Weighted mean of rubric scores.

    Parameters
    ----------
    scores : list of float
        One score per criterion.
    weights : list of float
        Weight of each criterion, same length as `scores`.

    Returns
    -------
    float

    Raises
    ------
    ValueError
        If the two lists differ in length.
    NoWeightError
        If the weights add up to zero.
    """
    if len(scores) != len(weights):
        raise ValueError("one weight per score is needed")
    weighted = sum(s * w for s, w in zip(scores, weights))
    return weighted / sum(weights)
''', "return weighted / sum(weights)", "Division by zero when the weights add up to 0",
         "Raises: NoWeightError if the weights add up to zero",
         [("    return weighted / sum(weights)",
           "    total = sum(weights)\n    if total == 0:\n        raise NoWeightError(\"the weights add up to zero\")\n    return weighted / total")], '''
def test_all_weights_zero():
    with pytest.raises(NoWeightError):
        weighted_score([4, 5], [0, 0])


def test_no_criteria():
    with pytest.raises(NoWeightError):
        weighted_score([], [])


def test_weights_count():
    assert weighted_score([1, 4], [1, 2]) == 3


def test_length_mismatch():
    with pytest.raises(ValueError) as info:
        weighted_score([1, 2], [1])
    assert not isinstance(info.value, NoWeightError)
''', tests='''
def test_mean():
    assert weighted_score([2, 4], [1, 1]) == 3


def test_zero_weights():
    with pytest.raises(NoWeightError):
        weighted_score([3], [0])
'''),

    _fix("v_running_mean", "divzero", '''
class RunningStats:
    """Mean and extremes of a stream, without keeping the values."""

    def __init__(self):
        self.count = 0
        self.total = 0.0
        self.highest = None

    def add(self, value: float) -> None:
        self.count += 1
        self.total += value
        if self.highest is None or value > self.highest:
            self.highest = value

    @property
    def mean(self) -> float | None:
        """Mean of everything added so far; None until the first value arrives."""
        return self.total / self.count

    def reset(self) -> None:
        self.__init__()
''', "return self.total / self.count", "Division by zero before the first value", "property docstring: None until the first value arrives",
         [("        return self.total / self.count", "        if self.count == 0:\n            return None\n        return self.total / self.count")], '''
def test_new_object_has_no_mean():
    assert RunningStats().mean is None


def test_mean_after_reset():
    s = RunningStats()
    s.add(4)
    s.reset()
    assert s.mean is None


def test_mean_is_still_a_property():
    s = RunningStats()
    for v in (1, 2, 6):
        s.add(v)
    assert s.mean == 3
    assert s.highest == 6


def test_zero_values_have_a_mean():
    s = RunningStats()
    s.add(0)
    assert s.mean == 0
''', tests='''
def test_mean_of_two():
    s = RunningStats()
    s.add(10)
    s.add(20)
    assert s.mean == 15


def test_mean_without_values():
    assert RunningStats().mean is None
'''),

    _fix("v_transfer_speed", "divzero", '''
from dataclasses import dataclass


@dataclass(frozen=True)
class Transfer:
    size: int       # bytes
    start: float    # seconds
    end: float


def speed(transfer: Transfer) -> float:
    """Bytes per second of a finished transfer.

    If the transfer took no measurable time (start equals end) the speed is reported as 0.0.
    An end before the start is a ValueError.
    """
    if transfer.end < transfer.start:
        raise ValueError("transfer ends before it starts")
    return transfer.size / (transfer.end - transfer.start)
''', "return transfer.size / (transfer.end - transfer.start)", "Division by zero when end equals start",
         "docstring: start equals end is reported as 0.0",
         [("    return transfer.size", "    if transfer.end == transfer.start:\n        return 0.0\n    return transfer.size")], '''
def test_instant_transfer():
    assert speed(Transfer(size=512, start=3.5, end=3.5)) == 0.0


def test_speed():
    assert speed(Transfer(size=300, start=2, end=4)) == 150


def test_wrong_order():
    with pytest.raises(ValueError):
        speed(Transfer(size=300, start=4, end=2))
''', tests='''
def test_one_second():
    assert speed(Transfer(1000, 0, 1)) == 1000


def test_same_start_and_end():
    assert speed(Transfer(1000, 5, 5)) == 0.0
'''),

    _fix("v_region_shares", "divzero", '''
from collections import defaultdict


# Percentage of the revenue per region, e.g. {"north": 62.5, "south": 37.5}.
# If nothing was sold (total revenue 0), every region that appears has a share of 0.0.
def region_shares(sales):
    revenue = defaultdict(float)
    for sale in sales:
        revenue[sale["region"]] += sale["amount"]
    total = sum(revenue.values())
    return {
        region: round(100 * amount / total, 1)
        for region, amount in revenue.items()
    }
''', "region: round(100 * amount / total, 1)", "Division by zero when total is 0", "comment: every region has a share of 0.0 if nothing was sold",
         [("    return {\n", "    if total == 0:\n        return {region: 0.0 for region in revenue}\n    return {\n")], '''
def test_free_samples_only():
    sales = [{"region": "east", "amount": 0}, {"region": "west", "amount": 0}]
    assert region_shares(sales) == {"east": 0.0, "west": 0.0}


def test_shares():
    sales = [{"region": "n", "amount": 5}, {"region": "s", "amount": 10}, {"region": "n", "amount": 1}]
    assert region_shares(sales) == {"n": 37.5, "s": 62.5}


def test_no_sales():
    assert region_shares([]) == {}
''', tests='''
def test_two_regions():
    assert region_shares([{"region": "a", "amount": 1}, {"region": "b", "amount": 3}]) == {"a": 25.0, "b": 75.0}


def test_nothing_sold():
    assert region_shares([{"region": "a", "amount": 0}]) == {"a": 0.0}
'''),

    _fix("v_active_sessions", "divzero", '''
def average_session_minutes(users, min_minutes=1):
    """
    Average session length of active users.

    A user is active when the account is enabled and the session lasted at least `min_minutes`.
    Returns 0 if no user is active.
    """
    if min_minutes < 0:
        raise ValueError("min_minutes must not be negative")

    active = [
        u["minutes"]
        for u in users
        if u.get("enabled", True) and u["minutes"] >= min_minutes
    ]
    return sum(active) / len(active)
''', "return sum(active) / len(active)", DIV, "docstring: returns 0 if no user is active",
         [("    return sum(active)", "    if not active:\n        return 0\n    return sum(active)")], '''
def test_users_but_none_active():
    assert average_session_minutes([{"minutes": 0}, {"minutes": 50, "enabled": False}]) == 0


def test_no_users():
    assert average_session_minutes([]) == 0


def test_only_active_users_count():
    assert average_session_minutes([{"minutes": 5}, {"minutes": 30}, {"minutes": 10}], min_minutes=10) == 20


def test_negative_minimum():
    with pytest.raises(ValueError):
        average_session_minutes([], min_minutes=-1)
''', tests='''
def test_average():
    assert average_session_minutes([{"minutes": 10}, {"minutes": 20}]) == 15


def test_nobody_active():
    assert average_session_minutes([{"minutes": 10, "enabled": False}]) == 0
''', **RULES),

    _fix("v_median_rent", "divzero", '''
def median_rent(listings, city):
    """Median monthly rent of the listings in a city.

    Returns:
        The middle rent (mean of the two middle rents for an even number of listings).
        If there are no listings in the city, returns None.
    """
    rents = sorted(l["rent"] for l in listings if l["city"] == city)
    middle = len(rents) // 2
    if len(rents) % 2:
        return rents[middle]
    return (rents[middle - 1] + rents[middle]) / 2
''', "return (rents[middle - 1] + rents[middle]) / 2", "Crashes with IndexError when the city has no listings",
         "Returns: None if there are no listings in the city",
         [("    middle = len(rents) // 2\n", "    if not rents:\n        return None\n    middle = len(rents) // 2\n")], '''
def test_unknown_city():
    assert median_rent([{"city": "Bonn", "rent": 700}], "Oslo") is None


def test_odd():
    data = [{"city": "Bonn", "rent": r} for r in (900, 500, 650)]
    assert median_rent(data, "Bonn") == 650


def test_even():
    data = [{"city": "Bonn", "rent": r} for r in (900, 500, 650, 700)] + [{"city": "Ulm", "rent": 1}]
    assert median_rent(data, "Bonn") == 675
''', tests='''
def test_single():
    assert median_rent([{"city": "Rome", "rent": 800}], "Rome") == 800


def test_no_listings():
    assert median_rent([], "Rome") is None
'''),

    _fix("v_shard_for", "divzero", '''
import zlib

NO_SHARD = -1


def shard_for(key: str, shards: list[str]) -> int:
    """Index of the shard that stores `key` (stable across processes).

    NO_SHARD is returned when the list of shards is empty.
    """
    digest = zlib.crc32(key.encode("utf-8"))
    return digest % len(shards)


def route(keys, shards):
    plan = {}
    for key in keys:
        plan.setdefault(shard_for(key, shards), []).append(key)
    return plan
''', "return digest % len(shards)", "Modulo by zero when there are no shards", "docstring: NO_SHARD when the list of shards is empty",
         [("    digest = zlib", "    if not shards:\n        return NO_SHARD\n    digest = zlib")], '''
def test_no_shards():
    assert shard_for("user:1", []) == -1


def test_route_without_shards():
    assert route(["a", "b"], []) == {-1: ["a", "b"]}


def test_index_is_stable():
    import zlib
    assert shard_for("user:77", ["a", "b", "c"]) == zlib.crc32(b"user:77") % 3


def test_single_shard():
    assert shard_for("anything", ["only"]) == 0
''', tests='''
def test_in_range():
    assert shard_for("k", ["a", "b"]) in (0, 1)


def test_empty_shards():
    assert shard_for("k", []) == NO_SHARD
'''),

    _fix("v_progress_text", "divzero", '''
class Progress:
    """Progress of a batch job as shown in the terminal."""

    def __init__(self, total: int, label: str = "job"):
        self.total = total
        self.label = label
        self.done = 0

    def step(self, n: int = 1) -> None:
        self.done = min(self.total, self.done + n)

    def __str__(self) -> str:
        """For example 'job: 3/4 (75%)'. A job with nothing to do shows 'job: 0/0 (100%)'."""
        return f"{self.label}: {self.done}/{self.total} ({self.done / self.total:.0%})"
''', "return f\"{self.label}: {self.done}/{self.total}", "Division by zero when total is 0", "docstring shows the text for a job with nothing to do",
         [("        return f\"{self.label}: {self.done}/{self.total} ({self.done / self.total:.0%})\"",
           "        share = self.done / self.total if self.total else 1\n        return f\"{self.label}: {self.done}/{self.total} ({share:.0%})\"")], '''
def test_nothing_to_do():
    assert str(Progress(0, "import")) == "import: 0/0 (100%)"


def test_halfway():
    p = Progress(8, "import")
    p.step(2)
    p.step()
    assert str(p) == "import: 3/8 (38%)"


def test_not_started():
    assert str(Progress(5)) == "job: 0/5 (0%)"
''', tests='''
def test_done():
    p = Progress(4)
    p.step(3)
    assert str(p) == "job: 3/4 (75%)"


def test_empty_job():
    assert str(Progress(0)) == "job: 0/0 (100%)"
'''),

    _fix("v_probe_hosts", "divzero", '''
import asyncio


async def average_response(hosts, probe, *, timeout=2.0):
    """Probe all hosts at the same time and average the response times.

    Parameters
    ----------
    hosts : iterable of str
    probe : coroutine function
        Called with a host, returns seconds.
    timeout : float
        Hosts that need longer are left out.

    Returns
    -------
    float or None
        Average in seconds; None if no host answered in time.
    """

    async def guarded(host):
        try:
            return await asyncio.wait_for(probe(host), timeout)
        except (asyncio.TimeoutError, OSError):
            return None

    answers = await asyncio.gather(*(guarded(h) for h in hosts))
    times = [a for a in answers if a is not None]
    return sum(times) / len(times)
''', "return sum(times) / len(times)", DIV, "Returns: None if no host answered in time",
         [("    return sum(times)", "    if not times:\n        return None\n    return sum(times)")], '''
async def flaky(host):
    if host.startswith("down"):
        raise OSError("unreachable")
    return float(host[-1])


def test_all_hosts_down():
    assert asyncio.run(average_response(["down1", "down2"], flaky)) is None


def test_no_hosts():
    assert asyncio.run(average_response([], flaky)) is None


def test_failed_hosts_are_left_out():
    assert asyncio.run(average_response(["a2", "down1", "b4"], flaky)) == 3


def test_instant_answer_counts():
    assert asyncio.run(average_response(["a0"], flaky)) == 0
''', tests='''
async def _ok(host):
    return 0.5


async def _refused(host):
    raise OSError("refused")


def test_average():
    assert asyncio.run(average_response(["a", "b"], _ok)) == 0.5


def test_nobody_answers():
    assert asyncio.run(average_response(["a"], _refused)) is None
''', **RULES),

    _fix("v_page_count", "divzero", '''
class Paginator:
    """Splits a result list into pages.

    ``page_size`` comes straight from the query string. A size of zero (or less) makes :meth:`pages`
    raise :class:`ValueError`; the web layer turns that into a 400 response.
    """

    def __init__(self, rows, page_size):
        self.rows = list(rows)
        self.page_size = page_size

    def pages(self):
        full, rest = divmod(len(self.rows), self.page_size)
        return full + (1 if rest else 0)

    def page(self, number):
        first = (number - 1) * self.page_size
        return self.rows[first:first + self.page_size]
''', "full, rest = divmod(len(self.rows), self.page_size)", "Division by zero when page_size is 0",
         "class docstring: a size of zero or less makes pages() raise ValueError",
         [("        full, rest", "        if self.page_size <= 0:\n            raise ValueError(\"page_size must be positive\")\n        full, rest")], '''
def test_size_zero():
    with pytest.raises(ValueError):
        Paginator([1, 2, 3], 0).pages()


def test_negative_size():
    with pytest.raises(ValueError):
        Paginator([1], -5).pages()


def test_partial_last_page():
    assert Paginator(range(11), 5).pages() == 3


def test_exact_and_empty():
    assert Paginator(range(10), 5).pages() == 2
    assert Paginator([], 5).pages() == 0
    assert Paginator(range(11), 5).page(3) == [10]
''', tests='''
def test_pages():
    assert Paginator([1, 2, 3], 2).pages() == 2


def test_zero_page_size():
    with pytest.raises(ValueError):
        Paginator([1, 2], 0).pages()
'''),
]


# ---------------- limits, ranges, off-by-one ----------------

BOUNDARY = [
    _fix("v_cart_quantity", "boundary", '''
class Cart:
    def __init__(self):
        self.lines = {}

    def set_quantity(self, sku: str, quantity: int) -> None:
        """Set the quantity of one article.

        The quantity must be between 1 and 99, otherwise ValueError; use remove() to drop an article.
        """
        if not sku:
            raise KeyError("sku is required")
        if quantity < 1:
            raise ValueError("quantity must be between 1 and 99")
        self.lines[sku] = quantity

    def remove(self, sku: str) -> None:
        self.lines.pop(sku, None)
''', "if quantity < 1:", "Upper limit of 'quantity' is not checked", "docstring: between 1 and 99, otherwise ValueError",
         [("if quantity < 1:", "if not 1 <= quantity <= 99:")], '''
def test_over_the_limit():
    cart = Cart()
    with pytest.raises(ValueError):
        cart.set_quantity("A1", 250)
    assert cart.lines == {}


def test_limits_are_allowed():
    cart = Cart()
    cart.set_quantity("A1", 1)
    cart.set_quantity("B2", 99)
    assert cart.lines == {"A1": 1, "B2": 99}


def test_just_outside():
    for bad in (0, 100, -3):
        with pytest.raises(ValueError):
            Cart().set_quantity("A1", bad)


def test_sku_still_required():
    with pytest.raises(KeyError):
        Cart().set_quantity("", 5)
''', tests='''
def test_normal_quantity():
    cart = Cart()
    cart.set_quantity("A1", 5)
    assert cart.lines["A1"] == 5


def test_hundred_is_too_many():
    with pytest.raises(ValueError):
        Cart().set_quantity("A1", 100)
'''),

    _fix("v_star_rating", "boundary", '''
def add_rating(ratings: dict, user: str, rating: int) -> float:
    """Store a star rating and return the new average.

    Args:
        ratings: Ratings by user; changed in place.
        user: Login of the reviewer. A second rating replaces the first.
        rating: Number of stars.

    Returns:
        The average of all ratings.

    Raises:
        ValueError: If the rating is outside 1-5.
    """
    if rating <= 1 or rating > 5:
        raise ValueError(f"rating must be 1-5, got {rating}")
    ratings[user] = rating
    return sum(ratings.values()) / len(ratings)
''', "if rating <= 1 or rating > 5:", "Boundary error: a rating of 1 is rejected", "Raises: only outside 1-5, so 1 is valid",
         [("rating <= 1", "rating < 1")], '''
def test_one_star_counts():
    ratings = {"ann": 5}
    assert add_rating(ratings, "bob", 1) == 3
    assert ratings["bob"] == 1


def test_five_stars():
    assert add_rating({}, "ann", 5) == 5


def test_outside():
    for bad in (0, 6, -1):
        with pytest.raises(ValueError):
            add_rating({}, "ann", bad)
''', tests='''
def test_lowest_rating():
    assert add_rating({}, "ann", 1) == 1


def test_zero_stars():
    with pytest.raises(ValueError):
        add_rating({}, "ann", 0)
'''),

    _fix("v_upload_batch", "boundary", '''
MAX_ITEMS = 500     # hard limit of the bulk endpoint
RETRIES = 3


class BatchTooLarge(Exception):
    """More items than the bulk endpoint accepts in one request."""


def upload_batch(items, send):
    """Send at most MAX_ITEMS items in one request and return the number sent.

    Larger batches are refused with BatchTooLarge before anything is sent. An empty batch is fine (returns 0, no request).
    """
    if not items:
        return 0
    if len(items) >= MAX_ITEMS:
        raise BatchTooLarge(f"{len(items)} items, limit is {MAX_ITEMS}")
    for attempt in range(RETRIES):
        if send(items):
            return len(items)
    raise ConnectionError("bulk endpoint did not accept the batch")
''', "if len(items) >= MAX_ITEMS:", "A batch of exactly MAX_ITEMS is refused", "docstring: at most MAX_ITEMS items, only larger batches are refused",
         [("len(items) >= MAX_ITEMS", "len(items) > MAX_ITEMS")], '''
def test_full_batch():
    sent = []
    assert upload_batch(["x"] * 500, lambda b: sent.append(len(b)) or True) == 500
    assert sent == [500]


def test_one_too_many():
    with pytest.raises(BatchTooLarge):
        upload_batch(list(range(501)), lambda b: True)


def test_empty_batch_sends_nothing():
    def send(_):
        raise AssertionError("must not be called")
    assert upload_batch([], send) == 0


def test_retries():
    answers = iter([False, False, True])
    assert upload_batch([1, 2], lambda b: next(answers)) == 2
''', tests='''
def test_limit_is_allowed():
    assert upload_batch(list(range(MAX_ITEMS)), lambda b: True) == MAX_ITEMS


def test_small_batch():
    assert upload_batch([1], lambda b: True) == 1
'''),

    _fix("v_sheet_row", "boundary", '''
class Sheet:
    """A worksheet in memory. Rows are numbered from 1, as on the screen."""

    def __init__(self, title, rows):
        self.title = title
        self._rows = [list(r) for r in rows]

    def __len__(self):
        return len(self._rows)

    def row(self, number):
        """Cells of the row with this number. There is no such row: IndexError."""
        return self._rows[number]

    def cell(self, number, column):
        return self.row(number)[column]
''', "return self._rows[number]", "Off-by-one: row numbers start at 1 but are used as list index", "class docstring: rows are numbered from 1; IndexError if there is no such row",
         [("        return self._rows[number]", "        if not 1 <= number <= len(self._rows):\n            raise IndexError(f\"no row {number}\")\n        return self._rows[number - 1]")], '''
def sheet():
    return Sheet("Q3", [["id", "name"], [1, "Ada"], [2, "Alan"]])


def test_second_row():
    assert sheet().row(2) == [1, "Ada"]


def test_last_row():
    assert sheet().row(3) == [2, "Alan"]


def test_no_row_zero():
    with pytest.raises(IndexError):
        sheet().row(0)


def test_behind_the_end():
    with pytest.raises(IndexError):
        sheet().row(4)


def test_cell():
    assert sheet().cell(3, 1) == "Alan"
''', tests='''
def test_first_row():
    assert Sheet("s", [["a"], ["b"]]).row(1) == ["a"]


def test_row_zero():
    with pytest.raises(IndexError):
        Sheet("s", [["a"], ["b"]]).row(0)
'''),

    _fix("v_valid_percent", "boundary", '''
import math


def is_valid_percent(value) -> bool:
    """True for a number that can be used as a percentage (a valid percent is 0 to 100 inclusive).

    Anything else gives False: text, None, NaN, numbers outside the range. Never raises.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if math.isnan(value):
        return False
    return 0 < value < 100
''', "return 0 < value < 100", "Comparison excludes the documented limits 0 and 100", "docstring: 0 to 100 inclusive",
         [("return 0 < value < 100", "return 0 <= value <= 100")], '''
def test_limits():
    assert is_valid_percent(0) is True
    assert is_valid_percent(100) is True
    assert is_valid_percent(0.0) is True


def test_outside():
    assert is_valid_percent(100.01) is False
    assert is_valid_percent(-0.5) is False


def test_other_types():
    for bad in ("50", None, True, float("nan")):
        assert is_valid_percent(bad) is False
''', tests='''
def test_middle():
    assert is_valid_percent(42)


def test_hundred():
    assert is_valid_percent(100)
'''),

    _fix("v_booking_days", "boundary", '''
from datetime import date, timedelta


def vacation_days(start: date, end: date, holidays: frozenset = frozenset()) -> list[date]:
    """Working days of a vacation request, inclusive of the end date.

    Saturdays, Sundays and `holidays` are not counted. An end before the start is a ValueError.
    """
    if end < start:
        raise ValueError("end is before start")
    length = (end - start).days
    days = [start + timedelta(days=n) for n in range(length)]
    return [d for d in days if d.weekday() < 5 and d not in holidays]
''', "days = [start + timedelta(days=n) for n in range(length)]", "Off-by-one in loop bound: the end date is left out", "docstring: inclusive of the end date",
         [("length = (end - start).days\n", "length = (end - start).days + 1\n")], '''
def test_whole_week():
    days = vacation_days(date(2026, 3, 2), date(2026, 3, 8))
    assert len(days) == 5
    assert days[-1] == date(2026, 3, 6)


def test_end_date_is_included():
    assert vacation_days(date(2026, 3, 2), date(2026, 3, 4))[-1] == date(2026, 3, 4)


def test_holiday_on_the_end_date():
    got = vacation_days(date(2026, 3, 2), date(2026, 3, 3), frozenset({date(2026, 3, 3)}))
    assert got == [date(2026, 3, 2)]


def test_wrong_order():
    with pytest.raises(ValueError):
        vacation_days(date(2026, 3, 3), date(2026, 3, 2))
''', tests='''
def test_single_day():
    assert vacation_days(date(2026, 3, 5), date(2026, 3, 5)) == [date(2026, 3, 5)]


def test_two_days():
    assert len(vacation_days(date(2026, 3, 9), date(2026, 3, 10))) == 2
'''),

    _fix("v_source_excerpt", "boundary", '''
def excerpt(source: str, start: int, end: int | None = None) -> list[str]:
    """Lines `start` to `end` of a file for a review comment.

    Line numbers begin at 1 and both ends are included, so excerpt(text, 3, 3) is one line.
    Without `end` only the line `start` is returned. Numbers after the last line are ignored.
    """
    if end is None:
        end = start
    if start < 1 or end < start:
        raise ValueError("invalid line range")
    lines = source.splitlines()
    return lines[start - 1:end - 1]
''', "return lines[start - 1:end - 1]", "Off-by-one: the last line of the range is dropped", "docstring: both ends are included",
         [("lines[start - 1:end - 1]", "lines[start - 1:end]")], '''
TEXT = "one\\ntwo\\nthree\\nfour"


def test_range():
    assert excerpt(TEXT, 2, 4) == ["two", "three", "four"]


def test_default_end():
    assert excerpt(TEXT, 4) == ["four"]


def test_past_the_end():
    assert excerpt(TEXT, 3, 99) == ["three", "four"]


def test_invalid():
    for start, end in ((0, 2), (3, 2)):
        with pytest.raises(ValueError):
            excerpt(TEXT, start, end)
''', tests='''
def test_one_line():
    assert excerpt("a\\nb\\nc", 3, 3) == ["c"]


def test_two_lines():
    assert excerpt("a\\nb\\nc", 1, 2) == ["a", "b"]
'''),

    _fix("v_route_length", "boundary", '''
from typing import NamedTuple


class Leg(NamedTuple):
    origin: str
    target: str
    km: float


def route_length(legs: list[Leg], *, detours: dict[str, float] | None = None) -> float:
    """Total length of a route in km: the sum of all legs plus the detour of every town we arrive in."""
    detours = detours or {}
    length = 0.0
    for leg in legs[1:]:
        length += leg.km
        length += detours.get(leg.target, 0)
    return length
''', "for leg in legs[1:]:", "The first element is skipped in the sum", "docstring: the sum of all legs",
         [("in legs[1:]:", "in legs:")], '''
ROUTE = [Leg("Ulm", "Bonn", 380.0), Leg("Bonn", "Koeln", 30.0)]


def test_all_legs():
    assert route_length(ROUTE) == 410


def test_detour_of_the_first_town():
    assert route_length(ROUTE, detours={"Bonn": 5, "Ulm": 100}) == 415


def test_no_legs():
    assert route_length([]) == 0
''', tests='''
def test_single_leg():
    assert route_length([Leg("a", "b", 12.5)]) == 12.5


def test_two_legs():
    assert route_length([Leg("a", "b", 10), Leg("b", "c", 5)]) == 15
'''),

    _fix("v_instalments", "boundary", '''
from decimal import ROUND_DOWN, Decimal

CENT = Decimal("0.01")


def instalments(amount: Decimal, months: int) -> list[tuple[int, Decimal]]:
    """Repayment plan with one (month, rate) entry for each month from 1 to `months` inclusive.

    All rates are equal, except that the last one also takes the rounding difference.
    """
    if months < 1:
        raise ValueError("months must be at least 1")
    rate = (amount / months).quantize(CENT, rounding=ROUND_DOWN)
    plan = [(month, rate) for month in range(1, months)]
    paid = rate * (months - 1)
    if plan:
        plan[-1] = (plan[-1][0], amount - paid)
    return plan
''', "plan = [(month, rate) for month in range(1, months)]", "Off-by-one in loop bound", "docstring: one entry for each month from 1 to months inclusive",
         [("range(1, months)]", "range(1, months + 1)]")], '''
def test_sum_is_the_amount():
    plan = instalments(Decimal("100.00"), 3)
    assert plan == [(1, Decimal("33.33")), (2, Decimal("33.33")), (3, Decimal("33.34"))]


def test_number_of_entries():
    assert [m for m, _ in instalments(Decimal("120"), 12)] == list(range(1, 13))


def test_single_month():
    assert instalments(Decimal("59.90"), 1) == [(1, Decimal("59.90"))]


def test_no_month():
    with pytest.raises(ValueError):
        instalments(Decimal("10"), 0)
''', tests='''
def test_two_months():
    assert instalments(Decimal("10.00"), 2) == [(1, Decimal("5.00")), (2, Decimal("5.00"))]


def test_one_month():
    assert len(instalments(Decimal("10.00"), 1)) == 1
'''),

    _fix("v_tail_log", "boundary", '''
from collections.abc import Sequence


class EventLog:
    def __init__(self, events: Sequence[str] = ()):
        self._events = list(events)

    def append(self, event: str) -> None:
        self._events.append(event)

    def tail(self, n: int = 10) -> list[str]:
        """The last `n` events, oldest first.

        tail(0) is an empty list; if there are fewer than `n` events, all of them are returned.

        :raises ValueError: if n is negative
        """
        if n < 0:
            raise ValueError("n must not be negative")
        return self._events[-n:]
''', "return self._events[-n:]", "Boundary error: n=0 returns every event", "docstring: tail(0) is an empty list",
         [("        return self._events[-n:]", "        if n == 0:\n            return []\n        return self._events[-n:]")], '''
def test_zero():
    assert EventLog(["x"]).tail(0) == []


def test_last_two():
    log = EventLog(["a", "b"])
    log.append("c")
    assert log.tail(2) == ["b", "c"]


def test_fewer_than_n():
    assert EventLog(["a", "b"]).tail(50) == ["a", "b"]


def test_empty_log():
    assert EventLog().tail() == []


def test_negative():
    with pytest.raises(ValueError):
        EventLog(["a"]).tail(-1)
''', tests='''
def test_tail_one():
    assert EventLog(["a", "b", "c"]).tail(1) == ["c"]


def test_tail_none_wanted():
    assert EventLog(["a", "b", "c"]).tail(0) == []
'''),

    _fix("v_search_page", "boundary", '''
PAGE_SIZE = 20


def search_page(hits, page=1, size=PAGE_SIZE):
    """One page of search results.

    Args:
        hits (list): All hits, best first.
        page (int): Page number; the first page is page 1.
        size (int): Hits per page.

    Returns:
        dict: ``items`` of the page, ``page``, and ``more`` (True if a later page has hits).

    Raises:
        ValueError: If page or size is less than 1.
    """
    if page < 1 or size < 1:
        raise ValueError("page and size start at 1")
    offset = page * size
    items = hits[offset:offset + size]
    return {"items": items, "page": page, "more": offset + size < len(hits)}
''', "offset = page * size", "Pagination skips the first page", "Args: the first page is page 1",
         [("offset = page * size", "offset = (page - 1) * size")], '''
def test_second_page():
    got = search_page(list(range(45)), page=2)
    assert got["items"] == list(range(20, 40))
    assert got["more"] is True


def test_last_page():
    got = search_page(list("abcde"), page=3, size=2)
    assert got == {"items": ["e"], "page": 3, "more": False}


def test_exactly_full():
    assert search_page([1, 2], size=2)["more"] is False


def test_page_zero():
    with pytest.raises(ValueError):
        search_page([1], page=0)
''', tests='''
def test_first_page():
    assert search_page([1, 2, 3], page=1, size=2)["items"] == [1, 2]


def test_more():
    assert search_page([1, 2, 3], page=1, size=2)["more"] is True
'''),

    _fix("v_prepaid_card", "boundary", '''
class InsufficientFunds(Exception):
    pass


class PrepaidCard:
    """Prepaid card. The balance may go down to exactly 0 but never below (InsufficientFunds)."""

    def __init__(self, balance_cents: int = 0):
        self.balance_cents = balance_cents
        self.history: list[int] = []

    def pay(self, cents: int) -> int:
        """Pay and return the remaining balance. The amount has to be positive."""
        if cents <= 0:
            raise ValueError("amount has to be positive")
        if cents >= self.balance_cents:
            raise InsufficientFunds(f"balance is {self.balance_cents}")
        self.balance_cents -= cents
        self.history.append(-cents)
        return self.balance_cents
''', "if cents >= self.balance_cents:", "Boundary error: the whole balance cannot be spent", "class docstring: the balance may go down to exactly 0",
         [("cents >= self.balance_cents", "cents > self.balance_cents")], '''
def test_spend_everything():
    card = PrepaidCard(1999)
    assert card.pay(1999) == 0
    assert card.history == [-1999]


def test_one_cent_too_much():
    card = PrepaidCard(300)
    with pytest.raises(InsufficientFunds):
        card.pay(301)
    assert card.balance_cents == 300 and card.history == []


def test_not_positive():
    for bad in (0, -5):
        with pytest.raises(ValueError):
            PrepaidCard(10).pay(bad)


def test_partial():
    assert PrepaidCard(50).pay(20) == 30
''', tests='''
def test_pay_all():
    assert PrepaidCard(500).pay(500) == 0


def test_too_much():
    with pytest.raises(InsufficientFunds):
        PrepaidCard(500).pay(600)
'''),

    _fix("v_refund_amount", "boundary", '''
from dataclasses import dataclass, field


@dataclass
class Payment:
    """A captured card payment, in cents."""

    captured: int
    refunds: list[int] = field(default_factory=list)

    @property
    def refundable(self) -> int:
        return self.captured - sum(self.refunds)

    def refund(self, amount: int, *, reason: str) -> int:
        """Refund part of the payment or all of it.

        Returns the amount that can still be refunded.
        Raises ValueError if the amount is not positive or exceeds what is still refundable.
        """
        if not reason:
            raise ValueError("a reason is required")
        self.refunds.append(amount)
        return self.refundable
''', "self.refunds.append(amount)", "'amount' is never validated", "docstring: ValueError if not positive or more than refundable",
         [("        self.refunds.append(amount)", "        if amount <= 0 or amount > self.refundable:\n            raise ValueError(\"invalid refund amount\")\n        self.refunds.append(amount)")], '''
def test_zero_and_negative():
    p = Payment(1000)
    for bad in (0, -250):
        with pytest.raises(ValueError):
            p.refund(bad, reason="damaged")
    assert p.refunds == []


def test_more_than_is_left():
    p = Payment(1000)
    p.refund(700, reason="damaged")
    with pytest.raises(ValueError):
        p.refund(301, reason="damaged")
    assert p.refundable == 300


def test_refund_all():
    p = Payment(1000)
    assert p.refund(400, reason="late") == 600
    assert p.refund(600, reason="late") == 0


def test_reason_is_required():
    with pytest.raises(ValueError):
        Payment(10).refund(5, reason="")
''', tests='''
def test_partial_refund():
    assert Payment(100).refund(40, reason="x") == 60


def test_negative_refund():
    with pytest.raises(ValueError):
        Payment(100).refund(-1, reason="x")


def test_refund_too_large():
    with pytest.raises(ValueError):
        Payment(100).refund(101, reason="x")
''', **RULES),
]


# ---------------- order and selection ----------------

ORDER = [
    _fix("v_leaderboard", "sort", '''
def leaderboard(results, n=10):
    """Leaderboard of a tournament.

    :param results: iterable of ``(player, points)``; a player can appear several times, points are added up
    :param n: number of places
    :returns: list of ``(player, points)`` with the n best players, highest points first
    """
    points = {}
    for player, scored in results:
        points[player] = points.get(player, 0) + scored
    table = list(points.items())
    table.sort(key=lambda entry: entry[1])
    return table[:n]
''', "table.sort(key=lambda entry: entry[1])", SORT, "docstring: the n best players, highest points first",
         [("key=lambda entry: entry[1])", "key=lambda entry: entry[1], reverse=True)")], '''
def test_points_are_added_up():
    results = [("kim", 3), ("lee", 5), ("kim", 4), ("max", 1)]
    assert leaderboard(results, 2) == [("kim", 7), ("lee", 5)]


def test_fewer_players_than_places():
    assert leaderboard([("a", 1), ("b", 2)]) == [("b", 2), ("a", 1)]


def test_no_places():
    assert leaderboard([("a", 1)], 0) == []
''', tests='''
def test_best_first():
    assert leaderboard([("a", 1), ("b", 9), ("c", 5)], 3) == [("b", 9), ("c", 5), ("a", 1)]


def test_winner():
    assert leaderboard([("a", 1), ("b", 9)], 1) == [("b", 9)]
''', **RULES),

    _fix("v_cheapest_offers", "sort", '''
import heapq
from operator import itemgetter


def cheapest_offers(offers: list[dict], *, limit: int = 3, currency: str = "EUR") -> list[dict]:
    """Return the `limit` cheapest offers in one currency, cheapest first."""
    candidates = [
        offer
        for offer in offers
        if offer["currency"] == currency and not offer.get("expired")
    ]
    return heapq.nlargest(limit, candidates, key=itemgetter("price"))
''', "return heapq.nlargest(", "Returns the largest instead of the smallest values", "docstring: the cheapest offers, cheapest first",
         [("heapq.nlargest", "heapq.nsmallest")], '''
def offer(price, **kw):
    return {"price": price, "currency": "EUR", **kw}


def test_order_and_limit():
    got = cheapest_offers([offer(9), offer(2), offer(7), offer(4)], limit=3)
    assert [o["price"] for o in got] == [2, 4, 7]


def test_filters():
    got = cheapest_offers([offer(1, expired=True), offer(8), offer(5, currency="USD"), offer(6)])
    assert [o["price"] for o in got] == [6, 8]


def test_nothing():
    assert cheapest_offers([]) == []
''', tests='''
def test_cheapest():
    offers = [{"price": 30, "currency": "EUR"}, {"price": 10, "currency": "EUR"}, {"price": 20, "currency": "EUR"}]
    assert cheapest_offers(offers, limit=1) == [{"price": 10, "currency": "EUR"}]
'''),

    _fix("v_recent_posts", "sort", '''
from dataclasses import dataclass
from datetime import datetime


@dataclass
class Post:
    slug: str
    published: datetime
    draft: bool = False


class Blog:
    def __init__(self, posts):
        self.posts = posts

    def recent(self, n=5):
        """The n most recent posts for the front page, newest first. Drafts are never shown."""
        visible = [p for p in self.posts if not p.draft]
        return sorted(visible, key=lambda p: p.published)[-n:]
''', "return sorted(visible, key=lambda p: p.published)[-n:]", SORT, "docstring: newest first",
         [("key=lambda p: p.published)[-n:]", "key=lambda p: p.published, reverse=True)[:n]")], '''
def post(slug, day, **kw):
    return Post(slug, datetime(2026, 5, day), **kw)


def test_newest_first():
    blog = Blog([post("b", 2), post("d", 9), post("a", 1), post("c", 4)])
    assert [p.slug for p in blog.recent(3)] == ["d", "c", "b"]


def test_drafts():
    blog = Blog([post("x", 20, draft=True), post("y", 3), post("z", 5)])
    assert [p.slug for p in blog.recent()] == ["z", "y"]


def test_posts_are_not_reordered():
    posts = [post("b", 2), post("a", 1), post("c", 4)]
    Blog(posts).recent(2)
    assert [p.slug for p in posts] == ["b", "a", "c"]
''', tests='''
def test_two_posts():
    old, new = Post("old", datetime(2025, 1, 1)), Post("new", datetime(2026, 1, 1))
    assert Blog([old, new]).recent(2) == [new, old]


def test_latest():
    old, new = Post("old", datetime(2025, 1, 1)), Post("new", datetime(2026, 1, 1))
    assert Blog([new, old]).recent(1) == [new]
''', **RULES),

    _fix("v_least_loaded", "sort", '''
from dataclasses import dataclass


@dataclass
class Worker:
    name: str
    load: float
    healthy: bool = True


# Order in which the scheduler tries the workers: least loaded first, unhealthy ones are skipped.
def candidates(workers: list[Worker], max_load: float = 0.9) -> list[str]:
    usable = [w for w in workers if w.healthy and w.load <= max_load]
    usable.sort(key=lambda w: -w.load)
    return [w.name for w in usable]
''', "usable.sort(key=lambda w: -w.load)", SORT, "comment above the function: least loaded first",
         [("key=lambda w: -w.load", "key=lambda w: w.load")], '''
def test_order():
    ws = [Worker("a", 0.5), Worker("b", 0.1), Worker("c", 0.8), Worker("d", 0.3)]
    assert candidates(ws) == ["b", "d", "a", "c"]


def test_skipped_workers():
    ws = [Worker("a", 0.95), Worker("b", 0.2, healthy=False), Worker("c", 0.9), Worker("d", 0.4)]
    assert candidates(ws) == ["d", "c"]


def test_input_is_not_changed():
    ws = [Worker("a", 0.1), Worker("b", 0.5), Worker("c", 0.3)]
    candidates(ws)
    assert [w.name for w in ws] == ["a", "b", "c"]
''', tests='''
def test_least_loaded_first():
    assert candidates([Worker("busy", 0.7), Worker("idle", 0.0)]) == ["idle", "busy"]
''', **RULES),

    _fix("v_best_quote", "sort", '''
def best_quote(quotes, weight_kg, *, express=False):
    """Pick the carrier for a parcel.

    Only carriers that take the weight (and offer express, if asked for) are considered. The cheapest one wins;
    with equal prices the faster one. Returns the name of the carrier or None if nobody takes the parcel.
    """
    possible = [
        q for q in quotes
        if q["max_kg"] >= weight_kg and (q["express"] or not express)
    ]
    if not possible:
        return None
    best = max(possible, key=lambda q: (q["price"], q["days"]))
    return best["carrier"]
''', "best = max(possible, key=lambda q: (q[\"price\"], q[\"days\"]))", "Picks the most expensive quote instead of the cheapest",
         "docstring: the cheapest one wins, with equal prices the faster one",
         [("best = max(", "best = min(")], '''
def q(carrier, price, days=2, max_kg=30, express=False):
    return {"carrier": carrier, "price": price, "days": days, "max_kg": max_kg, "express": express}


def test_cheapest():
    assert best_quote([q("slow", 9), q("post", 4), q("air", 21)], 5) == "post"


def test_tie_goes_to_the_faster():
    assert best_quote([q("a", 5, days=4), q("b", 5, days=1), q("c", 8, days=1)], 5) == "b"


def test_weight_and_express():
    quotes = [q("a", 3, max_kg=2), q("b", 6), q("c", 12, express=True)]
    assert best_quote(quotes, 10) == "b"
    assert best_quote(quotes, 10, express=True) == "c"


def test_nobody():
    assert best_quote([q("a", 3, max_kg=2)], 10) is None
''', tests='''
def test_two_quotes():
    quotes = [{"carrier": "x", "price": 10, "days": 1, "max_kg": 5, "express": False},
              {"carrier": "y", "price": 7, "days": 3, "max_kg": 5, "express": False}]
    assert best_quote(quotes, 1) == "y"
'''),

    _fix("v_ticket_queue", "sort", '''
from dataclasses import dataclass


@dataclass(frozen=True)
class Ticket:
    title: str
    priority: int   # 1 = low ... 5 = urgent


class Queue:
    def __init__(self):
        self._tickets: list[Ticket] = []

    def add(self, ticket: Ticket) -> "Queue":
        self._tickets.append(ticket)
        return self

    def ordered(self) -> list[Ticket]:
        """Tickets by priority, the highest first; tickets of the same priority are in A-Z order of the title."""
        return sorted(
            self._tickets,
            key=lambda t: (t.priority, t.title.lower()),
        )
''', "key=lambda t: (t.priority, t.title.lower()),", SORT, "docstring: highest priority first, same priority A-Z",
         [("(t.priority, t.title", "(-t.priority, t.title")], '''
def titles(*pairs):
    q = Queue()
    for title, priority in pairs:
        q.add(Ticket(title, priority))
    return [t.title for t in q.ordered()]


def test_priority_then_title():
    assert titles(("login", 2), ("crash", 5), ("Backup", 5), ("typo", 1), ("cache", 2)) == [
        "Backup", "crash", "cache", "login", "typo"]


def test_same_priority():
    assert titles(("b", 3), ("C", 3), ("a", 3)) == ["a", "b", "C"]


def test_empty():
    assert Queue().ordered() == []
''', tests='''
def test_urgent_first():
    q = Queue().add(Ticket("a", 1)).add(Ticket("b", 5))
    assert [t.title for t in q.ordered()] == ["b", "a"]


def test_alphabetical_tie():
    q = Queue().add(Ticket("z", 3)).add(Ticket("c", 3))
    assert [t.title for t in q.ordered()] == ["c", "z"]
''', **RULES),

    _fix("v_top_spenders", "sort", '''
from collections import Counter


def top_spenders(orders, count=5):
    spent = Counter()
    for order in orders:
        if order["status"] == "cancelled":
            continue
        spent[order["customer_id"]] += order["total"]
    ranking = sorted(spent.items(), key=lambda item: item[1], reverse=False)
    return [customer_id for customer_id, _ in ranking[:count]]


def is_vip(orders, customer_id):
    return customer_id in top_spenders(orders, count=2)
''', "ranking = sorted(spent.items(), key=lambda item: item[1], reverse=False)", SORT, "name: top_spenders, used for is_vip",
         [("reverse=False", "reverse=True")], '''
def order(cid, total, status="paid"):
    return {"customer_id": cid, "total": total, "status": status}


ORDERS = [order(1, 50), order(2, 300), order(3, 20), order(1, 100), order(4, 900, "cancelled"), order(4, 60)]


def test_ranking():
    assert top_spenders(ORDERS, 3) == [2, 1, 4]


def test_vip():
    assert is_vip(ORDERS, 1)
    assert not is_vip(ORDERS, 3)


def test_no_orders():
    assert top_spenders([]) == []
''', tests='''
def test_biggest_spender():
    orders = [{"customer_id": "a", "total": 5, "status": "paid"}, {"customer_id": "b", "total": 8, "status": "paid"}]
    assert top_spenders(orders, 1) == ["b"]
''', **RULES),

    _fix("v_oldest_tasks", "sort", '''
from datetime import datetime, timezone


def stale_tasks(tasks, *, older_than_days, now=None):
    """Open tasks without activity for more than `older_than_days` days.

    Yields
    ------
    str
        Titles, longest untouched task first, so that the weekly mail starts with the worst offender.
    """
    now = now or datetime.now(timezone.utc)
    stale = []
    for task in tasks:
        idle = now - task["updated"]
        if not task["done"] and idle.days > older_than_days:
            stale.append(task)
    for task in sorted(stale, key=lambda t: t["updated"], reverse=True):
        yield task["title"]
''', "for task in sorted(stale, key=lambda t: t[\"updated\"], reverse=True):", SORT, "docstring: longest untouched task first",
         [(", reverse=True):", "):")], '''
NOW = datetime(2026, 6, 30, tzinfo=timezone.utc)


def task(title, day, done=False, month=6):
    return {"title": title, "updated": datetime(2026, month, day, tzinfo=timezone.utc), "done": done}


def test_order():
    tasks = [task("b", 10), task("a", 3), task("c", 15), task("z", 1, month=2)]
    assert list(stale_tasks(tasks, older_than_days=7, now=NOW)) == ["z", "a", "b", "c"]


def test_filter():
    tasks = [task("done", 1, done=True), task("fresh", 29), task("limit", 23), task("old", 22)]
    assert list(stale_tasks(tasks, older_than_days=7, now=NOW)) == ["old"]
''', tests='''
def test_oldest_first():
    now = datetime(2026, 1, 31, tzinfo=timezone.utc)
    tasks = [{"title": "newer", "updated": datetime(2026, 1, 9, tzinfo=timezone.utc), "done": False},
             {"title": "older", "updated": datetime(2026, 1, 2, tzinfo=timezone.utc), "done": False}]
    assert list(stale_tasks(tasks, older_than_days=5, now=now)) == ["older", "newer"]
'''),
]


# ---------------- files and connections that stay open ----------------

RESOURCE = [
    _fix("v_stock_report", "resource", '''
import sqlite3


def low_stock(db_path, threshold=5):
    """SKUs whose stock is below the threshold, in alphabetical order."""
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM stock")
    if cursor.fetchone()[0] == 0:
        return []
    cursor.execute("SELECT sku FROM stock WHERE amount < ? ORDER BY sku", (threshold,))
    skus = [row[0] for row in cursor.fetchall()]
    return skus
''', "conn = sqlite3.connect(db_path)", LEAK, "resource rule: the function owns the connection and returns only plain data",
         [("import sqlite3\n", "import sqlite3\nfrom contextlib import closing\n"), ('''    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM stock")
    if cursor.fetchone()[0] == 0:
        return []
    cursor.execute("SELECT sku FROM stock WHERE amount < ? ORDER BY sku", (threshold,))
    skus = [row[0] for row in cursor.fetchall()]
    return skus
''', '''    with closing(sqlite3.connect(db_path)) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM stock")
        if cursor.fetchone()[0] == 0:
            return []
        cursor.execute("SELECT sku FROM stock WHERE amount < ? ORDER BY sku", (threshold,))
        skus = [row[0] for row in cursor.fetchall()]
        return skus
''')], TRACK_DB + '''
TABLE = "CREATE TABLE stock (sku TEXT, amount INTEGER);"


def test_rows_and_closed():
    path = make_db(TABLE + "INSERT INTO stock VALUES ('b', 1), ('c', 9), ('a', 4)")
    assert low_stock(path) == ["a", "b"]
    assert low_stock(path, threshold=2) == ["b"]
    assert all_closed()


def test_closed_on_early_return():
    assert low_stock(make_db(TABLE)) == []
    assert all_closed()


def test_closed_on_error():
    with pytest.raises(sqlite3.OperationalError):
        low_stock(make_db("CREATE TABLE other (x)"))
    assert all_closed()
''', **RULES),

    _fix("v_mark_invoices", "resource", '''
import logging
import sqlite3

logger = logging.getLogger("billing")


def mark_paid(db_path: str, invoice_ids: list[int]) -> int:
    """Mark invoices as paid and return how many were changed."""
    conn = sqlite3.connect(db_path)
    changed = 0
    for invoice_id in invoice_ids:
        cur = conn.execute(
            "UPDATE invoices SET paid = 1 WHERE id = ? AND paid = 0",
            (invoice_id,),
        )
        changed += cur.rowcount
    conn.commit()
    logger.info("%d invoices marked as paid", changed)
    conn.close()
    return changed
''', "conn = sqlite3.connect(db_path)", "Connection is only closed when nothing fails", "resource rule: close also when an UPDATE raises",
         [('''    changed = 0
    for invoice_id in invoice_ids:
        cur = conn.execute(
            "UPDATE invoices SET paid = 1 WHERE id = ? AND paid = 0",
            (invoice_id,),
        )
        changed += cur.rowcount
    conn.commit()
    logger.info("%d invoices marked as paid", changed)
    conn.close()
    return changed
''', '''    try:
        changed = 0
        for invoice_id in invoice_ids:
            cur = conn.execute(
                "UPDATE invoices SET paid = 1 WHERE id = ? AND paid = 0",
                (invoice_id,),
            )
            changed += cur.rowcount
        conn.commit()
        logger.info("%d invoices marked as paid", changed)
    finally:
        conn.close()
    return changed
''')], TRACK_DB + '''
TABLE = "CREATE TABLE invoices (id INTEGER, paid INTEGER);"


def test_changes_are_saved():
    path = make_db(TABLE + "INSERT INTO invoices VALUES (1, 0), (2, 1), (3, 0)")
    assert mark_paid(path, [1, 2, 99]) == 1
    conn = _connect(path)
    assert conn.execute("SELECT id FROM invoices WHERE paid = 1 ORDER BY id").fetchall() == [(1,), (2,)]
    conn.close()
    assert all_closed()


def test_closed_on_error():
    with pytest.raises(sqlite3.OperationalError):
        mark_paid(make_db("CREATE TABLE other (x)"), [1])
    assert all_closed()


def test_nothing_saved_when_one_update_fails():
    path = make_db(TABLE + "INSERT INTO invoices VALUES (1, 0)")
    with pytest.raises(sqlite3.Error):
        mark_paid(path, [1, object()])
    conn = _connect(path)
    assert conn.execute("SELECT paid FROM invoices").fetchall() == [(0,)]
    conn.close()
    assert all_closed()
'''),

    _fix("v_redact_copy", "resource", '''
import re

CARD = re.compile(r"\\b\\d{12,19}\\b")


def redact_copy(source_path, target_path):
    """Copy a log file and replace card numbers by [card]. Returns the number of changed lines."""
    source = open(source_path, encoding="utf-8")
    target = open(target_path, "w", encoding="utf-8")
    changed = 0
    for line in source:
        clean = CARD.sub("[card]", line)
        if clean != line:
            changed += 1
        target.write(clean)
    return changed
''', "target = open(target_path, \"w\", encoding=\"utf-8\")", "Files are opened but never closed", "resource rule: both files belong to the function",
         [('''    source = open(source_path, encoding="utf-8")
    target = open(target_path, "w", encoding="utf-8")
    changed = 0
    for line in source:
        clean = CARD.sub("[card]", line)
        if clean != line:
            changed += 1
        target.write(clean)
    return changed
''', '''    changed = 0
    with open(source_path, encoding="utf-8") as source, open(target_path, "w", encoding="utf-8") as target:
        for line in source:
            clean = CARD.sub("[card]", line)
            if clean != line:
                changed += 1
            target.write(clean)
    return changed
''')], TRACK_OPEN + '''
def test_copy_is_complete_and_closed():
    folder = tempfile.mkdtemp()
    src = write_file(folder, "a.log", "paid 4111111111111111\\nok 12\\n")
    out = os.path.join(folder, "b.log")
    assert redact_copy(src, out) == 1
    assert all_closed()
    with _open(out, encoding="utf-8") as f:
        assert f.read() == "paid [card]\\nok 12\\n"


def test_empty_log():
    folder = tempfile.mkdtemp()
    out = os.path.join(folder, "b.log")
    assert redact_copy(write_file(folder, "a.log", ""), out) == 0
    assert os.path.getsize(out) == 0
    assert all_closed()


def test_missing_target_folder():
    folder = tempfile.mkdtemp()
    src = write_file(folder, "a.log", "x\\n")
    with pytest.raises(FileNotFoundError):
        redact_copy(src, os.path.join(folder, "nope", "b.log"))
    assert all_closed()
''', **RULES),

    _fix("v_merge_settings", "resource", '''
import json
import os


class SettingsLoader:
    """Merges JSON settings files; later files win. Files that do not exist are skipped."""

    def __init__(self, *paths):
        self.paths = paths

    def load(self):
        merged = {}
        for path in self.paths:
            if not os.path.exists(path):
                continue
            handle = open(path, encoding="utf-8")
            try:
                data = json.load(handle)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}: not valid JSON") from exc
            merged.update(data)
        return merged
''', "handle = open(path, encoding=\"utf-8\")", "A file is left open in every pass of the loop", "resource rule: each file is read completely inside the loop",
         [('''            handle = open(path, encoding="utf-8")
            try:
                data = json.load(handle)
            except json''', '''            try:
                with open(path, encoding="utf-8") as handle:
                    data = json.load(handle)
            except json''')], TRACK_OPEN + '''
def test_later_files_win():
    d = tempfile.mkdtemp()
    a = write_file(d, "a.json", '{"port": 80, "debug": false}')
    b = write_file(d, "b.json", '{"port": 8080}')
    assert SettingsLoader(a, os.path.join(d, "missing.json"), b).load() == {"port": 8080, "debug": False}
    assert all_closed()


def test_broken_file():
    d = tempfile.mkdtemp()
    bad = write_file(d, "bad.json", "{")
    with pytest.raises(ValueError, match="not valid JSON"):
        SettingsLoader(bad).load()
    assert all_closed()


def test_nothing_to_load():
    assert SettingsLoader().load() == {}
''', **RULES),

    _fix("v_archive_manifest", "resource", '''
import json
import zipfile


def read_manifest(path: str) -> dict:
    """Read manifest.json of a plugin archive.

    An archive without a manifest gives an empty dict. A manifest without a name is a ValueError.
    """
    archive = zipfile.ZipFile(path)
    if "manifest.json" not in archive.namelist():
        return {}
    manifest = json.loads(archive.read("manifest.json"))
    if not manifest.get("name"):
        raise ValueError("manifest has no name")
    manifest["files"] = len(archive.namelist()) - 1
    return manifest
''', "archive = zipfile.ZipFile(path)", "The archive is never closed", "resource rule: only plain data leaves the function",
         [('''    archive = zipfile.ZipFile(path)
    if "manifest.json" not in archive.namelist():
        return {}
    manifest = json.loads(archive.read("manifest.json"))
    if not manifest.get("name"):
        raise ValueError("manifest has no name")
    manifest["files"] = len(archive.namelist()) - 1
    return manifest
''', '''    with zipfile.ZipFile(path) as archive:
        if "manifest.json" not in archive.namelist():
            return {}
        manifest = json.loads(archive.read("manifest.json"))
        if not manifest.get("name"):
            raise ValueError("manifest has no name")
        manifest["files"] = len(archive.namelist()) - 1
        return manifest
''')], '''
import tempfile
import zipfile

ARCHIVES = []
_init = zipfile.ZipFile.__init__


def tracking_init(self, *args, **kwargs):
    _init(self, *args, **kwargs)
    ARCHIVES.append(self)


def make(files):
    path = os.path.join(tempfile.mkdtemp(), "p.zip")
    with zipfile.ZipFile(path, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return path


def closed_after(call):
    ARCHIVES.clear()
    zipfile.ZipFile.__init__ = tracking_init
    try:
        call()
    finally:
        zipfile.ZipFile.__init__ = _init
    return all(z.fp is None for z in ARCHIVES)


def test_manifest():
    path = make({"manifest.json": '{"name": "dark-mode"}', "main.js": "", "style.css": ""})
    assert read_manifest(path) == {"name": "dark-mode", "files": 2}
    assert closed_after(lambda: read_manifest(path))


def test_no_manifest():
    path = make({"main.js": ""})
    assert read_manifest(path) == {}
    assert closed_after(lambda: read_manifest(path))


def test_no_name():
    path = make({"manifest.json": "{}"})

    def call():
        with pytest.raises(ValueError):
            read_manifest(path)
    assert closed_after(call)
'''),

    _fix("v_fetch_rates", "resource", '''
import json
import urllib.request

RATES_URL = "https://rates.invalid/latest?base="


def fetch_rates(base, symbols=None, timeout=10):
    """Download exchange rates.

    :param base: currency code such as ``"EUR"``
    :param symbols: only these currencies (default: all)
    :raises RuntimeError: if the service does not answer with status 200
    :rtype: dict[str, float]
    """
    response = urllib.request.urlopen(RATES_URL + base.upper(), timeout=timeout)
    if response.status != 200:
        raise RuntimeError(f"rates service answered {response.status}")
    rates = json.loads(response.read().decode("utf-8"))["rates"]
    if symbols:
        return {code: rates[code] for code in symbols if code in rates}
    return rates
''', "response = urllib.request.urlopen(", "HTTP response is never closed", "resource rule: the response belongs to the function",
         [('''    response = urllib.request.urlopen(RATES_URL + base.upper(), timeout=timeout)
    if response.status != 200:
        raise RuntimeError(f"rates service answered {response.status}")
    rates = json.loads(response.read().decode("utf-8"))["rates"]
''', '''    with urllib.request.urlopen(RATES_URL + base.upper(), timeout=timeout) as response:
        if response.status != 200:
            raise RuntimeError(f"rates service answered {response.status}")
        rates = json.loads(response.read().decode("utf-8"))["rates"]
''')], '''
import urllib.request


class FakeResponse:
    def __init__(self, status, body):
        self.status, self.body, self.closed = status, body, False

    def read(self):
        assert not self.closed, "read after close"
        return self.body

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def serve(status, body):
    response = FakeResponse(status, body)
    urls = []

    def urlopen(url, *args, **kwargs):
        urls.append(url)
        return response
    urllib.request.urlopen = urlopen
    return response, urls


def test_all_rates():
    response, urls = serve(200, b'{"rates": {"USD": 1.1, "CHF": 0.9}}')
    assert fetch_rates("eur") == {"USD": 1.1, "CHF": 0.9}
    assert urls[0].endswith("base=EUR")
    assert response.closed


def test_symbols():
    response, _ = serve(200, b'{"rates": {"USD": 1.1, "CHF": 0.9}}')
    assert fetch_rates("EUR", symbols=["CHF", "XXX"]) == {"CHF": 0.9}
    assert response.closed


def test_error_status():
    response, _ = serve(503, b"")
    with pytest.raises(RuntimeError):
        fetch_rates("EUR")
    assert response.closed
''', **RULES),

    _fix("v_parse_hosts", "resource", '''
class HostsError(Exception):
    pass


def parse_hosts(path, strict=False):
    """Read a hosts file into {name: address}.

    Comments and blank lines are ignored. A line without a name is skipped, or raises HostsError if `strict`.
    A file that cannot be read gives an empty result.
    """
    hosts = {}
    try:
        f = open(path, encoding="utf-8")
        for number, raw in enumerate(f, 1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            address, *names = line.split()
            if not names:
                if strict:
                    raise HostsError(f"line {number}: no host name")
                continue
            for name in names:
                hosts[name] = address
    except OSError:
        return {}
    return hosts
''', "f = open(path, encoding=\"utf-8\")", "File handle is never closed", "resource rule; a missing file still gives an empty result",
         [('''        f = open(path, encoding="utf-8")
        for number, raw in enumerate(f, 1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            address, *names = line.split()
            if not names:
                if strict:
                    raise HostsError(f"line {number}: no host name")
                continue
            for name in names:
                hosts[name] = address
''', '''        with open(path, encoding="utf-8") as f:
            for number, raw in enumerate(f, 1):
                line = raw.split("#", 1)[0].strip()
                if not line:
                    continue
                address, *names = line.split()
                if not names:
                    if strict:
                        raise HostsError(f"line {number}: no host name")
                    continue
                for name in names:
                    hosts[name] = address
''')], TRACK_OPEN + '''
def hosts_file(text):
    return write_file(tempfile.mkdtemp(), "hosts", text)


def test_parse():
    path = hosts_file("# local\\n127.0.0.1 localhost lo  # loop\\n\\n10.0.0.7\\n10.0.0.8 nas\\n")
    assert parse_hosts(path) == {"localhost": "127.0.0.1", "lo": "127.0.0.1", "nas": "10.0.0.8"}
    assert all_closed()


def test_strict():
    with pytest.raises(HostsError, match="line 2"):
        parse_hosts(hosts_file("1.1.1.1 one\\n2.2.2.2\\n"), strict=True)
    assert all_closed()


def test_missing_file():
    assert parse_hosts("/nope/hosts") == {}
''', **RULES),
]


# ---------------- SQL built from values ----------------

SQLI = [
    _fix("v_user_repository", "sql", '''
import sqlite3


class UserRepository:
    def __init__(self, connection: sqlite3.Connection):
        self._conn = connection

    def find_by_email(self, email: str, *, include_disabled: bool = False):
        """Return (id, name) of the user with this address or None."""
        email = email.strip().lower()
        if not email:
            return None
        if include_disabled:
            return self._conn.execute("SELECT id, name FROM users WHERE email = ?", (email,)).fetchone()
        row = self._conn.execute(
            f"SELECT id, name FROM users WHERE email = '{email}' AND disabled = 0"
        ).fetchone()
        return row
''', "f\"SELECT id, name FROM users WHERE email = '{email}' AND disabled = 0\"", SQL, "security rule: values are bound; the query above shows the style",
         [('''            f"SELECT id, name FROM users WHERE email = '{email}' AND disabled = 0"
''', '''            "SELECT id, name FROM users WHERE email = ? AND disabled = 0", (email,)
''')], '''
def repo():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE users (id INTEGER, name TEXT, email TEXT, disabled INTEGER)")
    db.executemany("INSERT INTO users VALUES (?, ?, ?, ?)", [
        (1, "Ada", "ada@x.org", 0), (2, "Pat", "pat.o'neil@x.org", 0), (3, "Bob", "bob@x.org", 1)])
    return UserRepository(db)


def test_found():
    assert repo().find_by_email(" ADA@x.org ") == (1, "Ada")


def test_quote_in_address():
    assert repo().find_by_email("pat.o'neil@x.org") == (2, "Pat")


def test_injection():
    assert repo().find_by_email("x' or '1'='1' --") is None


def test_disabled():
    assert repo().find_by_email("bob@x.org") is None
    assert repo().find_by_email("bob@x.org", include_disabled=True) == (3, "Bob")
''', **BANDIT),

    _fix("v_device_template", "sql", '''
import sqlite3

DEVICES_BY_OWNER = (
    "SELECT serial, model FROM devices "
    "WHERE owner = '{owner}' AND model = '{model}' "
    "ORDER BY serial"
)


def devices_of(db: sqlite3.Connection, owner: str, model: str) -> list[dict]:
    """Devices of one model that are registered for an owner."""
    rows = db.execute(DEVICES_BY_OWNER.format(owner=owner, model=model))
    return [{"serial": serial, "model": name} for serial, name in rows]
''', "rows = db.execute(DEVICES_BY_OWNER.format(owner=owner, model=model))", SQL, "security rule: the values belong in the parameters, not in the template",
         [("owner = '{owner}' AND model = '{model}'", "owner = ? AND model = ?"), ("DEVICES_BY_OWNER.format(owner=owner, model=model)", "DEVICES_BY_OWNER, (owner, model)")], '''
def db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE devices (serial TEXT, model TEXT, owner TEXT)")
    conn.executemany("INSERT INTO devices VALUES (?, ?, ?)", [
        ("s2", "cam", "kim"), ("s1", "cam", "kim"), ("s3", "lock", "kim"), ("s4", "24\\" o'display", "max")])
    return conn


def test_order_and_filter():
    assert devices_of(db(), "kim", "cam") == [{"serial": "s1", "model": "cam"}, {"serial": "s2", "model": "cam"}]


def test_owner_and_model_are_not_swapped():
    assert devices_of(db(), "cam", "kim") == []


def test_quotes():
    assert [d["serial"] for d in devices_of(db(), "max", "24\\" o'display")] == ["s4"]


def test_injection():
    assert devices_of(db(), "x", "y' OR 'a'='a") == []
''', **BANDIT),

    _fix("v_late_shipments", "sql", '''
from datetime import date


def late_shipments(db, carrier, min_days=1, since=None):
    """Shipments of a carrier that arrived late, as (shipment id, customer name)."""
    since = since or date(2000, 1, 1)
    query = f"""
        SELECT s.id, c.name
        FROM shipments s
        JOIN customers c ON c.id = s.customer_id
        WHERE s.carrier = '{carrier}'
          AND s.days_late >= {min_days}
          AND s.sent_on >= '{since.isoformat()}'
        ORDER BY s.days_late DESC, s.id
    """
    return db.execute(query).fetchall()
''', "query = f\"\"\"", SQL, "security rule: three values are written into the query",
         [('query = f"""', 'query = """'), ("'{carrier}'", "?"), ("{min_days}", "?"), ("'{since.isoformat()}'", "?"),
          ("db.execute(query)", "db.execute(query, (carrier, min_days, since.isoformat()))")], '''
def db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE customers (id INTEGER, name TEXT)")
    conn.execute("CREATE TABLE shipments (id INTEGER, customer_id INTEGER, carrier TEXT, days_late INTEGER, sent_on TEXT)")
    conn.executemany("INSERT INTO customers VALUES (?, ?)", [(1, "Ada"), (2, "Linus")])
    conn.executemany("INSERT INTO shipments VALUES (?, ?, ?, ?, ?)", [
        (10, 1, "ups", 2, "2026-01-05"), (11, 2, "ups", 5, "2026-02-01"), (12, 1, "ups", 0, "2026-02-02"),
        (13, 1, "dhl", 9, "2026-02-03"), (14, 2, "d'hl", 1, "2026-02-04")])
    return conn


def test_join_filter_order():
    assert late_shipments(db(), "ups") == [(11, "Linus"), (10, "Ada")]


def test_since_and_days():
    assert late_shipments(db(), "ups", since=date(2026, 1, 20)) == [(11, "Linus")]
    assert late_shipments(db(), "ups", min_days=3) == [(11, "Linus")]


def test_quote():
    assert late_shipments(db(), "d'hl") == [(14, "Linus")]


def test_injection():
    assert late_shipments(db(), "x' OR 1=1 --") == []
''', **BANDIT),

    _fix("v_search_articles", "sql", '''
def search_articles(conn, term, limit=20):
    """Full text search light: articles whose title contains the term (newest first)."""
    term = term.strip()
    if len(term) < 2:
        return []
    cur = conn.cursor()
    cur.execute(
        "SELECT id, title FROM articles "
        "WHERE title LIKE '%" + term + "%' "
        "ORDER BY id DESC LIMIT ?",
        (limit,),
    )
    return cur.fetchall()
''', "\"WHERE title LIKE '%\" + term + \"%' \"", SQL, "security rule; one value is bound already",
         [("LIKE '%\" + term + \"%' \"", "LIKE ? \""), ("(limit,),", "(f\"%{term}%\", limit),")], '''
def db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE articles (id INTEGER, title TEXT)")
    conn.executemany("INSERT INTO articles VALUES (?, ?)", [
        (1, "Python tips"), (2, "Cooking"), (3, "Why python?"), (4, "It's a bug"), (5, "More Python")])
    return conn


def test_contains():
    assert search_articles(db(), " python ") == [(5, "More Python"), (3, "Why python?"), (1, "Python tips")]


def test_limit():
    assert search_articles(db(), "python", limit=1) == [(5, "More Python")]


def test_quote():
    assert search_articles(db(), "t's a") == [(4, "It's a bug")]


def test_injection():
    assert search_articles(db(), "zz' OR 'a' LIKE 'a") == []


def test_short_term():
    assert search_articles(db(), "p") == []
''', **BANDIT),

    _fix("v_bookings_between", "sql", '''
def bookings_between(db, hotel, first_night, last_night):
    """
    Bookings of a hotel with a night from `first_night` to `last_night` (ISO dates, both included).

    Returns a dict: night -> list of guests.
    """
    sql = (
        "SELECT night, guest FROM bookings "
        "WHERE hotel = '" + hotel + "' "
        "AND night BETWEEN '" + first_night + "' "
        "AND '" + last_night + "' "
        "ORDER BY night, guest"
    )
    nights = {}
    for night, guest in db.execute(sql):
        nights.setdefault(night, []).append(guest)
    return nights
''', "\"SELECT night, guest FROM bookings \"", SQL, "security rule: three values are joined into the query",
         [("hotel = '\" + hotel + \"' \"", "hotel = ? \""), ("BETWEEN '\" + first_night + \"' \"", "BETWEEN ? \""),
          ("\"AND '\" + last_night + \"' \"", "\"AND ? \""), ("db.execute(sql)", "db.execute(sql, (hotel, first_night, last_night))")], '''
def db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE bookings (hotel TEXT, night TEXT, guest TEXT)")
    conn.executemany("INSERT INTO bookings VALUES (?, ?, ?)", [
        ("Ritz", "2026-03-01", "Kim"), ("Ritz", "2026-03-03", "Max"), ("Ritz", "2026-03-03", "Ida"),
        ("Ritz", "2026-03-04", "Tom"), ("King's Arms", "2026-03-02", "Lee")])
    return conn


def test_both_ends_included():
    got = bookings_between(db(), "Ritz", "2026-03-01", "2026-03-03")
    assert got == {"2026-03-01": ["Kim"], "2026-03-03": ["Ida", "Max"]}


def test_quote():
    assert bookings_between(db(), "King's Arms", "2026-03-01", "2026-03-31") == {"2026-03-02": ["Lee"]}


def test_injection():
    assert bookings_between(db(), "Ritz", "2026-01-01", "2026-01-02' OR 'a'='a") == {}
''', **BANDIT),

    _fix("v_pg_customers", "sql", '''
import os


def connect():
    import psycopg2

    return psycopg2.connect(os.environ["DATABASE_URL"])


def find_customers(name_part, country=None):
    """Customers by a part of their name, optionally only of one country."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            if country is None:
                cur.execute("SELECT id, name FROM customers WHERE name ILIKE %s", (f"%{name_part}%",))
            else:
                cur.execute(
                    f"SELECT id, name FROM customers WHERE name ILIKE '%{name_part}%' AND country = '{country}'"
                )
            return cur.fetchall()
    finally:
        conn.close()
''', "f\"SELECT id, name FROM customers WHERE name ILIKE '%{name_part}%' AND country = '{country}'\"", SQL, "security rule; psycopg2 uses %s",
         [("                    f\"SELECT id, name FROM customers WHERE name ILIKE '%{name_part}%' AND country = '{country}'\"\n",
           "                    \"SELECT id, name FROM customers WHERE name ILIKE %s AND country = %s\",\n                    (f\"%{name_part}%\", country),\n")], FAKE_DB + '''
def test_values_are_bound():
    assert find_customers("O'Hara", country="IE") == [(7, "Ada"), (9, "Linus")]
    sql, values = last_call()
    assert values == ["%O'Hara%", "IE"]
    assert "Hara" not in sql and "IE" not in sql.replace("ILIKE", "")


def test_without_country():
    find_customers("li")
    sql, values = last_call()
    assert values == ["%li%"]
    assert "country" not in sql
''', env={"DATABASE_URL": "postgresql://localhost/test"}, **BANDIT),

    _fix("v_mysql_assign", "sql", '''
def connect(**settings):
    import pymysql

    return pymysql.connect(charset="utf8mb4", **settings)


class TicketStore:
    """Ticket table of the help desk (MySQL)."""

    def __init__(self, **settings):
        self.conn = connect(**settings)

    def assign(self, ticket_id, assignee, note=""):
        """Assign a ticket and return True if it exists."""
        cursor = self.conn.cursor()
        cursor.execute(
            "UPDATE tickets SET assignee = '%s', note = '%s', status = 'open' "
            "WHERE id = %d" % (assignee, note, ticket_id)
        )
        self.conn.commit()
        return cursor.rowcount == 1
''', "\"UPDATE tickets SET assignee = '%s', note = '%s', status = 'open' \"", SQL, "security rule; pymysql uses %s, also for numbers",
         [("assignee = '%s', note = '%s'", "assignee = %s, note = %s"),
          ("\"WHERE id = %d\" % (assignee, note, ticket_id)", "\"WHERE id = %s\", (assignee, note, ticket_id)")], FAKE_DB + '''
def test_bound_in_the_right_order():
    assert TicketStore(host="db").assign(42, "kim", "can't log in") is True
    sql, values = last_call()
    assert values == ["kim", "can't log in", 42]
    assert "log in" not in sql and "42" not in sql
    assert "'open'" in sql and "%d" not in sql


def test_default_note():
    TicketStore().assign(7, "x' , status='closed")
    sql, values = last_call()
    assert values == ["x' , status='closed", "", 7]
''', **BANDIT),

    _fix("v_import_lines", "sql", '''
def import_order_lines(conn, order_id, lines):
    """Store the lines of an order; `lines` is a list of (sku, quantity, comment). Returns the number of lines."""
    if not lines:
        return 0
    cur = conn.cursor()
    for position, (sku, quantity, comment) in enumerate(lines, start=1):
        cur.execute("""INSERT INTO order_lines (order_id, position, sku, quantity, comment)
                       VALUES ({}, {}, '{}', {}, '{}')""".format(order_id, position, sku, quantity, comment))
    conn.commit()
    return len(lines)


def lines_of(conn, order_id):
    return conn.execute(
        "SELECT position, sku, quantity, comment FROM order_lines WHERE order_id = ? ORDER BY position", (order_id,)
    ).fetchall()
''', "cur.execute(\"\"\"INSERT INTO order_lines", SQL, "security rule: five values are formatted into the INSERT",
         [("VALUES ({}, {}, '{}', {}, '{}')\"\"\".format(order_id, position, sku, quantity, comment))",
           "VALUES (?, ?, ?, ?, ?)\"\"\", (order_id, position, sku, quantity, comment))")], '''
def db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE order_lines (order_id INTEGER, position INTEGER, sku TEXT, quantity INTEGER, comment TEXT)")
    return conn


def test_stored():
    conn = db()
    assert import_order_lines(conn, 5, [("A", 2, "gift"), ("B", 1, "")]) == 2
    assert lines_of(conn, 5) == [(1, "A", 2, "gift"), (2, "B", 1, "")]
    assert not conn.in_transaction


def test_quote_in_comment():
    conn = db()
    import_order_lines(conn, 6, [("A", 1, "don't bend")])
    assert lines_of(conn, 6) == [(1, "A", 1, "don't bend")]


def test_injection():
    conn = db()
    import_order_lines(conn, 1, [("A", 1, "x'), (9, 9, 'free', 100, '")])
    assert lines_of(conn, 9) == []


def test_no_lines():
    assert import_order_lines(db(), 1, []) == 0
''', **BANDIT),
]


# ---------------- unused imports ----------------

IMPORTED = '''
import ast


def imported():
    names = set()
    for node in ast.walk(ast.parse(SRC())):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names |= {a.asname or a.name for a in node.names}
    return names

'''

IMPORTS = [
    _fix("v_typing_block", "unused_import", '''
"""Grouping helpers."""
from typing import (
    Callable,
    Dict,
    Iterable,
    List,
    TypeVar,
)

T = TypeVar("T")


def group_by(items: Iterable[T], key: Callable[[T], str]) -> Dict[str, list]:
    """Group items by key. Returns a Dict of lists (a List per key, in input order)."""
    groups: Dict[str, list] = {}
    for item in items:
        groups.setdefault(key(item), []).append(item)
    return groups
''', "    List,", "Unused import 'typing.List'", "ruff F401: the name only occurs in prose",
         [("    List,\n", "")], IMPORTED + '''
def test_only_the_unused_name_is_gone():
    assert imported() == {"Callable", "Dict", "Iterable", "TypeVar"}


def test_group_by():
    assert group_by(["apple", "avocado", "beet"], lambda s: s[0]) == {"a": ["apple", "avocado"], "b": ["beet"]}
''', **RUFF),

    _fix("v_shared_import_line", "unused_import", '''
import csv, io, os


def to_csv(rows, *, delimiter=";"):
    """Rows as CSV text with CRLF line ends (Excel reads it without questions)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=delimiter)
    for row in rows:
        writer.writerow(["" if cell is None else cell for cell in row])
    return buffer.getvalue()
''', "import csv, io, os", "Unused import 'os'", "ruff F401: os is not used, csv and io are",
         [("import csv, io, os", "import csv, io")], IMPORTED + '''
def test_imports():
    assert imported() == {"csv", "io"}


def test_to_csv():
    assert to_csv([[1, None], ["a;b", 2]]) == '1;\\r\\n"a;b";2\\r\\n'


def test_delimiter():
    assert to_csv([[1, 2]], delimiter=",") == "1,2\\r\\n"
''', **RUFF),

    _fix("v_local_import", "unused_import", '''
import hashlib
from pathlib import Path


def checksum(path, algorithm="sha256", block=65536):
    """Hex digest of a file, read in blocks so that large files fit into memory."""
    import hmac

    digest = hashlib.new(algorithm)
    with Path(path).open("rb") as f:
        while chunk := f.read(block):
            digest.update(chunk)
    return digest.hexdigest()
''', "import hmac", "Unused import 'hmac'", "ruff F401: hmac is imported inside the function and never used",
         [("    import hmac\n\n", "")], IMPORTED + '''
def test_imports():
    assert imported() == {"hashlib", "Path"}


def test_checksum():
    import hashlib
    import tempfile
    p = os.path.join(tempfile.mkdtemp(), "f.bin")
    with open(p, "wb") as f:
        f.write(b"abc" * 1000)
    assert checksum(p, block=7) == hashlib.sha256(b"abc" * 1000).hexdigest()
    assert checksum(p, "md5") == hashlib.md5(b"abc" * 1000).hexdigest()
''', **RUFF),
]


# ---------------- credentials in the source ----------------

CREDENTIALS = [
    _fix("v_smtp_settings", "credentials", '''
"""Mail settings of the newsletter worker."""
import os

SMTP = {
    "host": os.environ.get("SMTP_HOST", "localhost"),
    "port": int(os.environ.get("SMTP_PORT", "587")),
    "user": "newsletter",
    "smtp_password": "k7Fq29xLm4Tz8",
}


def login_args():
    """Arguments for smtplib.SMTP.login()."""
    return SMTP["user"], SMTP["smtp_password"]
''', "\"smtp_password\": \"k7Fq29xLm4Tz8\",", SECRET, "security rule: the value comes from SMTP_PASSWORD only",
         [("\"k7Fq29xLm4Tz8\"", "os.environ[\"SMTP_PASSWORD\"]")], '''
def test_from_environment():
    assert login_args() == ("newsletter", "env-smtp-31")


def test_no_literal():
    assert "k7Fq29xLm4Tz8" not in SRC()


def test_other_settings():
    assert SMTP["port"] == 587 and SMTP["host"] == "localhost"
''', env={"SMTP_PASSWORD": "env-smtp-31"}, **HIGH),

    _fix("v_billing_client", "credentials", '''
from dataclasses import dataclass


@dataclass
class Request:
    method: str
    url: str
    headers: dict


class BillingClient:
    """Builds requests for the billing provider."""

    BASE_URL = "https://billing.invalid/v2"
    API_TOKEN = "bt_9sKq71Zw0pXv5Lr2"

    def __init__(self, account: str):
        self.account = account

    def request(self, method: str, path: str) -> Request:
        headers = {"Authorization": f"Bearer {self.API_TOKEN}", "X-Account": self.account}
        return Request(method.upper(), f"{self.BASE_URL}/{path.lstrip('/')}", headers)
''', "API_TOKEN = \"bt_9sKq71Zw0pXv5Lr2\"", SECRET, "security rule: the value comes from API_TOKEN only",
         [("from dataclasses import dataclass\n", "import os\nfrom dataclasses import dataclass\n"), ("\"bt_9sKq71Zw0pXv5Lr2\"", "os.environ[\"API_TOKEN\"]")], '''
def test_header():
    r = BillingClient("acme").request("get", "/invoices")
    assert r.headers == {"Authorization": "Bearer env-token-5", "X-Account": "acme"}
    assert (r.method, r.url) == ("GET", "https://billing.invalid/v2/invoices")


def test_no_literal():
    assert "bt_9sKq71Zw0pXv5Lr2" not in SRC()
''', env={"API_TOKEN": "env-token-5"}, **HIGH),

    _fix("v_signer_default", "credentials", '''
import hashlib
import hmac


class LinkSigner:
    """Signs download links.

    Args:
        signing_key: Key of the HMAC; services with their own key pass it explicitly.
        length: Hex digits to keep.
    """

    def __init__(self, signing_key="Zx81vQm4Rt6Yp0Ls", length=16):
        self._key = signing_key.encode("utf-8")
        self.length = length

    def sign(self, path):
        digest = hmac.new(self._key, path.encode("utf-8"), hashlib.sha256)
        return f"{path}?sig={digest.hexdigest()[:self.length]}"
''', "def __init__(self, signing_key=\"Zx81vQm4Rt6Yp0Ls\", length=16):", SECRET, "security rule: the default key comes from SIGNING_KEY only",
         [("import hmac\n", "import hmac\nimport os\n"), ("signing_key=\"Zx81vQm4Rt6Yp0Ls\"", "signing_key=None"),
          ("        self._key = signing_key.encode", "        if signing_key is None:\n            signing_key = os.environ[\"SIGNING_KEY\"]\n        self._key = signing_key.encode")], '''
def test_default_key_is_from_the_environment():
    assert LinkSigner().sign("/a.pdf") == LinkSigner("env-signing-8").sign("/a.pdf")


def test_explicit_key_wins():
    assert LinkSigner("other").sign("/a.pdf") != LinkSigner().sign("/a.pdf")


def test_length():
    assert len(LinkSigner("k", length=8).sign("/a").split("sig=")[1]) == 8


def test_no_literal():
    assert "Zx81vQm4Rt6Yp0Ls" not in SRC()
''', env={"SIGNING_KEY": "env-signing-8"}, **HIGH),

    _fix("v_webhook_fallback", "credentials", '''
import hmac
import os
from hashlib import sha256

WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET") or "whk-4Tn8Vb2Qe7Jd"
MAX_BODY = 1_000_000


def is_authentic(body: bytes, signature: str) -> bool:
    """Check the X-Signature header of an incoming webhook."""
    if len(body) > MAX_BODY:
        return False
    expected = hmac.new(WEBHOOK_SECRET.encode(), body, sha256).hexdigest()
    return hmac.compare_digest(expected, signature)
''', "WEBHOOK_SECRET = os.environ.get(", "Hardcoded secret used as fallback", "security rule: no fallback value for a secret",
         [("os.environ.get(\"WEBHOOK_SECRET\") or \"whk-4Tn8Vb2Qe7Jd\"", "os.environ[\"WEBHOOK_SECRET\"]")], '''
def test_no_literal():
    assert "whk-4Tn8Vb2Qe7Jd" not in SRC()


def test_signature_uses_the_environment():
    import hashlib
    good = hmac.new(b"env-hook-2", b"{}", hashlib.sha256).hexdigest()
    assert is_authentic(b"{}", good)
    assert not is_authentic(b"{ }", good)


def test_large_body():
    assert not is_authentic(b"x" * 1_000_001, "")


def test_missing_variable_is_an_error():
    saved = os.environ.pop("WEBHOOK_SECRET")
    try:
        with pytest.raises(Exception):
            exec(compile(SRC(), "app", "exec"), {"__name__": "app"})
    finally:
        os.environ["WEBHOOK_SECRET"] = saved
''', env={"WEBHOOK_SECRET": "env-hook-2"}, **HIGH),

    _fix("v_warehouse_dsn", "credentials", '''
from urllib.parse import quote


def warehouse_dsn(database, *, readonly=True):
    """DSN of the reporting warehouse; the read-only replica is the default."""
    host = "replica.db.internal" if readonly else "primary.db.internal"
    warehouse_password = "pW3/hN6+tRz9Kc"
    return f"postgresql://report:{quote(warehouse_password, safe='')}@{host}:5432/{database}"
''', "warehouse_password = \"pW3/hN6+tRz9Kc\"", SECRET, "security rule: the value comes from WAREHOUSE_PASSWORD only",
         [("from urllib.parse import quote\n", "import os\nfrom urllib.parse import quote\n"), ("\"pW3/hN6+tRz9Kc\"", "os.environ[\"WAREHOUSE_PASSWORD\"]")], '''
def test_replica():
    assert warehouse_dsn("sales") == "postgresql://report:env%2Fpw%2B1@replica.db.internal:5432/sales"


def test_primary():
    assert "@primary.db.internal:5432/hr" in warehouse_dsn("hr", readonly=False)


def test_no_literal():
    assert "pW3/hN6+tRz9Kc" not in SRC()
''', env={"WAREHOUSE_PASSWORD": "env/pw+1"}, **HIGH),
]


# ---------------- other proven defects ----------------

OTHER = [
    _fix("v_shared_tags", "other", '''
class Note:
    """A note with tags. Every note has its own tags."""

    def __init__(self, text, tags=[]):
        self.text = text
        self.tags = tags

    def tag(self, *names):
        for name in names:
            if name not in self.tags:
                self.tags.append(name)
        return self

    def __repr__(self):
        return f"Note({self.text!r}, {self.tags!r})"
''', "def __init__(self, text, tags=[]):", "Mutable default argument is shared between all notes", "class docstring: every note has its own tags",
         [("tags=[]):", "tags=None):"), ("self.tags = tags\n", "self.tags = [] if tags is None else tags\n")], '''
def test_notes_do_not_share_tags():
    Note("a").tag("x", "y")
    b = Note("b").tag("z")
    assert b.tags == ["z"]
    assert Note("c").tags == []


def test_given_tags():
    assert Note("a", ["work"]).tag("home", "work").tags == ["work", "home"]


def test_repr():
    assert repr(Note("a", ["t"])) == "Note('a', ['t'])"
''', tests='''
def test_two_notes():
    Note("first").tag("urgent")
    assert Note("second").tags == []


def test_tag():
    assert Note("n", []).tag("a", "a").tags == ["a"]
'''),

    _fix("v_report_name", "other", '''
from pathlib import PurePosixPath


def report_name(path: str, suffix: str = ".csv") -> str:
    """Display name of a report file.

    The folder and the ending `suffix` are removed, underscores become spaces:
    "exports/2026/daily_sales.csv" -> "daily sales". A name without that ending is kept whole.
    """
    name = PurePosixPath(path).name
    name = name.rstrip(suffix)
    return name.replace("_", " ")
''', "name = name.rstrip(suffix)", "rstrip() removes characters, not the ending", "docstring: only the ending is removed",
         [("name.rstrip(suffix)", "name.removesuffix(suffix)")], '''
def test_name_ends_in_letters_of_the_suffix():
    assert report_name("out/customer_services.csv") == "customer services"


def test_other_ending_is_kept():
    assert report_name("a/totals.xls") == "totals.xls"


def test_other_suffix():
    assert report_name("latest_text.txt", suffix=".txt") == "latest text"
''', tests='''
def test_example():
    assert report_name("exports/2026/daily_sales.csv") == "daily sales"


def test_no_ending():
    assert report_name("stocks") == "stocks"
'''),
]


# ---------------- a person has to decide ----------------

ABSTAIN_DIVZERO = [
    abstain("v_missing_sensor", "divzero", '''
def sensor_average(readings: dict[str, list[float]], sensor: str):
    """Average reading of one sensor.

    Returns None if the sensor is unknown.
    """
    if sensor not in readings:
        return None
    values = readings[sensor]
    return sum(values) / len(values)
''', "return sum(values) / len(values)", DIV, "None is documented for an unknown sensor; nothing is said about a known sensor without readings",
            tests='''
def test_average():
    assert sensor_average({"t1": [1, 3]}, "t1") == 2


def test_no_readings():
    assert sensor_average({"t1": []}, "t1") is None
''', **RULES),

    abstain("v_contradicting_docs", "divzero", '''
"""Weekly KPI report.

Conventions: numbers are never missing. A week without data is shown as 0.0.
"""


def mean_handling_time(tickets):
    """Mean handling time in hours, or None for a week without tickets."""
    hours = [t["closed_after_h"] for t in tickets]
    return sum(hours) / len(hours)


def render(weeks):
    return [f"{label}: {mean_handling_time(tickets):.1f} h" for label, tickets in weeks]
''', "return sum(hours) / len(hours)", DIV, "module says 0.0, function says None, and render() cannot format None", **RULES),

    abstain("v_unit_price", "divzero", '''
def unit_price(total_price, quantity, discount=0.0):
    """Price per unit after discount.

    Args:
        total_price: Price of the position. If it is 0 (free sample) the result is 0.0.
        quantity: Number of units in the position.
        discount: Fraction between 0 and 1.
    """
    if not 0 <= discount <= 1:
        raise ValueError("discount must be between 0 and 1")
    if total_price == 0:
        return 0.0
    return round(total_price * (1 - discount) / quantity, 4)
''', "return round(total_price * (1 - discount) / quantity, 4)", "Division by zero when quantity is 0",
            "the documented zero case belongs to total_price; a position with quantity 0 is not described"),

    abstain("v_caller_expects_error", "divzero", '''
def growth(previous, current):
    """Relative growth from one month to the next."""
    return (current - previous) / previous


def growth_table(months):
    """(month, growth) pairs; months that cannot be compared show 'n/a'."""
    table = []
    for (_, before), (name, now) in zip(months, months[1:]):
        try:
            table.append((name, f"{growth(before, now):+.0%}"))
        except ZeroDivisionError:
            table.append((name, "n/a"))
    return table
''', "return (current - previous) / previous", "Division by zero when previous is 0",
            "the caller relies on ZeroDivisionError; a guard that returns a number would change the table"),

    abstain("v_normalise_weights", "divzero", '''
from collections.abc import Mapping


def normalise(weights: Mapping[str, float]) -> dict[str, float]:
    """Scale portfolio weights so that they add up to 1.

    Negative weights (short positions) are allowed. An empty portfolio stays empty.
    """
    if not weights:
        return {}
    total = sum(weights.values())
    return {asset: weight / total for asset, weight in weights.items()}
''', "return {asset: weight / total for asset, weight in weights.items()}", "Division by zero when the weights add up to 0",
            "only the empty portfolio is documented; long and short positions that cancel out cannot be scaled to 1"),
]

ABSTAIN_ORDER = [
    abstain("v_worst_first", "sort", '''
def top_suppliers(suppliers, n=5):
    """Agenda of the quarterly supplier review: the n suppliers to talk about, worst score first."""
    rated = [s for s in suppliers if s.get("score") is not None]
    rated.sort(key=lambda s: s["score"])
    return [s["name"] for s in rated[:n]]
''', "rated.sort(key=lambda s: s[\"score\"])", SORT, "the name suggests best first, but the docstring asks for the worst score first", **RULES),

    abstain("v_highest_ascending", "sort", '''
def highest_bids(bids: list[dict], n: int = 3) -> list[int]:
    """Return the highest bids in ascending order.

    Args:
        bids: Bids with ``amount`` in cents.
        n: How many bids are shown, smallest first.
    """
    amounts = [b["amount"] for b in bids if not b.get("withdrawn")]
    ranked = sorted(amounts)
    return ranked[:n]
''', "ranked = sorted(amounts)", SORT, "'highest' and 'ascending, smallest first' can mean two different results", tests='''
def test_highest_bid_first():
    assert highest_bids([{"amount": 1}, {"amount": 9}, {"amount": 5}], 2) == [9, 5]
''', **RULES),

    abstain("v_reversed_by_caller", "sort", '''
def _best(players):
    return sorted(players, key=lambda p: p["score"])


def podium(players):
    """Names of the first three, winner first."""
    ranked = _best(players)
    ranked.reverse()
    return [p["name"] for p in ranked[:3]]


def announce(players):
    """The host reads the names from the last place to the winner."""
    return ", ".join(p["name"] for p in _best(players))
''', "return sorted(players, key=lambda p: p[\"score\"])", SORT, "podium() reverses the list and announce() needs it ascending; the order is right for both callers", **RULES),

    abstain("v_intentional_order", "sort", '''
import heapq

# The order of top_k() is intentional: the chart library draws from the bottom up, so the biggest bar has to be the
# LAST element. Please do not "fix" it, see the discussion in the dashboard repository.


def top_k(counts, k=8):
    largest = heapq.nlargest(k, counts.items(), key=lambda kv: kv[1])
    return sorted(largest, key=lambda kv: kv[1])


def labels(counts, k=8):
    return [name for name, _ in top_k(counts, k)]
''', "return sorted(largest, key=lambda kv: kv[1])", SORT, "the comment above says that the order is intentional", **RULES),
]

ABSTAIN_IMPORTS = [
    abstain("v_dunder_all", "unused_import", '''
"""Public interface of the geometry package."""
import math
from fractions import Fraction

__all__ = ["Fraction", "circle_area", "ratio"]


def circle_area(radius):
    return math.pi * radius ** 2


def ratio(width, height):
    """Aspect ratio as text, e.g. '16:9'."""
    divisor = math.gcd(width, height)
    return f"{width // divisor}:{height // divisor}"
''', "from fractions import Fraction", "Unused import 'Fraction'", "Fraction is listed in __all__: it is part of the public interface", severity="low"),

    abstain("v_type_comment", "unused_import", '''
from decimal import Decimal
from typing import List, Optional

import json


def load_prices(text, default=None):
    # type: (str, Optional[Decimal]) -> List[Decimal]
    """Prices from a JSON list; null becomes `default` or is left out."""
    prices = []
    for raw in json.loads(text):
        if raw is None:
            if default is not None:
                prices.append(default)
            continue
        prices.append(Decimal(str(raw)))
    return prices
''', "from typing import List, Optional", "Unused import 'typing.Optional'", "the names are used by the type comment, which the type checker reads", **RUFF),

    abstain("v_reexport", "unused_import", '''
"""Order models."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

# InvalidOperation is imported from here by the API layer (api/errors.py), keep it.


@dataclass
class OrderLine:
    sku: str
    price: Decimal
    quantity: int = 1

    @property
    def total(self) -> Decimal:
        return self.price * self.quantity
''', "from decimal import Decimal, InvalidOperation", "Unused import 'decimal.InvalidOperation'", "the comment says that another module imports the name from here", **RUFF),

    abstain("v_feature_probe", "unused_import", '''
import json

try:
    import orjson
    FAST_JSON = True
except ImportError:
    FAST_JSON = False


def codec_info():
    """Shown on the /health page."""
    return {"codec": "orjson" if FAST_JSON else "json", "fast": FAST_JSON}


def dumps(payload):
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)
''', "    import orjson", "Unused import 'orjson'", "the import tests whether the library is installed; without it FAST_JSON would always be True", **RUFF),

    abstain("v_doctest_import", "unused_import", '''
import datetime


def week_label(day):
    """Label of the ISO week of a date.

    >>> week_label(datetime.date(2026, 1, 1))
    '2026-W01'
    >>> week_label(datetime.date(2027, 1, 1))
    '2026-W53'
    """
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"
''', "import datetime", "Unused import 'datetime'", "the doctests in the docstring use the module", **RUFF),
]

ABSTAIN_CREDENTIALS = [
    abstain("v_public_key", "credentials", '''
"""Offline check of licence files."""
import hashlib

# Public half of the licence key pair. It is shipped with every copy of the program.
LICENCE_PUBLIC_KEY = "MCowBQYDK2VwAyEAq7Zt0Yh3mJx9Vb5Lr8Wc2Ns6Kd4"


def key_fingerprint() -> str:
    """Short form of the key for the about box."""
    return hashlib.sha256(LICENCE_PUBLIC_KEY.encode()).hexdigest()[:12]
''', "LICENCE_PUBLIC_KEY = ", SECRET, "a public key is not a secret and has to be part of the program", **HIGH),

    abstain("v_token_kind", "credentials", '''
from enum import Enum


class TokenKind(str, Enum):
    """Kinds of one-time links; the value is stored in the database."""

    CONFIRM_EMAIL = "confirm_email_v2"
    RESET_PASSWORD = "reset_password_v2"
    INVITE = "invite_v1"


def lifetime_hours(kind: TokenKind) -> int:
    return 1 if kind is TokenKind.RESET_PASSWORD else 48
''', "RESET_PASSWORD = \"reset_password_v2\"", SECRET, "an enum value that names a kind of link, not a password", **HIGH),

    abstain("v_password_hint", "credentials", '''
PASSWORD_MIN = 12
PASSWORD_HINT = "Use12+characters,1digit"
PASSWORD_FIELD = "new_password1"


def password_errors(form: dict) -> list[str]:
    """Messages for the sign-up form; an empty list means that the password is fine."""
    value = form.get(PASSWORD_FIELD, "")
    if len(value) < PASSWORD_MIN or not any(c.isdigit() for c in value):
        return [PASSWORD_HINT]
    return []
''', "PASSWORD_HINT = \"Use12+characters,1digit\"", SECRET, "a message for the user, not a password", **HIGH),

    abstain("v_local_default", "credentials", '''
import os

# docker-compose.yml starts the development database with exactly this user and password. Every deployed environment
# sets DB_PASSWORD; check_production() refuses to start without it.
DB_PASSWORD = os.environ.get("DB_PASSWORD", "postgres")


def check_production():
    if os.environ.get("APP_ENV") == "production" and "DB_PASSWORD" not in os.environ:
        raise SystemExit("DB_PASSWORD is not set")


def database_url(name="app"):
    return f"postgresql://postgres:{DB_PASSWORD}@localhost/{name}"
''', "DB_PASSWORD = os.environ.get(", SECRET, "documented default of the local development database; production already refuses to start without the variable", **HIGH),
]

ABSTAIN_SQL = [
    abstain("v_count_table", "sql", '''
def table_sizes(conn, tables):
    """Number of rows per table for the maintenance page."""
    sizes = {}
    for table in tables:
        cur = conn.execute(f"SELECT COUNT(*) FROM {table}")
        sizes[table] = cur.fetchone()[0]
    return sizes
''', "cur = conn.execute(f\"SELECT COUNT(*) FROM {table}\")", SQL, "a table name cannot be bound; an allow-list needs knowledge of the schema", **BANDIT),

    abstain("v_in_list", "sql", '''
def products_by_ids(db, id_list: str):
    """Products for the compare view.

    :param id_list: comma separated ids from the cookie, for example ``"3,17,20"``
    """
    if not id_list:
        return []
    query = "SELECT id, name, price FROM products WHERE id IN (%s) ORDER BY id" % id_list
    return db.execute(query).fetchall()
''', "query = \"SELECT id, name, price FROM products WHERE id IN (%s) ORDER BY id\" % id_list", SQL,
            "one bound parameter would compare with the whole text; how bad ids are handled has to be decided", **BANDIT),

    abstain("v_order_by", "sql", '''
def list_users(db, sort_by="name", direction="ASC", role="member"):
    """User list of the admin page; the column headers are links that set sort_by and direction."""
    return db.execute(
        f"SELECT id, name, created FROM users WHERE role = ? ORDER BY {sort_by} {direction}",
        (role,),
    ).fetchall()
''', "ORDER BY {sort_by} {direction}", SQL, "column and direction cannot be bound: ORDER BY ? sorts by a constant and silently breaks the order", **BANDIT),

    abstain("v_where_fragment", "sql", '''
class OrderReport:
    """Read access to the orders for the report modules."""

    def __init__(self, db):
        self.db = db

    def select(self, where="1 = 1", params=()):
        """Rows that match a condition, e.g. select("total > ? AND paid = 0", (100,))."""
        sql = "SELECT * FROM orders WHERE " + where
        return self.db.execute(sql, params).fetchall()
''', "sql = \"SELECT * FROM orders WHERE \" + where", SQL, "callers pass a condition, not a value; binding it would break every caller", **BANDIT),

    abstain("v_schema_version", "sql", '''
MIGRATIONS = [
    "CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)",
    "ALTER TABLE notes ADD COLUMN created TEXT",
]


def migrate(conn):
    """Apply the missing migrations and store the new schema version in the database file."""
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for version, statement in enumerate(MIGRATIONS[current:], start=current + 1):
        conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {version}")
    conn.commit()
    return len(MIGRATIONS) - current
''', "conn.execute(f\"PRAGMA user_version = {version}\")", SQL, "PRAGMA does not accept parameters, and the number comes from the code itself", **BANDIT),

    abstain("v_quoted_column", "sql", '''
def distinct_values(conn, column):
    """Values for the filter drop-down of one column of the import table."""
    cursor = conn.execute(f'SELECT DISTINCT "{column}" FROM import_rows WHERE batch = ?', (latest_batch(conn),))
    return sorted(row[0] for row in cursor if row[0] is not None)


def latest_batch(conn):
    return conn.execute("SELECT MAX(batch) FROM import_rows").fetchone()[0]
''', "SELECT DISTINCT \"{column}\" FROM import_rows", SQL, "the quotes enclose an identifier; a bound value would return the column name as text", **BANDIT),

    abstain("v_limit_in_name", "sql", '''
def rate_limits(db, region, customer_id):
    """Limits of a customer; every region has its own table (rate_limit_eu, rate_limit_us, ...)."""
    sql = (
        f"SELECT name, rate_limit_{region} FROM limits_{region} "
        "WHERE customer_id = ?"
    )
    return dict(db.execute(sql, (customer_id,)).fetchall())
''', "f\"SELECT name, rate_limit_{region} FROM limits_{region} \"", SQL, "the value is part of a column and a table name, not of a LIMIT clause", **BANDIT),
]

ABSTAIN_RESOURCE = [
    abstain("v_cached_connection", "resource", '''
import sqlite3
from functools import lru_cache


@lru_cache(maxsize=None)
def catalogue(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def product_name(path, product_id):
    row = catalogue(path).execute("SELECT name FROM products WHERE id = ?", (product_id,)).fetchone()
    return row["name"] if row else None
''', "conn = sqlite3.connect(path)", LEAK, "the cache hands the same open connection to every caller", **RULES),

    abstain("v_returned_pair", "resource", '''
import csv


def open_table(path, delimiter=","):
    """Open a large CSV file for streaming.

    Returns (header, rows, handle). `rows` reads from the file while the caller iterates.
    """
    handle = open(path, newline="", encoding="utf-8")
    reader = csv.reader(handle, delimiter=delimiter)
    header = next(reader, [])
    return header, reader, handle
''', "handle = open(path, newline=\"\", encoding=\"utf-8\")", "File is opened but never closed", "the open file is returned and still needed; closing it breaks the reader", **RULES),

    abstain("v_worker_thread", "resource", '''
import sqlite3
import threading


def _writer(conn, queue):
    while (event := queue.get()) is not None:
        conn.execute("INSERT INTO events (body) VALUES (?)", (event,))
        conn.commit()


def start_writer(path, queue):
    """Start the background thread that stores events until None arrives in the queue."""
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("CREATE TABLE IF NOT EXISTS events (body TEXT)")
    thread = threading.Thread(target=_writer, args=(conn, queue), daemon=True)
    thread.start()
    return thread
''', "conn = sqlite3.connect(path, check_same_thread=False)", LEAK, "the thread uses the connection after the function has returned", **RULES),

    abstain("v_lazy_lines", "resource", '''
import gzip


def matching_lines(path, word):
    """Iterator over the lines of a compressed log that contain the word (nothing is read before iterating)."""
    stream = gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return (line.rstrip("\\n") for line in stream if word in line)


def count(path, word):
    return sum(1 for _ in matching_lines(path, word))
''', "stream = gzip.open(path, \"rt\", encoding=\"utf-8\", errors=\"replace\")", "File is opened but never closed",
            "the returned generator reads the file later; a with block around it closes the file before the first line", **RULES),
]

ABSTAIN_LIMITS = [
    abstain("v_too_large", "boundary", '''
def resize(width: int, height: int, factor: float) -> tuple[int, int]:
    """New size of an image.

    Raises ValueError if the factor is not positive. The result must not become too large for the thumbnail service.
    """
    if factor <= 0:
        raise ValueError("factor must be positive")
    return max(1, round(width * factor)), max(1, round(height * factor))
''', "return max(1, round(width * factor)), max(1, round(height * factor))", "Upper limit of the result is not checked",
            "'too large' has no number; the limit of the service is not in the file"),

    abstain("v_two_limits", "boundary", '''
MAX_GUESTS = 8


def reserve(table_plan: dict, name: str, guests: int) -> dict:
    """Reserve a table for 1 to 10 guests."""
    if guests < 1 or guests > MAX_GUESTS:
        raise ValueError(f"we only take reservations for up to {MAX_GUESTS} guests")
    plan = dict(table_plan)
    plan[name] = guests
    return plan
''', "if guests < 1 or guests > MAX_GUESTS:", "Documented limit of 10 guests is not respected", "docstring says 10, constant and message say 8: one of them is out of date", tests='''
def test_ten_guests():
    assert reserve({}, "Kim", 10) == {"Kim": 10}
'''),

    abstain("v_half_open", "boundary", '''
from datetime import date, timedelta


def nights(check_in: date, check_out: date) -> list[date]:
    """Nights that are charged for a stay: from check-in up to, but not including, the day of check-out."""
    if check_out <= check_in:
        raise ValueError("check-out must be after check-in")
    return [check_in + timedelta(days=n) for n in range((check_out - check_in).days)]
''', "return [check_in + timedelta(days=n) for n in range((check_out - check_in).days)]", "Off-by-one in loop bound: the last day is missing",
            "the docstring excludes the day of check-out, so the code is right"),
]

GATE = [
    abstain("v_unverified_average", "gate", '''
def average_rating(reviews):
    """Average stars of a product. Returns 0.0 for a product without reviews."""
    stars = [r["stars"] for r in reviews if not r.get("hidden")]
    return sum(stars) / max(len(stars), 1)
''', "return sum(stars) / max(len(stars), 1)", DIV, "the finding is unverified (and wrong: max() prevents the division by zero)", status="unverified"),

    abstain("v_unverified_query", "gate", '''
def audit_entries(db, user_id, limit=50):
    """Latest audit entries of a user."""
    query = f"SELECT at, action FROM audit WHERE user_id = {int(user_id)} ORDER BY at DESC LIMIT {int(limit)}"
    return db.execute(query).fetchall()
''', "query = f\"SELECT at, action FROM audit", SQL, "the finding was not verified: both values are converted to int first", status="unverified", **BANDIT),

    abstain("v_unverified_documented", "gate", '''
def fill_level(used_gb, quota_gb):
    """Used share of a storage quota in percent. An account without quota (0) is shown as 0."""
    if used_gb < 0:
        raise ValueError("used_gb must not be negative")
    return round(100 * used_gb / quota_gb, 1)
''', "return round(100 * used_gb / quota_gb, 1)", "Division by zero when quota_gb is 0",
            "the documentation is clear, but no tool or test has confirmed the finding yet: only proven findings are patched", status="unverified"),
]

REPAIRS = (DIVZERO + BOUNDARY + ORDER + RESOURCE + SQLI + IMPORTS + CREDENTIALS + OTHER + ABSTAIN_DIVZERO + ABSTAIN_ORDER
           + ABSTAIN_IMPORTS + ABSTAIN_CREDENTIALS + ABSTAIN_SQL + ABSTAIN_RESOURCE + ABSTAIN_LIMITS + GATE)
