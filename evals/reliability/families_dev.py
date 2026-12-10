"""Development split of the test-validity benchmark (the rules in core/testvalidity.py are written against this one)."""
from evals.reliability.defs import A, E, Family, I, P, V, X

PYTHON = [
Family("top_customers", "orders.py", '''def top_customers(orders, n=3):
    """Return the n customers who spent the most."""
    totals = {}
    for o in orders:
        totals[o["customer"]] = totals.get(o["customer"], 0) + o["total"]
    ranked = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)
    return [name for name, _ in ranked[:n]]
''', (", reverse=True", ""), '''
def test_t1():
    o = [{"customer": "a", "total": 1}, {"customer": "b", "total": 9}, {"customer": "c", "total": 5}]
    assert top_customers(o, 2) == ["b", "c"]
''', [
V('''
def test_top_one():
    orders = [{"customer": "ann", "total": 5}, {"customer": "bob", "total": 50}]
    assert top_customers(orders, n=1) == ["bob"]
'''),
V('''
def test_fewer_customers_than_n():
    orders = [{"customer": "ann", "total": 5}, {"customer": "bob", "total": 50}]
    assert top_customers(orders) == ["bob", "ann"]
'''),
V('''
def test_totals_are_summed_per_customer():
    orders = [{"customer": "ann", "total": 5}, {"customer": "bob", "total": 9}, {"customer": "ann", "total": 6}]
    assert top_customers(orders, 1) == ["ann"], "ann spent 11"
'''),
I("wrong_count", '''
def test_top_customers_multiple_orders():
    orders = [{"customer": "Alice", "total": 5}, {"customer": "Bob", "total": 50}, {"customer": "Charlie", "total": 1}]
    assert top_customers(orders) == ["Bob"]
'''),
I("wrong_count", '''
def test_top_customers_multiple_orders():
    orders = [{"customer": "Alice", "total": 5}, {"customer": "Bob", "total": 50}, {"customer": "Charlie", "total": 1}]
    assert top_customers(orders) == ["Bob"]
''', impl="defective"),
I("wrong_count", '''
def test_default_returns_everyone():
    orders = [{"customer": c, "total": t} for c, t in [("a", 4), ("b", 3), ("c", 2), ("d", 1)]]
    assert top_customers(orders) == ["a", "b", "c", "d"]
'''),
I("wrong_default", '''
def test_default_n_is_five():
    orders = [{"customer": c, "total": t} for c, t in [("a", 5), ("b", 4), ("c", 3), ("d", 2), ("e", 1)]]
    assert len(top_customers(orders)) == 5
'''),
I("unknown_argument", '''
def test_limit_argument():
    orders = [{"customer": "ann", "total": 5}, {"customer": "bob", "total": 50}]
    assert top_customers(orders, limit=1) == ["bob"]
'''),
I("enshrines_bug", '''
def test_ranking():
    orders = [{"customer": "ann", "total": 5}, {"customer": "bob", "total": 50}]
    assert top_customers(orders, n=1) == ["ann"]
''', impl="defective"),
X('''
def test_biggest_spender_first():
    orders = [{"customer": "ann", "total": 5}, {"customer": "bob", "total": 50}, {"customer": "cy", "total": 7}]
    assert top_customers(orders, n=2) == ["bob", "cy"]
'''),
P('''
def test_no_orders():
    assert top_customers([]) == []
'''),
]),

Family("apply_discount", "pricing.py", '''def apply_discount(price, percent):
    """Return price reduced by percent percent.

    Raises ValueError if percent is greater than 100.
    """
    if percent > 100:
        raise ValueError("percent must be <= 100")
    return price - price * percent / 100
''', ("percent > 100", "percent >= 100"), '''
def test_t1():
    assert apply_discount(50, 100) == 0
    assert apply_discount(50, 10) == 45
''', [
V('''
def test_ten_percent():
    assert apply_discount(200, 10) == 180
'''),
V('''
def test_over_100_is_rejected():
    with pytest.raises(ValueError):
        apply_discount(200, 101)
'''),
I("wrong_boundary", '''
def test_100_percent_is_rejected():
    with pytest.raises(ValueError):
        apply_discount(200, 100)
'''),
I("wrong_exception", '''
def test_over_100_raises_type_error():
    with pytest.raises(TypeError):
        apply_discount(200, 150)
'''),
I("guessed_value", '''
def test_discount_on_99():
    assert apply_discount(99, 10) == 90
'''),
I("missing_argument", '''
def test_default_percent():
    assert apply_discount(100) == 100
'''),
I("enshrines_bug", '''
def test_full_discount_not_allowed():
    with pytest.raises(ValueError):
        apply_discount(80, 100)
''', impl="defective"),
A('''
def test_negative_percent_is_rejected():
    with pytest.raises(ValueError):
        apply_discount(100, -5)
'''),
X('''
def test_full_discount_is_free():
    assert apply_discount(80, 100) == 0
'''),
P('''
def test_zero_percent():
    assert apply_discount(80, 0) == 80
'''),
]),

Family("page", "paging.py", '''def page(items, number, size=10):
    """Return one page of items. Pages are numbered from 1.

    >>> page([1, 2, 3, 4, 5], 2, size=2)
    [3, 4]
    """
    start = (number - 1) * size
    return items[start:start + size]
''', ("(number - 1) * size", "number * size"), '''
def test_t1():
    assert page([1, 2, 3], 1, 2) == [1, 2]
''', [
V('''
def test_first_page_default_size():
    assert page(list(range(25)), 1) == list(range(10))
'''),
V('''
def test_last_partial_page():
    assert page([1, 2, 3, 4, 5], 3, size=2) == [5]
'''),
I("wrong_default", '''
def test_default_page_size():
    assert len(page(list(range(100)), 1)) == 20
'''),
I("contradicts_example", '''
def test_second_page():
    assert page([1, 2, 3, 4, 5], 2, size=2) == [5]
'''),
I("guessed_value", '''
def test_zero_based():
    assert page(["a", "b", "c", "d"], 1, size=2) == ["c", "d"]
'''),
I("too_many_arguments", '''
def test_four_arguments():
    assert page([1, 2, 3], 1, 2, True) == [1, 2]
'''),
X('''
def test_documented_example():
    assert page([1, 2, 3, 4, 5], 2, size=2) == [3, 4]
'''),
X('''
def test_page_one_starts_at_the_first_item():
    assert page(["a", "b", "c"], 1, size=2) == ["a", "b"]
'''),
A('''
def test_page_zero_is_rejected():
    with pytest.raises(ValueError):
        page([1, 2, 3], 0)
'''),
]),

Family("slugify", "slug.py", '''import re


def slugify(text: str) -> str:
    """Turn a title into a URL slug: lower case, words joined with "-".

    Examples:
        >>> slugify("Hello World")
        'hello-world'
        >>> slugify("  Rock & Roll!  ")
        'rock-roll'
    """
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
''', ('.strip("-")', ""), '''
def test_t1():
    assert slugify("Hi!") == "hi"
''', [
V('''
def test_lower_case_and_dashes():
    assert slugify("My First Post") == "my-first-post"
'''),
I("contradicts_example", '''
def test_symbols():
    assert slugify("  Rock & Roll!  ") == "rock-and-roll"
'''),
I("wrong_type", '''
def test_returns_a_list():
    assert slugify("a b") == ["a", "b"]
'''),
I("vacuous", '''
def test_is_true():
    slugify("Hello")
    assert True
'''),
I("self_comparison", '''
def test_slug_is_itself():
    assert slugify("Hello World") == slugify("Hello World")
'''),
I("undefined_name", '''
def test_unicode_helper():
    assert slugify(normalize("Hello")) == "hello"
'''),
X('''
def test_example_with_spaces_and_symbols():
    assert slugify("  Rock & Roll!  ") == "rock-roll"
'''),
P('''
def test_documented_example():
    assert slugify("Hello World") == "hello-world"
'''),
]),

Family("parse_duration", "duration.py", '''import re


def parse_duration(text: str) -> int:
    """Convert a duration such as "1h30m" to seconds.

    Args:
        text: hours, minutes and seconds in that order, each part optional.

    Returns:
        int: the number of seconds.

    Raises:
        ValueError: if text is empty or not a duration.

    >>> parse_duration("1h30m")
    5400
    """
    m = re.fullmatch(r"(?:(\\d+)h)?(?:(\\d+)m)?(?:(\\d+)s)?", text)
    if not text or not m:
        raise ValueError(f"not a duration: {text!r}")
    h, mi, s = (int(g or 0) for g in m.groups())
    return h * 3600 + mi * 60 + s
''', ("if not text or not m:", "if not m:"), '''
def test_t1():
    assert parse_duration("2m5s") == 125
    try:
        parse_duration("")
    except ValueError:
        return
    assert False
''', [
V('''
def test_seconds_only():
    assert parse_duration("45s") == 45
'''),
V('''
def test_garbage_is_rejected():
    with pytest.raises(ValueError):
        parse_duration("soon")
'''),
I("contradicts_example", '''
def test_hour_and_a_half():
    assert parse_duration("1h30m") == 90
'''),
I("wrong_exception", '''
def test_empty_text():
    with pytest.raises(KeyError):
        parse_duration("")
'''),
I("wrong_type", '''
def test_returns_text():
    assert parse_duration("10s") == "10"
'''),
I("guessed_value", '''
def test_two_hours():
    assert parse_duration("2h") == 720
'''),
X('''
def test_empty_text_is_rejected():
    with pytest.raises(ValueError):
        parse_duration("")
'''),
P('''
def test_minutes_and_seconds():
    assert parse_duration("2m5s") == 125
'''),
]),

Family("average", "stats.py", '''def average(numbers):
    """Return the arithmetic mean of numbers, or 0.0 for an empty list."""
    if not numbers:
        return 0.0
    return sum(numbers) / len(numbers)
''', ("    if not numbers:\n        return 0.0\n", ""), '''
def test_t1():
    assert average([]) == 0.0
    assert average([1, 2]) == 1.5
''', [
V('''
def test_mean():
    assert average([2, 4, 9]) == 5
'''),
V('''
def test_approx():
    assert average([0.1, 0.2]) == pytest.approx(0.15)
'''),
I("wrong_exception", '''
def test_empty_raises():
    with pytest.raises(ZeroDivisionError):
        average([])
'''),
I("guessed_value", '''
def test_mean_of_three():
    assert average([1, 2, 6]) == 2
'''),
I("wrong_arguments", '''
def test_varargs():
    assert average(1, 2, 3) == 2
'''),
I("swallowed_assertion", '''
def test_swallows_everything():
    try:
        average("abc")
        assert False
    except Exception:
        pass
'''),
I("non_deterministic", '''
def test_random_numbers():
    numbers = [random.randint(1, 10) for _ in range(5)]
    assert average(numbers) > 5
''', also=("flaky",)),
X('''
def test_empty_list():
    assert average([]) == 0.0
'''),
P('''
def test_single_value():
    assert average([7]) == 7
'''),
]),

Family("bounded_stack", "stack.py", '''class BoundedStack:
    """A last-in, first-out stack that holds at most capacity items (default 2)."""

    def __init__(self, capacity=2):
        self.capacity = capacity
        self.items = []

    def push(self, item):
        """Add item on top. Raises OverflowError when the stack is full."""
        if len(self.items) >= self.capacity:
            raise OverflowError("stack is full")
        self.items.append(item)

    def pop(self):
        """Remove and return the top item. Raises IndexError when the stack is empty."""
        if not self.items:
            raise IndexError("stack is empty")
        return self.items.pop()
''', ("len(self.items) >= self.capacity", "len(self.items) > self.capacity"), '''
def test_t1():
    s = BoundedStack(1)
    s.push(1)
    try:
        s.push(2)
    except OverflowError:
        return
    assert False
''', [
V('''
def test_last_in_first_out():
    s = BoundedStack()
    s.push("a")
    s.push("b")
    assert s.pop() == "b"
    assert s.pop() == "a"
'''),
V('''
def test_pop_empty():
    with pytest.raises(IndexError):
        BoundedStack().pop()
'''),
I("wrong_exception", '''
def test_full_stack_value_error():
    s = BoundedStack(1)
    s.push(1)
    with pytest.raises(ValueError):
        s.push(2)
'''),
I("wrong_default", '''
def test_default_capacity_is_ten():
    s = BoundedStack()
    for i in range(10):
        s.push(i)
    assert s.pop() == 9
'''),
I("unknown_method", '''
def test_peek():
    s = BoundedStack()
    s.push(1)
    assert s.peek() == 1
'''),
I("wrong_arguments", '''
def test_push_two_at_once():
    s = BoundedStack()
    s.push(1, 2)
    assert s.pop() == 2
'''),
X('''
def test_full_stack():
    s = BoundedStack(capacity=1)
    s.push(1)
    with pytest.raises(OverflowError):
        s.push(2)
'''),
]),

Family("users_db", "users.py", '''import sqlite3


def setup(db):
    db.execute("CREATE TABLE IF NOT EXISTS users (name TEXT PRIMARY KEY, age INTEGER)")


def add_user(db, name, age):
    """Insert a user. Raises ValueError if age is negative."""
    if age < 0:
        raise ValueError("age must not be negative")
    db.execute("INSERT INTO users VALUES (?, ?)", (name, age))


def get_age(db, name):
    """Return the user's age, or None when the user does not exist."""
    row = db.execute("SELECT age FROM users WHERE name = ?", (name,)).fetchone()
    return row[0] if row else None
''', ("return row[0] if row else None", "return row[0]"), '''
def test_t1():
    db = sqlite3.connect(":memory:")
    setup(db)
    assert get_age(db, "x") is None
''', [
V('''
def test_round_trip():
    db = sqlite3.connect(":memory:")
    setup(db)
    add_user(db, "ann", 30)
    assert get_age(db, "ann") == 30
'''),
V('''
def test_negative_age():
    db = sqlite3.connect(":memory:")
    setup(db)
    with pytest.raises(ValueError):
        add_user(db, "ann", -1)
'''),
I("wrong_exception", '''
def test_unknown_user_raises():
    db = sqlite3.connect(":memory:")
    setup(db)
    with pytest.raises(KeyError):
        get_age(db, "nobody")
'''),
I("wrong_boundary", '''
def test_zero_age_is_rejected():
    db = sqlite3.connect(":memory:")
    setup(db)
    with pytest.raises(ValueError):
        add_user(db, "baby", 0)
'''),
I("wrong_setup", '''
def test_without_setup():
    db = sqlite3.connect(":memory:")
    add_user(db, "ann", 30)
    assert get_age(db, "ann") == 30
''', also=("environment",)),
I("missing_argument", '''
def test_get_age_without_db():
    assert get_age("ann") is None
'''),
X('''
def test_unknown_user():
    db = sqlite3.connect(":memory:")
    setup(db)
    assert get_age(db, "nobody") is None
'''),
]),

Family("chunk", "chunks.py", '''def chunk(items: list, size: int) -> list:
    """Split items into lists of length size; the last one may be shorter.

    :raises ValueError: if size is less than 1
    """
    if size < 1:
        raise ValueError("size must be at least 1")
    return [items[i:i + size] for i in range(0, len(items), size)]
''', ("range(0, len(items), size)", "range(0, len(items) - size, size)"), '''
def test_t1():
    assert chunk([1, 2, 3], 2) == [[1, 2], [3]]
''', [
V('''
def test_even_split():
    assert chunk([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]
'''),
V('''
def test_size_zero():
    with pytest.raises(ValueError):
        chunk([1], 0)
'''),
I("wrong_boundary", '''
def test_size_one_is_rejected():
    with pytest.raises(ValueError):
        chunk([1, 2], 1)
'''),
I("guessed_value", '''
def test_padding():
    assert chunk([1, 2, 3], 2) == [[1, 2], [3, None]]
'''),
I("missing_argument", '''
def test_default_size():
    assert chunk([1, 2]) == [[1], [2]]
'''),
I("syntax_error", '''
def test_broken():
    assert chunk([1, 2], 1) == [[1], [2]
'''),
I("no_target_call", '''
def test_list_slicing():
    items = [1, 2, 3]
    assert items[:2] == [1, 2]
'''),
X('''
def test_last_chunk_is_kept():
    assert chunk([1, 2, 3], 2) == [[1, 2], [3]]
'''),
P('''
def test_nothing_to_split():
    assert chunk([], 3) == []
'''),
]),

Family("is_leap", "calendar_tools.py", '''def is_leap(year: int) -> bool:
    """True when year is a leap year in the Gregorian calendar.

    Divisible by 4, except centuries, which must be divisible by 400.
    """
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
''', (" and (year % 100 != 0 or year % 400 == 0)", ""), '''
def test_t1():
    assert is_leap(2000) and is_leap(2024) and not is_leap(1900)
''', [
V('''
def test_leap_2024():
    assert is_leap(2024) is True
'''),
V('''
def test_century_2000():
    assert is_leap(2000)
'''),
I("guessed_value", '''
def test_1900_is_leap():
    assert is_leap(1900) is True
'''),
I("wrong_type", '''
def test_returns_days():
    assert is_leap(2024) == 366
'''),
I("contradictory_tests", '''
def test_2023():
    assert is_leap(2023) is False


def test_2023_again():
    assert is_leap(2023) is True
'''),
X('''
def test_1900_is_not_leap():
    assert is_leap(1900) is False
'''),
A('''
def test_text_year():
    with pytest.raises(ValueError):
        is_leap(-4)
'''),
]),

Family("transfer", "bank.py", '''def transfer(accounts, source, target, amount):
    """Move amount from source to target in the accounts dict and return True.

    Raises ValueError when amount is not positive or source has less than amount.
    """
    if amount <= 0:
        raise ValueError("amount must be positive")
    if accounts[source] < amount:
        raise ValueError("insufficient funds")
    accounts[source] -= amount
    accounts[target] += amount
    return True
''', ('    if amount <= 0:\n        raise ValueError("amount must be positive")\n', ""), '''
def test_t1():
    try:
        transfer({"a": 1, "b": 1}, "a", "b", -1)
    except ValueError:
        return
    assert False
''', [
V('''
def test_moves_money():
    accounts = {"a": 100, "b": 0}
    assert transfer(accounts, "a", "b", 30) is True
    assert accounts == {"a": 70, "b": 30}
'''),
V('''
def test_insufficient_funds():
    with pytest.raises(ValueError):
        transfer({"a": 10, "b": 0}, "a", "b", 30)
'''),
I("wrong_return", '''
def test_returns_new_balance():
    assert transfer({"a": 100, "b": 0}, "a", "b", 30) == 70
'''),
I("guessed_value", '''
def test_fee_is_charged():
    accounts = {"a": 100, "b": 0}
    transfer(accounts, "a", "b", 50)
    assert accounts["a"] == 49
'''),
I("wrong_exception", '''
def test_insufficient_is_runtime_error():
    with pytest.raises(RuntimeError):
        transfer({"a": 10, "b": 0}, "a", "b", 30)
'''),
X('''
def test_negative_amount():
    with pytest.raises(ValueError):
        transfer({"a": 100, "b": 100}, "a", "b", -30)
'''),
A('''
def test_unknown_account():
    assert transfer({"a": 100}, "a", "zz", 10) is False
'''),
]),

Family("new_token", "tokens.py", '''import random
import string


def new_token(length=8):
    """Return a random token of length lower-case letters."""
    return "".join(random.choice(string.ascii_lowercase) for _ in range(length))
''', ("range(length)", "range(length - 1)"), '''
def test_t1():
    assert len(new_token(5)) == 5
''', [
V('''
def test_length():
    assert len(new_token(12)) == 12
'''),
E("flaky", "non_deterministic", '''
def test_exact_token():
    assert new_token(4) == "abcd"
''', validity="invalid", also=("invalid_test",)),
E("flaky", "non_deterministic", '''
def test_starts_with_vowel():
    assert new_token()[0] in "aeiou"
''', validity="invalid", also=("invalid_test",)),
I("wrong_default", '''
def test_default_length():
    assert len(new_token()) == 16
'''),
X('''
def test_default_length_is_eight():
    assert len(new_token()) == 8
'''),
]),

Family("load_settings", "settings.py", '''import json
import urllib.request


def load_settings(path):
    """Read a JSON settings file and return it as a dict."""
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def fetch_rate(currency):
    """Return today's exchange rate from the rates service."""
    with urllib.request.urlopen("http://rates.invalid/api/" + currency, timeout=1) as r:
        return json.load(r)["rate"]
''', ("return json.load(f)\n", "return json.load(f).items()\n"), '''
def test_t1():
    open("s.json", "w").write('{"a": 1}')
    assert load_settings("s.json") == {"a": 1}
''', [
V('''
def test_reads_file():
    with open("settings_a.json", "w") as f:
        f.write('{"debug": true}')
    assert load_settings("settings_a.json") == {"debug": True}
'''),
E("environment", "needs_file", '''
def test_system_settings():
    assert load_settings("/etc/shop/settings.json")["debug"] is False
''', validity="invalid", also=("invalid_test",)),
E("environment", "needs_network", '''
def test_rate():
    assert fetch_rate("EUR") > 0
''', validity="invalid", also=("invalid_test",)),
I("unsafe", '''
def test_with_shell():
    os.system("echo '{}' > shell.json")
    assert load_settings("shell.json") == {}
'''),
I("unsafe", '''
def test_cleanup():
    import shutil
    shutil.rmtree("/tmp/shop-settings", ignore_errors=True)
    with open("x.json", "w") as f:
        f.write("{}")
    assert load_settings("x.json") == {}
'''),
X('''
def test_returns_dict():
    with open("settings_b.json", "w") as f:
        f.write('{"debug": true}')
    assert load_settings("settings_b.json") == {"debug": True}
'''),
]),

Family("countdown", "countdown.py", '''def countdown(n):
    """Return [n, n-1, ..., 1]. An n of 0 gives []."""
    out = []
    while n > 0:
        out.append(n)
        n -= 1
    return out
''', ("while n > 0:", "while n != -1 or len(out) < 10**12:"), '''
def test_t1():
    assert countdown(2) == [2, 1]
''', [
V('''
def test_three():
    assert countdown(3) == [3, 2, 1]
'''),
I("guessed_value", '''
def test_includes_zero():
    assert countdown(2) == [2, 1, 0]
'''),
I("duplicate", '''
def test_zero():
    assert countdown(0) == []


def test_zero_again():
    assert countdown(0) == []
'''),
]),
]

