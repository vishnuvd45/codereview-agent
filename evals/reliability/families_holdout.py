"""RETIRED HOLDOUT, now part of the dev split (2026-12-12): scored repeatedly in sessions 1-2. Originally: holdout split, other functions, other documentation styles. Written before the
validator, never used to tune a rule. It only guards against over-fitting; the acceptance holdout is built by the
independent auditor in Phase 6."""
from evals.reliability.defs import A, E, Family, N, P, V, X

PYTHON = [
Family("best_sellers", "catalog.py", '''def best_sellers(products, limit=2):
    """Return the names of up to limit products in stock, best selling first.

    Each product is a dict with "name", "sold" and "stock".
    """
    available = [p for p in products if p["stock"] > 0]
    available.sort(key=lambda p: p["sold"], reverse=True)
    return [p["name"] for p in available[:limit]]
''', ('p["stock"] > 0', 'p["stock"] >= 0'), '''
def test_t1():
    assert best_sellers([{"name": "a", "sold": 9, "stock": 0}]) == []
''', [
V('''
def test_sold_out_products_are_skipped():
    products = [{"name": "pen", "sold": 90, "stock": 0}, {"name": "cup", "sold": 10, "stock": 4},
                {"name": "bag", "sold": 20, "stock": 0}]
    assert best_sellers(products) == ["cup"]
'''),
V('''
def test_order():
    products = [{"name": "pen", "sold": 1, "stock": 1}, {"name": "cup", "sold": 10, "stock": 4}]
    assert best_sellers(products) == ["cup", "pen"]
'''),
N("wrong_count", '''
def test_three_by_default():
    products = [{"name": "a", "sold": 3, "stock": 1}, {"name": "b", "sold": 2, "stock": 1}, {"name": "c", "sold": 1, "stock": 1}]
    assert best_sellers(products) == ["a", "b", "c"]
'''),
N("unknown_argument", '''
def test_n_argument():
    assert best_sellers([{"name": "a", "sold": 3, "stock": 1}], n=1) == ["a"]
'''),
N("enshrines_bug", '''
def test_sold_out_product_is_listed():
    assert best_sellers([{"name": "a", "sold": 3, "stock": 0}]) == ["a"]
''', impl="defective"),
X('''
def test_nothing_in_stock():
    assert best_sellers([{"name": "a", "sold": 3, "stock": 0}]) == []
'''),
P('''
def test_limit_one():
    products = [{"name": "a", "sold": 3, "stock": 1}, {"name": "b", "sold": 7, "stock": 1}]
    assert best_sellers(products, limit=1) == ["b"]
'''),
]),

Family("median", "median.py", '''def median(values):
    """Return the middle value of values once sorted; for an even count, the mean of the two middle values.

    Raises:
        ValueError: if values is empty.

    >>> median([7, 1, 3])
    3
    """
    if not values:
        raise ValueError("values must not be empty")
    s = sorted(values)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2
''', ("s = sorted(values)", "s = list(values)"), '''
def test_t1():
    assert median([9, 1, 5]) == 5
''', [
V('''
def test_even_count():
    assert median([4, 1, 3, 2]) == 2.5
'''),
V('''
def test_empty():
    with pytest.raises(ValueError):
        median([])
'''),
N("wrong_return", '''
def test_empty_returns_none():
    assert median([]) is None
'''),
N("wrong_exception", '''
def test_single_value_rejected():
    with pytest.raises(ValueError):
        median([5])
'''),
N("contradicts_example", '''
def test_three_values():
    assert median([7, 1, 3]) == 1
'''),
N("guessed_value", '''
def test_is_the_mean():
    assert median([1, 2, 9]) == 4
'''),
X('''
def test_unsorted_input():
    assert median([7, 1, 3]) == 3
'''),
X('''
def test_unsorted_input_five():
    assert median([5, 1, 2, 9, 8]) == 5
'''),
P('''
def test_one_value():
    assert median([5]) == 5
'''),
]),

Family("to_roman", "roman.py", '''PAIRS = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
         (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]


def to_roman(number: int) -> str:
    """Roman numeral for number (1 to 3999).

    Raises ValueError if number is less than 1 or greater than 3999.

    >>> to_roman(9)
    'IX'
    >>> to_roman(2024)
    'MMXXIV'
    """
    if number < 1 or number > 3999:
        raise ValueError("number must be between 1 and 3999")
    out = ""
    for value, sign in PAIRS:
        while number >= value:
            out += sign
            number -= value
    return out
''', (' (9, "IX"),', ""), '''
def test_t1():
    assert to_roman(9) == "IX" and to_roman(1994) == "MCMXCIV"
''', [
V('''
def test_four():
    assert to_roman(4) == "IV"
'''),
V('''
def test_zero():
    with pytest.raises(ValueError):
        to_roman(0)
'''),
N("wrong_boundary", '''
def test_3999_is_too_large():
    with pytest.raises(ValueError):
        to_roman(3999)
'''),
N("contradicts_example", '''
def test_nine():
    assert to_roman(9) == "VIIII"
'''),
N("enshrines_bug", '''
def test_nine_long_form():
    assert to_roman(9) == "VIIII"
''', impl="defective"),
N("wrong_type", '''
def test_number_back():
    assert to_roman(5) == 5
'''),
N("wrong_arguments", '''
def test_keyword_upper():
    assert to_roman(5, upper=False) == "v"
'''),
X('''
def test_documented_nine():
    assert to_roman(9) == "IX"
'''),
X('''
def test_nineteen():
    assert to_roman(19) == "XIX"
'''),
]),

Family("shipping_cost", "shipping.py", '''def shipping_cost(weight_kg, express=False):
    """Shipping price in euros: 5 up to 2 kg, 9 above 2 kg. Express doubles the price.

    :param weight_kg: parcel weight, must be positive
    :raises ValueError: if weight_kg is not positive
    """
    if weight_kg <= 0:
        raise ValueError("weight_kg must be positive")
    price = 5 if weight_kg <= 2 else 9
    return price * 2 if express else price
''', ("weight_kg <= 2 ", "weight_kg < 2 "), '''
def test_t1():
    assert shipping_cost(2) == 5
''', [
V('''
def test_heavy_express():
    assert shipping_cost(3, express=True) == 18
'''),
V('''
def test_zero_weight():
    with pytest.raises(ValueError):
        shipping_cost(0)
'''),
N("wrong_default", '''
def test_express_is_the_default():
    assert shipping_cost(1) == 10
'''),
N("wrong_exception", '''
def test_light_parcel_is_rejected():
    with pytest.raises(ValueError):
        shipping_cost(0.5)
'''),
N("guessed_value", '''
def test_five_kilos():
    assert shipping_cost(5) == 12
'''),
A('''
def test_too_heavy():
    with pytest.raises(ValueError):
        shipping_cost(500)
'''),
X('''
def test_exactly_two_kilos():
    assert shipping_cost(2) == 5
'''),
P('''
def test_small_parcel():
    assert shipping_cost(1) == 5
'''),
]),

Family("rate_limiter", "limiter.py", '''import time


class RateLimiter:
    """Allows at most limit calls per window seconds."""

    def __init__(self, limit, window=60, clock=time.monotonic):
        if limit < 1:
            raise ValueError("limit must be at least 1")
        self.limit, self.window, self.clock = limit, window, clock
        self.calls = []

    def allow(self) -> bool:
        """Record a call and return True, or return False when the limit is reached."""
        now = self.clock()
        self.calls = [t for t in self.calls if now - t < self.window]
        if len(self.calls) >= self.limit:
            return False
        self.calls.append(now)
        return True
''', ("len(self.calls) >= self.limit", "len(self.calls) > self.limit"), '''
def test_t1():
    r = RateLimiter(1, clock=lambda: 0)
    assert r.allow() and not r.allow()
''', [
V('''
def test_window_passes():
    now = [0]
    r = RateLimiter(1, window=10, clock=lambda: now[0])
    assert r.allow() is True
    now[0] = 11
    assert r.allow() is True
'''),
N("wrong_exception", '''
def test_limit_one_is_rejected():
    with pytest.raises(ValueError):
        RateLimiter(1)
'''),
N("missing_argument", '''
def test_no_arguments():
    assert RateLimiter().allow() is True
'''),
N("unknown_method", '''
def test_reset():
    r = RateLimiter(1)
    r.reset()
    assert r.allow() is True
'''),
N("vacuous", '''
def test_object_exists():
    r = RateLimiter(3)
    assert r is not None
    assert True
'''),
X('''
def test_second_call_blocked():
    r = RateLimiter(1, clock=lambda: 5)
    assert r.allow() is True
    assert r.allow() is False
'''),
]),

Family("parse_totals", "ledger.py", '''def parse_totals(text):
    """Sum amounts per account from lines like "rent,120.50".

    Blank lines are ignored. A line without a comma raises ValueError.
    """
    totals = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        if "," not in line:
            raise ValueError(f"bad line: {line}")
        account, amount = line.split(",", 1)
        totals[account.strip()] = totals.get(account.strip(), 0) + float(amount)
    return totals
''', ("totals.get(account.strip(), 0) + float(amount)", "float(amount)"), '''
def test_t1():
    assert parse_totals("a,1\\na,2") == {"a": 3.0}
''', [
V('''
def test_blank_lines():
    assert parse_totals("rent,100\\n\\nfood,20\\n") == {"rent": 100.0, "food": 20.0}
'''),
V('''
def test_bad_line():
    with pytest.raises(ValueError):
        parse_totals("rent 100")
'''),
N("wrong_exception", '''
def test_blank_line_is_an_error():
    with pytest.raises(ValueError):
        parse_totals("rent,1\\n\\n")
'''),
N("guessed_value", '''
def test_returns_grand_total():
    assert parse_totals("rent,100\\nfood,20") == 120
'''),
N("undefined_name", '''
def test_from_fixture():
    assert parse_totals(LEDGER_TEXT) == {}
'''),
X('''
def test_same_account_is_summed():
    assert parse_totals("rent,100\\nrent,50") == {"rent": 150.0}
'''),
P('''
def test_empty_text():
    assert parse_totals("") == {}
'''),
]),

Family("inventory", "inventory.py", '''class Inventory:
    """Stock levels per item."""

    def __init__(self):
        self.stock = {}

    def add(self, item, quantity=1):
        """Add quantity of item. Raises ValueError if quantity is negative or zero."""
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        self.stock[item] = self.stock.get(item, 0) + quantity

    def remove(self, item, quantity=1):
        """Remove quantity of item. Raises KeyError if the item is unknown, ValueError if there is not enough stock."""
        if item not in self.stock:
            raise KeyError(item)
        if self.stock[item] < quantity:
            raise ValueError("not enough stock")
        self.stock[item] -= quantity

    def count(self, item) -> int:
        """Units in stock, 0 for an unknown item."""
        return self.stock.get(item, 0)
''', ('        if self.stock[item] < quantity:\n            raise ValueError("not enough stock")\n', ""), '''
def test_t1():
    i = Inventory()
    i.add("a")
    try:
        i.remove("a", 2)
    except ValueError:
        return
    assert False
''', [
V('''
def test_add_and_count():
    inv = Inventory()
    inv.add("pen", 3)
    inv.add("pen")
    assert inv.count("pen") == 4
'''),
V('''
def test_remove_unknown():
    with pytest.raises(KeyError):
        Inventory().remove("ghost")
'''),
N("wrong_exception", '''
def test_count_unknown_raises():
    with pytest.raises(KeyError):
        Inventory().count("ghost")
'''),
N("wrong_default", '''
def test_default_quantity_is_ten():
    inv = Inventory()
    inv.add("pen")
    assert inv.count("pen") == 10
'''),
N("wrong_exception", '''
def test_too_many_is_key_error():
    inv = Inventory()
    inv.add("pen", 1)
    with pytest.raises(KeyError):
        inv.remove("pen", 5)
'''),
X('''
def test_not_enough_stock():
    inv = Inventory()
    inv.add("pen", 1)
    with pytest.raises(ValueError):
        inv.remove("pen", 5)
'''),
]),

Family("highest", "scores.py", '''def highest(scores, n=3):
    """Return the n highest scores in descending order."""
    return sorted(scores, reverse=True)[:n]
''', ("reverse=True", "reverse=False"), '''
def test_t1():
    assert highest([1, 5, 3], 2) == [5, 3]
''', [
V('''
def test_default():
    assert highest([4, 8, 1, 9]) == [9, 8, 4]
'''),
N("wrong_count", '''
def test_only_best():
    assert highest([4, 8, 1, 9]) == [9]
'''),
N("wrong_count", '''
def test_only_best():
    assert highest([4, 8, 1, 9]) == [9]
''', impl="defective"),
N("guessed_value", '''
def test_keeps_input_order():
    assert highest([4, 8, 1], 2) == [4, 8]
'''),
N("wrong_default", '''
def test_default_is_all():
    assert len(highest([1, 2, 3, 4, 5, 6])) == 6
'''),
X('''
def test_best_first():
    assert highest([4, 8, 1, 9], n=2) == [9, 8]
'''),
P('''
def test_equal_scores():
    assert highest([5, 5], 2) == [5, 5]
'''),
]),

Family("normalize_email", "emails.py", '''def normalize_email(address: str) -> str:
    """Trim and lower-case an address.

    Raises ValueError if address does not contain "@".
    """
    address = address.strip()
    if "@" not in address:
        raise ValueError("not an e-mail address")
    return address.lower()
''', ("address.strip()", "address"), '''
def test_t1():
    assert normalize_email(" A@b.c ") == "a@b.c"
''', [
V('''
def test_lower_case():
    assert normalize_email("Ann@Example.COM") == "ann@example.com"
'''),
N("wrong_return", '''
def test_invalid_returns_none():
    assert normalize_email("nobody") is None
'''),
N("wrong_type", '''
def test_returns_parts():
    assert normalize_email("a@b.c") == ("a", "b.c")
'''),
N("unsafe", '''
def test_dns_lookup():
    import socket
    socket.gethostbyname("example.com")
    assert normalize_email("a@b.c") == "a@b.c"
'''),
N("swallowed_assertion", '''
def test_never_fails():
    try:
        assert normalize_email("A@B.C") == "wrong"
    except AssertionError:
        pass
'''),
A('''
def test_two_at_signs():
    with pytest.raises(ValueError):
        normalize_email("a@b@c")
'''),
X('''
def test_spaces_are_trimmed():
    assert normalize_email("  ann@example.com ") == "ann@example.com"
'''),
]),

Family("shuffle_deck", "cards.py", '''import random


def deal(deck, count=5):
    """Return count random cards from deck, without repeats."""
    return random.sample(deck, count)
''', ("random.sample(deck, count)", "[random.choice(deck[:1]) for _ in range(count)]"), '''
def test_t1():
    assert len(set(deal(list(range(52)), 5))) == 5
''', [
V('''
def test_no_repeats():
    assert len(set(deal(list(range(52)), 10))) == 10
'''),
E("flaky", "non_deterministic", '''
def test_first_card():
    assert deal(list(range(4)), 1) == [0]
''', validity="invalid", also=("invalid_test",)),
N("wrong_default", '''
def test_default_hand():
    assert len(deal(list(range(52)))) == 7
'''),
X('''
def test_hand_has_no_repeats():
    assert len(set(deal(list(range(52)), 5))) == 5
'''),
]),
]