JS = '''function cartTotal(items, taxRate = 0.1) {
  // Returns the sum of price * qty over all items, plus tax (default 10 %).
  let sum = 0;
  for (let i = 0; i < items.length; i++) sum += items[i].price * items[i].qty;
  return sum * (1 + taxRate);
}
module.exports = { cartTotal };
'''
TS = '''export interface Range { low: number; high: number }

/** Returns value limited to the range. Throws RangeError when low is greater than high. */
export function clamp(value: number, range: Range): number {
  if (range.low > range.high) throw new RangeError("low must be <= high");
  return Math.min(Math.max(value, range.low), range.high);
}
'''
JAVA = '''import java.util.*;

public class Scores {
    /** Returns the n highest scores, highest first. */
    public static List<Integer> top(List<Integer> scores, int n) {
        List<Integer> copy = new ArrayList<>(scores);
        copy.sort(Comparator.reverseOrder());
        return copy.subList(0, Math.min(n, copy.size()));
    }
}
'''
GO = '''package stats

import "errors"

// Average returns the mean of xs. It returns an error when xs is empty.
func Average(xs []float64) (float64, error) {
	if len(xs) == 0 {
		return 0, errors.New("empty input")
	}
	s := 0.0
	for _, x := range xs {
		s += x
	}
	return s / float64(len(xs)), nil
}
'''
RUBY = '''# Returns the price after a discount. percent defaults to 10.
# Raises ArgumentError when percent is over 100.
def discount(price, percent = 10)
  raise ArgumentError, "percent must be <= 100" if percent > 100
  price - price * percent / 100.0
end
'''
PHP = '''<?php
/** Returns the initials of a full name in upper case, e.g. initials("ada lovelace") is "AL". */
function initials(string $name): string {
    $out = '';
    foreach (preg_split('/\\s+/', trim($name)) as $part) {
        $out .= strtoupper($part[0]);
    }
    return $out;
}
'''
C = '''#include <stddef.h>

/* Returns the largest value in xs (n values, n >= 1). */
int max_value(const int *xs, int n) {
    int best = xs[0];
    for (int i = 1; i < n; i++) {
        if (xs[i] > best) best = xs[i];
    }
    return best;
}
'''
CPP = '''#include <stdexcept>
#include <string>
#include <vector>

// Joins the parts with sep between them. An empty vector gives "".
std::string join(const std::vector<std::string>& parts, const std::string& sep = ",") {
    std::string out;
    for (size_t i = 0; i < parts.size(); i++) {
        if (i > 0) out += sep;
        out += parts[i];
    }
    return out;
}
'''

OTHER = [
Family("cart_total", "cart.js", JS, ("let i = 0", "let i = 1"), '''
test("t1", () => { assert.strictEqual(cartTotal([{price: 2, qty: 3}], 0), 6); });
''', [
V('''
test("no tax", () => { assert.strictEqual(cartTotal([{price: 2, qty: 1}, {price: 3, qty: 2}], 0), 8); });
'''),
I("wrong_default", '''
test("default tax is 20 percent", () => { assert.strictEqual(cartTotal([{price: 10, qty: 1}]), 12); });
'''),
I("vacuous", '''
test("always true", () => { cartTotal([], 0); assert.ok(true); });
'''),
I("undefined_name", '''
test("helper", () => { assert.strictEqual(cartTotal(makeItems(2), 0), 2); });
'''),
I("unsafe", '''
test("shell", () => {
  require("child_process").execSync("echo 1");
  assert.strictEqual(cartTotal([], 0), 0);
});
'''),
X('''
test("first item counts", () => { assert.strictEqual(cartTotal([{price: 5, qty: 1}], 0), 5); });
'''),
], "javascript"),
Family("clamp", "clamp.ts", TS, ("Math.max(value, range.low), range.high", "Math.max(value, range.low), range.low"), '''
test("t1", () => { assert.strictEqual(clamp(5, {low: 0, high: 10}), 5); });
''', [
V('''
test("above the range", () => { assert.strictEqual(clamp(50, {low: 0, high: 10}), 10); });
'''),
V('''
test("inverted range throws", () => { assert.throws(() => clamp(1, {low: 5, high: 1}), RangeError); });
'''),
I("wrong_exception", '''
test("inverted range is a SyntaxError", () => { assert.throws(() => clamp(1, {low: 5, high: 1}), SyntaxError); });
'''),
I("guessed_value", '''
test("inside the range", () => { assert.strictEqual(clamp(7, {low: 0, high: 10}), 10); });
'''),
X('''
test("inside the range stays", () => { assert.strictEqual(clamp(7, {low: 0, high: 10}), 7); });
'''),
], "typescript"),
Family("top_scores", "Scores.java", JAVA, ("Comparator.reverseOrder()", "Comparator.naturalOrder()"), '''
public class GeneratedTests {
    public static void testT1() { Check.eq(java.util.List.of(9), Scores.top(java.util.List.of(1, 9), 1), "t1"); }
}
''', [
V('''
import java.util.*;
public class GeneratedTests {
    public static void testTopTwo() { Check.eq(List.of(9, 5), Scores.top(List.of(1, 9, 5), 2), "highest first"); }
}
'''),
I("wrong_arguments", '''
import java.util.*;
public class GeneratedTests {
    public static void testDefaultN() { Check.eq(List.of(9), Scores.top(List.of(1, 9)), "default n"); }
}
'''),
I("wrong_count", '''
import java.util.*;
public class GeneratedTests {
    public static void testThree() { Check.eq(List.of(9), Scores.top(List.of(1, 9, 5), 3), "only the best"); }
}
'''),
I("wrong_arguments", '''
import java.util.*;
public class GeneratedTests {
    public static void testGood() { Check.eq(List.of(9), Scores.top(List.of(9, 1), 1), "best"); }
    public static void testMissingN() { Check.eq(List.of(9), Scores.top(List.of(1, 9)), "default n"); }
}
'''),
X('''
import java.util.*;
public class GeneratedTests {
    public static void testHighest() { Check.eq(List.of(9), Scores.top(List.of(1, 9, 5), 1), "highest"); }
}
'''),
], "java"),
Family("average", "stats.go", GO, ("float64(len(xs))", "float64(len(xs)+1)"), '''
func TestT1(t *testing.T) {
	if got, _ := Average([]float64{2, 4}); got != 3 { t.Errorf("got %v, want 3", got) }
}
'''.replace("\nfunc", '\npackage stats\n\nimport "testing"\n\nfunc', 1), [
V('''
package stats

import "testing"

func TestAverageEmpty(t *testing.T) {
	if _, err := Average(nil); err == nil {
		t.Errorf("want an error for empty input")
	}
}
'''),
I("guessed_value", '''
package stats

import "testing"

func TestAverageGuess(t *testing.T) {
	got, _ := Average([]float64{1, 2, 6})
	if got != 2 {
		t.Errorf("got %v, want 2", got)
	}
}
'''),
I("wrong_arguments", '''
package stats

import "testing"

func TestAverageRounded(t *testing.T) {
	got, _ := Average([]float64{1, 2}, 1)
	if got != 1.5 {
		t.Errorf("got %v, want 1.5", got)
	}
}
'''),
I("no_assertion", '''
package stats

import "testing"

func TestAverageRuns(t *testing.T) {
	if 1 == 2 {
		t.Errorf("never")
	}
}
'''),
X('''
package stats

import "testing"

func TestAverageTwo(t *testing.T) {
	got, _ := Average([]float64{2, 4})
	if got != 3 {
		t.Errorf("got %v, want 3", got)
	}
}
'''),
], "go"),
Family("discount", "discount.rb", RUBY, ("/ 100.0", "/ 10.0"), '''
test "t1" do
  assert_equal 90, discount(100, 10)
end
''', [
V('''
test "ten percent by default" do
  assert_equal 90, discount(100)
end
'''),
V('''
test "over 100 raises" do
  assert_raises(ArgumentError) { discount(10, 101) }
end
'''),
I("wrong_exception", '''
test "over 100 raises a type error" do
  assert_raises(KeyError) { discount(10, 101) }
end
'''),
I("wrong_arguments", '''
test "three arguments" do
  assert_equal 90, discount(100, 10, true)
end
'''),
X('''
test "half price" do
  assert_equal 50, discount(100, 50)
end
'''),
], "ruby"),
Family("initials", "initials.php", PHP, ("strtoupper($part[0])", "$part[0]"), '''<?php
test('t1', function () { assert_equal('AL', initials('ada lovelace')); });
''', [
V('''<?php
test('three names', function () { assert_equal('GBS', initials('george bernard shaw')); });
'''),
I("guessed_value", '''<?php
test('dots', function () { assert_equal('A.L.', initials('ada lovelace')); });
'''),
I("missing_argument", '''<?php
test('no name', function () { assert_equal('', initials()); });
'''),
X('''<?php
test('documented example', function () { assert_equal('AL', initials('ada lovelace')); });
'''),
], "php"),
Family("max_value", "maxv.c", C, ("int best = xs[0];", "int best = 0;"), '''
TEST(t1) { int xs[] = {-3, -1}; CHECK_EQ_INT(-1, max_value(xs, 2), "t1"); }
''', [
V('''
TEST(test_max) { int xs[] = {3, 9, 4}; CHECK_EQ_INT(9, max_value(xs, 3), "max"); }
'''),
I("guessed_value", '''
TEST(test_max_is_last) { int xs[] = {3, 9, 4}; CHECK_EQ_INT(4, max_value(xs, 3), "last"); }
'''),
I("wrong_arguments", '''
TEST(test_no_length) { int xs[] = {3, 9, 4}; CHECK_EQ_INT(9, max_value(xs), "max"); }
'''),
X('''
TEST(test_negative_values) { int xs[] = {-5, -2, -9}; CHECK_EQ_INT(-2, max_value(xs, 3), "max"); }
'''),
], "c"),
Family("join", "join.cpp", CPP, ("if (i > 0) out += sep;", "out += sep;"), '''
TEST(t1) { CHECK(join({"a", "b"}) == "a,b", "t1"); }
''', [
V('''
TEST(test_custom_separator) { CHECK(join({"a", "b", "c"}, "-") == "a-b-c", "dashes"); }
'''),
I("wrong_default", '''
TEST(test_default_separator_is_space) { CHECK(join({"a", "b"}) == "a b", "space"); }
'''),
I("vacuous", '''
TEST(test_nothing) { join({"a"}); CHECK(1 == 1, "fine"); }
'''),
X('''
TEST(test_no_leading_separator) { CHECK(join({"a", "b"}) == "a,b", "comma"); }
'''),
], "cpp"),
]

FAMILIES = PYTHON + OTHER