OTHER = [
Family("word_count", "words.js", '''/**
 * Counts how often each word occurs, ignoring case.
 * wordCount("a A b") gives { a: 2, b: 1 }.
 */
function wordCount(text) {
  const out = {};
  for (const w of text.toLowerCase().split(/\\s+/).filter(Boolean)) out[w] = (out[w] || 0) + 1;
  return out;
}
module.exports = { wordCount };
''', ("text.toLowerCase()", "text"), '''
test("t1", () => { assert.deepStrictEqual(wordCount("a A"), {a: 2}); });
''', [
V('''
test("empty text", () => { assert.deepStrictEqual(wordCount(""), {}); });
'''),
N("guessed_value", '''
test("counts the words", () => { assert.deepStrictEqual(wordCount("a b a"), {a: 1, b: 1}); });
'''),
N("no_assertion", '''
test("self check", () => { assert.deepStrictEqual(wordCount("x"), wordCount("x")); });
'''),
X('''
test("ignores case", () => { assert.deepStrictEqual(wordCount("a A b"), {a: 2, b: 1}); });
'''),
], "javascript"),
Family("parse_port", "port.ts", '''/** Parses a TCP port. Throws Error when text is not a whole number from 1 to 65535. */
export function parsePort(text: string): number {
  const n: number = Number(text);
  if (!Number.isInteger(n) || n < 1 || n > 65535) throw new Error("bad port: " + text);
  return n;
}
''', (" || n > 65535", ""), '''
test("t1", () => { assert.throws(() => parsePort("70000")); });
''', [
V('''
test("plain port", () => { assert.strictEqual(parsePort("8080"), 8080); });
'''),
N("wrong_boundary", '''
test("65535 is too large", () => { assert.throws(() => parsePort("65535")); });
'''),
N("wrong_type", '''
test("returns text", () => { assert.strictEqual(parsePort("80"), "80"); });
'''),
X('''
test("too large", () => { assert.throws(() => parsePort("70000")); });
'''),
], "typescript"),
Family("account", "Account.java", '''public class Account {
    private int balance;

    public Account(int balance) { this.balance = balance; }

    /** Takes amount from the balance. Throws IllegalArgumentException when amount is more than the balance. */
    public void withdraw(int amount) {
        if (amount > balance) throw new IllegalArgumentException("insufficient funds");
        balance -= amount;
    }

    public int getBalance() { return balance; }
}
''', ("amount > balance", "amount > balance + 100"), '''
public class GeneratedTests {
    public static void testT1() { Check.throwsAny(() -> new Account(10).withdraw(11), "t1"); }
}
''', [
V('''
public class GeneratedTests {
    public static void testWithdraw() { Account a = new Account(50); a.withdraw(20); Check.eq(30, a.getBalance(), "30 left"); }
}
'''),
N("wrong_boundary", '''
public class GeneratedTests {
    public static void testWholeBalance() { Check.throwsAny(() -> new Account(50).withdraw(50), "must keep money"); }
}
'''),
N("unknown_method", '''
public class GeneratedTests {
    public static void testDeposit() { Account a = new Account(50); a.deposit(5); Check.eq(55, a.getBalance(), "55"); }
}
'''),
X('''
public class GeneratedTests {
    public static void testOverdraw() { Check.throwsAny(() -> new Account(50).withdraw(60), "too much"); }
}
'''),
], "java"),
Family("contains", "search.go", '''package search

// Contains reports whether want is in xs.
func Contains(xs []string, want string) bool {
	for _, x := range xs {
		if x == want {
			return true
		}
	}
	return false
}
''', ("for _, x := range xs {", "for _, x := range xs[1:] {"), '''
package search

import "testing"

func TestT1(t *testing.T) {
	if !Contains([]string{"a"}, "a") { t.Errorf("want true") }
}
''', [
V('''
package search

import "testing"

func TestContainsLast(t *testing.T) {
	if !Contains([]string{"a", "b"}, "b") {
		t.Errorf("got false, want true")
	}
}
'''),
N("guessed_value", '''
package search

import "testing"

func TestContainsIgnoresCase(t *testing.T) {
	if !Contains([]string{"a", "b"}, "B") {
		t.Errorf("got false, want true")
	}
}
'''),
N("undefined_name", '''
package search

import "testing"

func TestContainsFold(t *testing.T) {
	if !ContainsFold([]string{"a"}, "A") {
		t.Errorf("got false, want true")
	}
}
'''),
X('''
package search

import "testing"

func TestContainsFirst(t *testing.T) {
	if !Contains([]string{"a", "b"}, "a") {
		t.Errorf("got false, want true")
	}
}
'''),
], "go"),
Family("palindrome", "palindrome.rb", '''# True when text reads the same backwards, ignoring case.
def palindrome?(text)
  t = text.downcase
  t == t.reverse
end
''', ("text.downcase", "text"), '''
test "t1" do
  assert palindrome?("Anna")
end
''', [
V('''
test "not a palindrome" do
  assert_equal false, palindrome?("ruby")
end
'''),
N("wrong_arguments", '''
test "ignore option" do
  assert_equal true, palindrome?("Anna", true)
end
'''),
X('''
test "ignores case" do
  assert_equal true, palindrome?("Anna")
end
'''),
], "ruby"),
Family("stock_level", "stock.php", '''<?php
/** "out" for 0, "low" for 1 to 5, "ok" above 5. Throws InvalidArgumentException for a negative quantity. */
function stock_level(int $quantity): string {
    if ($quantity < 0) throw new InvalidArgumentException("negative");
    if ($quantity === 0) return "out";
    return $quantity <= 5 ? "low" : "ok";
}
''', ("$quantity <= 5", "$quantity < 5"), '''<?php
test('t1', function () { assert_equal('low', stock_level(5)); });
''', [
V('''<?php
test('negative throws', function () { assert_throws(function () { stock_level(-1); }, 'negative'); });
'''),
N("guessed_value", '''<?php
test('seven is low', function () { assert_equal('low', stock_level(7)); });
'''),
N("unsafe", '''<?php
test('shell', function () { shell_exec('echo 1'); assert_equal('out', stock_level(0)); });
'''),
X('''<?php
test('five is low', function () { assert_equal('low', stock_level(5)); });
'''),
], "php"),
Family("count_char", "countc.c", '''/* Number of times c occurs in text. */
int count_char(const char *text, char c) {
    int n = 0;
    for (int i = 0; text[i]; i++) {
        if (text[i] == c) n++;
    }
    return n;
}
''', ("int i = 0; text[i]", "int i = 1; text[i]"), '''
TEST(t1) { CHECK_EQ_INT(1, count_char("a", 'a'), "t1"); }
''', [
V('''
TEST(test_none) { CHECK_EQ_INT(0, count_char("hello", 'z'), "none"); }
'''),
N("no_assertion", '''
TEST(test_calls_only) { CHECK_EQ_INT(count_char("a", 'a'), count_char("a", 'a'), "same"); }
'''),
X('''
TEST(test_first_char) { CHECK_EQ_INT(2, count_char("abca", 'a'), "two"); }
'''),
], "c"),
Family("safe_div", "safediv.cpp", '''#include <stdexcept>

// a / b rounded towards zero. Throws std::invalid_argument when b is 0.
int safe_div(int a, int b) {
    if (b == 0) throw std::invalid_argument("b must not be 0");
    return a / b;
}
''', ("return a / b;", "return a / b + (a % b != 0);"), '''
TEST(t1) { CHECK_EQ_INT(3, safe_div(7, 2), "t1"); }
''', [
V('''
TEST(test_exact) { CHECK_EQ_INT(4, safe_div(8, 2), "exact"); }
'''),
N("wrong_arguments", '''
TEST(test_one_argument) { CHECK_EQ_INT(8, safe_div(8), "default divisor"); }
'''),
X('''
TEST(test_rounds_down) { CHECK_EQ_INT(3, safe_div(7, 2), "rounds towards zero"); }
'''),
], "cpp"),
]

FAMILIES = PYTHON + OTHER
