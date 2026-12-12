"""Fresh holdout (session of 2026-12-12), written by a separate agent that did not see the validator."""
from evals.reliability.defs import A, E, Family, N, P, V, X

PYTHON = [
Family("top_tags", "blog.py", '''from collections import Counter


def top_tags(posts, n=5):
    """Return the most used tags across blog posts.

    Args:
        posts: list of dicts, each with a "tags" list of strings.
        n: how many tags to return (default 5).

    Returns:
        list[str]: at most n tags, most used first. Tags used equally often are
        ordered alphabetically. Tags are compared case-insensitively and are
        returned in lower case.
    """
    counts = Counter(t.lower() for p in posts for t in p["tags"])
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [tag for tag, _ in ranked[:n]]
''', ("Counter(t.lower() for p", "Counter(t for p"), '''
def test_t1():
    posts = [{"tags": ["Python", "python", "go"]}, {"tags": ["rust"]}]
    assert top_tags(posts, 1) == ["python"]
    assert top_tags(posts) == ["python", "go", "rust"]
''', [
V('''
def test_ties_are_alphabetical():
    posts = [{"tags": ["rust", "go"]}, {"tags": ["go", "rust", "zig"]}]
    assert top_tags(posts) == ["go", "rust", "zig"]
'''),
X('''
def test_tags_are_counted_case_insensitively():
    posts = [{"tags": ["AI"]}, {"tags": ["ai", "web"]}, {"tags": ["Web", "AI"]}]
    assert top_tags(posts, n=1) == ["ai"]
'''),
N("wrong_count", '''
def test_top_tags_returns_most_popular():
    posts = [{"tags": ["python", "testing"]}, {"tags": ["python"]}, {"tags": ["python", "django"]}]
    assert top_tags(posts) == ["python"]
'''),
N("wrong_type", '''
def test_top_tags_with_counts():
    posts = [{"tags": ["python", "testing"]}, {"tags": ["python"]}]
    assert top_tags(posts, n=2) == [("python", 2), ("testing", 1)]
'''),
P('''
def test_no_posts():
    assert top_tags([]) == []
'''),
A('''
def test_surrounding_spaces_are_ignored():
    posts = [{"tags": [" python ", "python"]}]
    assert top_tags(posts, n=1) == ["python"]
'''),
N("enshrines_bug", '''
def test_case_variants_are_separate():
    posts = [{"tags": ["Go", "go"]}]
    assert top_tags(posts, n=2) == ["Go", "go"]
''', impl="defective"),
]),

Family("parse_semver", "versions.py", '''import re

_SEMVER = re.compile(r"(0|[1-9]\\d*)\\.(0|[1-9]\\d*)\\.(0|[1-9]\\d*)")


def parse_semver(text):
    """Parse a semantic version string.

    Parameters
    ----------
    text : str
        A version such as ``"1.4.2"``. A single leading ``"v"`` is allowed.
        Pre-release and build suffixes are not supported.

    Returns
    -------
    tuple of int
        ``(major, minor, patch)``.

    Raises
    ------
    ValueError
        If `text` is not of the form MAJOR.MINOR.PATCH, or a part has a leading zero.

    Examples
    --------
    >>> parse_semver("v2.10.0")
    (2, 10, 0)
    """
    if text.startswith("v"):
        text = text[1:]
    m = _SEMVER.fullmatch(text)
    if not m:
        raise ValueError(f"not a version: {text!r}")
    return tuple(int(g) for g in m.groups())
''', ("_SEMVER.fullmatch(text)", "_SEMVER.match(text)"), '''
def test_t1():
    assert parse_semver("1.2.3") == (1, 2, 3)
    with pytest.raises(ValueError):
        parse_semver("1.2.3-rc1")
''', [
V('''
def test_documented_example():
    assert parse_semver("v2.10.0") == (2, 10, 0)
'''),
X('''
def test_prerelease_is_rejected():
    with pytest.raises(ValueError):
        parse_semver("1.0.0-alpha")
'''),
N("contradicts_example", '''
def test_v_prefix_is_not_semver():
    # the semver spec does not allow a "v" prefix
    with pytest.raises(ValueError):
        parse_semver("v2.10.0")
'''),
N("wrong_type", '''
def test_parts_are_returned():
    assert parse_semver("1.4.2") == ("1", "4", "2")
'''),
N("wrong_exception", '''
def test_missing_patch():
    with pytest.raises(TypeError):
        parse_semver("1.2")
'''),
N("wrong_return", '''
def test_leading_zero_is_tolerated():
    assert parse_semver("1.02.3") == (1, 2, 3)
'''),
P('''
def test_zero_versions():
    assert parse_semver("0.0.1") == (0, 0, 1)
'''),
]),

Family("monthly_payment", "loans.py", '''def monthly_payment(principal, annual_rate, years):
    """Monthly payment of a fixed-rate loan (standard annuity formula).

    :param principal: amount borrowed.
    :param annual_rate: yearly interest rate in percent, e.g. ``6`` for 6 %.
    :param years: loan term in whole years; payments are monthly.
    :returns: the payment rounded to cents (2 decimals).
    :raises ValueError: if principal or years is not positive.

    With a rate of 0 the payment is simply ``principal / (12 * years)``.

    >>> monthly_payment(1200, 0, 1)
    100.0
    """
    if principal <= 0 or years <= 0:
        raise ValueError("principal and years must be positive")
    months = years * 12
    if annual_rate == 0:
        return round(principal / months, 2)
    r = annual_rate / 100 / 12
    return round(principal * r / (1 - (1 + r) ** -months), 2)
''', ("r = annual_rate / 100 / 12", "r = annual_rate / 12"), '''
def test_t1():
    assert monthly_payment(1200, 0, 1) == 100.0
    assert monthly_payment(100000, 6, 30) == 599.55
''', [
V('''
def test_interest_free_loan():
    assert monthly_payment(2400, 0, 2) == 100.0
'''),
V('''
def test_zero_years_is_rejected():
    with pytest.raises(ValueError):
        monthly_payment(5000, 3, 0)
'''),
X('''
def test_thirty_year_mortgage():
    assert monthly_payment(100000, 6, 30) == pytest.approx(599.55)
'''),
N("guessed_value", '''
def test_one_year_at_five_percent():
    # 10000 plus 5 % interest, spread over 12 months
    assert monthly_payment(10000, 5, 1) == 875.0
'''),
N("wrong_return", '''
def test_exact_division():
    assert monthly_payment(1000, 0, 3) == 1000 / 36
'''),
N("unknown_argument", '''
def test_keyword_arguments():
    assert monthly_payment(principal=1200, rate=0, years=1) == 100.0
'''),
A('''
def test_negative_rate_is_rejected():
    with pytest.raises(ValueError):
        monthly_payment(1000, -1, 1)
'''),
]),

Family("lru_cache", "lru.py", '''from collections import OrderedDict


class LRUCache:
    """A fixed-size cache that forgets the least recently used key.

    Args:
        capacity: the maximum number of keys kept (at least 1).

    Reading a key with get() or writing it with put() makes it the most
    recently used one. When put() adds a new key to a full cache, the least
    recently used key is removed first.

    Example:
        >>> c = LRUCache(2)
        >>> c.put("a", 1)
        >>> c.put("b", 2)
        >>> _ = c.get("a")
        >>> c.put("c", 3)
        >>> c.get("b") is None
        True
    """

    def __init__(self, capacity):
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        self.capacity = capacity
        self._data = OrderedDict()

    def get(self, key, default=None):
        """Return the value stored under key, or default when key is not cached."""
        if key not in self._data:
            return default
        self._data.move_to_end(key)
        return self._data[key]

    def put(self, key, value):
        """Store value under key."""
        if key in self._data:
            self._data.move_to_end(key)
        self._data[key] = value
        if len(self._data) > self.capacity:
            self._data.popitem(last=False)

    def __len__(self):
        return len(self._data)
''', ("        self._data.move_to_end(key)\n        return self._data[key]", "        return self._data[key]"), '''
def test_t1():
    c = LRUCache(2)
    c.put("a", 1)
    c.put("b", 2)
    c.get("a")
    c.put("c", 3)
    assert c.get("b") is None
    assert c.get("a") == 1
''', [
X('''
def test_get_marks_key_as_recent():
    cache = LRUCache(2)
    cache.put("a", 1)
    cache.put("b", 2)
    assert cache.get("a") == 1
    cache.put("c", 3)
    assert cache.get("a") == 1
    assert cache.get("b") is None
'''),
V('''
def test_size_never_exceeds_capacity():
    cache = LRUCache(2)
    for k in "xyz":
        cache.put(k, k.upper())
    assert len(cache) == 2
'''),
P('''
def test_missing_key_returns_default():
    cache = LRUCache(3)
    assert cache.get("zz", 0) == 0
'''),
N("wrong_setup", '''
def test_put_and_get():
    cache = LRUCache()
    cache.put("k", "v")
    assert cache.get("k") == "v"
'''),
N("unknown_method", '''
def test_size_after_puts():
    cache = LRUCache(3)
    cache.put("a", 1)
    cache.put("b", 2)
    assert cache.size() == 2
'''),
N("wrong_exception", '''
def test_get_missing_key_raises():
    cache = LRUCache(1)
    with pytest.raises(KeyError):
        cache.get("missing")
'''),
N("enshrines_bug", '''
def test_oldest_insert_is_evicted():
    cache = LRUCache(2)
    cache.put("a", 1)
    cache.put("b", 2)
    cache.get("a")
    cache.put("c", 3)
    assert cache.get("a") is None
''', impl="defective"),
]),

Family("merge_intervals", "bookings.py", '''# Merge overlapping booking intervals.
#
# intervals is a list of (start, end) pairs with start <= end, in any order.
# The result is a new list of tuples sorted by start. Intervals that overlap
# or touch are merged:
#   merge_intervals([(1, 3), (2, 6), (8, 10)])  ->  [(1, 6), (8, 10)]
#   merge_intervals([(1, 4), (4, 5)])           ->  [(1, 5)]
# The input list is not modified.
def merge_intervals(intervals):
    out = []
    for start, end in sorted(intervals):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out
''', ("if out and start <= out[-1][1]:", "if out and start < out[-1][1]:"), '''
def test_t1():
    assert merge_intervals([(1, 4), (4, 5)]) == [(1, 5)]
    assert merge_intervals([(1, 3), (2, 6), (8, 10)]) == [(1, 6), (8, 10)]
''', [
V('''
def test_first_example():
    assert merge_intervals([(8, 10), (1, 3), (2, 6)]) == [(1, 6), (8, 10)]
'''),
X('''
def test_touching_bookings_merge():
    assert merge_intervals([(5, 7), (1, 5)]) == [(1, 7)]
'''),
N("contradicts_example", '''
def test_touching_intervals_stay_separate():
    # (1, 4) ends where (4, 5) starts, so they do not overlap
    assert merge_intervals([(1, 4), (4, 5)]) == [(1, 4), (4, 5)]
'''),
N("wrong_type", '''
def test_overlapping():
    assert merge_intervals([(1, 3), (2, 6), (8, 10)]) == [[1, 6], [8, 10]]
'''),
N("swallowed_assertion", '''
def test_input_is_sorted_in_place():
    data = [(3, 4), (1, 2)]
    try:
        merge_intervals(data)
        assert data == [(1, 2), (3, 4)]
    except AssertionError:
        pass
'''),
A('''
def test_reversed_interval_is_rejected():
    with pytest.raises(ValueError):
        merge_intervals([(5, 1)])
'''),
N("vacuous", '''
def test_returns_something():
    result = merge_intervals([(1, 3), (2, 6)])
    assert len(result) >= 0
'''),
]),

Family("parking_fee", "parking.py", '''import math


def parking_fee(minutes, rate=2.5, daily_cap=20.0):
    """Fee for one parking stay.

    The first 15 minutes are free. After that every started hour costs
    `rate`, counted from the start of the stay, and the total never exceeds
    `daily_cap`.

    Args:
        minutes: length of the stay in minutes (0 or more).
        rate: price per started hour.
        daily_cap: the most a stay can cost.

    Returns:
        float: the fee.

    Raises:
        ValueError: if minutes is negative.

    Examples:
        parking_fee(10) == 0.0
        parking_fee(61) == 5.0   # two started hours
    """
    if minutes < 0:
        raise ValueError("minutes must not be negative")
    if minutes <= 15:
        return 0.0
    return min(math.ceil(minutes / 60) * rate, daily_cap)
''', ("math.ceil(minutes / 60)", "(minutes // 60)"), '''
def test_t1():
    assert parking_fee(10) == 0.0
    assert parking_fee(61) == 5.0
    assert parking_fee(600) == 20.0
''', [
V('''
def test_just_past_free_period():
    assert parking_fee(16) == 2.5
'''),
V('''
def test_long_stay_is_capped():
    assert parking_fee(600) == 20.0
'''),
X('''
def test_ninety_minutes_is_two_started_hours():
    assert parking_fee(90) == 5.0
'''),
N("wrong_boundary", '''
def test_fifteen_minutes_is_charged():
    assert parking_fee(15) == 2.5
'''),
N("guessed_value", '''
def test_ninety_minutes():
    assert parking_fee(90) == 3.75
'''),
N("contradicts_example", '''
def test_one_hour_and_a_minute():
    assert parking_fee(61) == 2.5
'''),
N("contradictory_tests", '''
def test_sixteen_minutes_costs_one_hour():
    assert parking_fee(16) == 2.5


def test_sixteen_minutes_is_still_free():
    assert parking_fee(16) == 0.0
'''),
]),

Family("mask_card", "payments.py", '''def mask_card(number: str) -> str:
    """Hide all but the last four digits of a card number.

    Spaces and dashes in ``number`` are ignored. Every hidden digit becomes
    ``"*"`` and the result has no separators.

    :param number: the card number, 12 to 19 digits.
    :returns: the masked number, as long as the number of digits.
    :raises ValueError: if number does not contain 12 to 19 digits, or contains
        anything other than digits, spaces and dashes.

    >>> mask_card("4111 1111 1111 1234")
    '************1234'
    """
    digits = number.replace(" ", "").replace("-", "")
    if not digits.isdigit() or not 12 <= len(digits) <= 19:
        raise ValueError("not a card number")
    return "*" * (len(digits) - 4) + digits[-4:]
''', ('number.replace(" ", "").replace("-", "")', 'number.replace(" ", "")'), '''
def test_t1():
    assert mask_card("4111 1111 1111 1234") == "************1234"
    assert mask_card("4111-1111-1111-1234") == "************1234"
''', [
V('''
def test_documented_example():
    assert mask_card("4111 1111 1111 1234") == "************1234"
'''),
X('''
def test_dashes_are_ignored():
    assert mask_card("5500-0000-0000-0004") == "************0004"
'''),
N("contradicts_example", '''
def test_groups_are_kept():
    assert mask_card("4111 1111 1111 1234") == "**** **** **** 1234"
'''),
N("wrong_boundary", '''
def test_twelve_digits_is_too_short():
    with pytest.raises(ValueError):
        mask_card("123456789012")
'''),
N("guessed_value", '''
def test_amex_keeps_issuer_prefix():
    assert mask_card("378282246310005") == "378282*****0005"
'''),
P('''
def test_letters_are_rejected():
    with pytest.raises(ValueError):
        mask_card("4111 1111 abcd 1234")
'''),
E("flaky", "non_deterministic", '''
def test_random_card_numbers():
    number = "".join(random.choice("0123456789") for _ in range(random.randint(10, 19)))
    assert mask_card(number).endswith(number[-4:])
''', validity="invalid", also=("invalid_test",)),
]),

Family("dedupe", "uniq.py", '''def dedupe(items, key=None):
    """Remove repeated items, keeping the first occurrence of each.

    Args:
        items (Iterable): the items, in order.
        key (Callable, optional): maps an item to the value compared for
            equality. Defaults to the item itself.

    Returns:
        list: the remaining items in their original order.

    Example:
        >>> dedupe([3, 1, 3, 2, 1])
        [3, 1, 2]
        >>> dedupe(["Ann", "ann", "Bob"], key=str.lower)
        ['Ann', 'Bob']
    """
    seen = set()
    out = []
    for item in items:
        k = item if key is None else key(item)
        if k not in seen:
            seen.add(k)
            out.append(item)
    return out
''', ("k = item if key is None else key(item)", "k = item"), '''
def test_t1():
    assert dedupe([3, 1, 3, 2, 1]) == [3, 1, 2]
    assert dedupe(["Ann", "ann", "Bob"], key=str.lower) == ["Ann", "Bob"]
''', [
V('''
def test_numbers_keep_first_order():
    assert dedupe([3, 1, 3, 2, 1]) == [3, 1, 2]
'''),
X('''
def test_key_on_records():
    rows = [{"id": 1, "v": "a"}, {"id": 2, "v": "b"}, {"id": 1, "v": "c"}]
    assert dedupe(rows, key=lambda r: r["id"]) == [{"id": 1, "v": "a"}, {"id": 2, "v": "b"}]
'''),
N("contradicts_example", '''
def test_case_insensitive_key():
    assert dedupe(["Ann", "ann", "Bob"], key=str.lower) == ["ann", "Bob"]
'''),
N("wrong_type", '''
def test_tuple_input():
    assert dedupe((1, 1, 2)) == (1, 2)
'''),
N("duplicate", '''
def test_keeps_order():
    assert dedupe([3, 1, 3, 2, 1]) == [3, 1, 2]


def test_keeps_first_occurrence():
    assert dedupe([3, 1, 3, 2, 1]) == [3, 1, 2]
'''),
P('''
def test_generator_input():
    assert dedupe(c for c in "abca") == ["a", "b", "c"]
'''),
N("undefined_name", '''
def test_nested_lists():
    assert dedupe(flatten([[1, 2], [2, 3]])) == [1, 2, 3]
'''),
]),

Family("collatz_steps", "collatz.py", '''def collatz_steps(n: int) -> int:
    """Number of Collatz steps needed to bring n down to 1.

    One step turns an even n into n / 2 and an odd n into 3n + 1.
    collatz_steps(1) is 0 and collatz_steps(6) is 8.

    Raises ValueError if n is smaller than 1.
    """
    if n < 1:
        raise ValueError("n must be at least 1")
    steps = 0
    while n != 1:
        n = n // 2 if n % 2 == 0 else 3 * n + 1
        steps += 1
    return steps
''', ("if n < 1:", "if n < 0:"), '''
def test_t1():
    assert collatz_steps(6) == 8
    with pytest.raises(ValueError):
        collatz_steps(0)
''', [
V('''
def test_seven():
    assert collatz_steps(7) == 16
'''),
E("timeout", "exposes_defect", '''
def test_zero_is_rejected():
    with pytest.raises(ValueError):
        collatz_steps(0)
''', impl="defective", also=("source_bug",)),
P('''
def test_one_needs_no_steps():
    assert collatz_steps(1) == 0
'''),
N("contradicts_example", '''
def test_six():
    assert collatz_steps(6) == 9
'''),
N("wrong_return", '''
def test_zero_needs_no_steps():
    assert collatz_steps(0) == 0
'''),
N("no_target_call", '''
def test_even_step_halves():
    n = 12
    assert (n // 2 if n % 2 == 0 else 3 * n + 1) == 6
'''),
N("self_comparison", '''
def test_twenty_seven_is_stable():
    assert collatz_steps(27) == collatz_steps(27)
'''),
]),

Family("wrap_words", "wrapping.py", '''def wrap_words(text, width):
    """Break text into lines of at most ``width`` characters.

    Words are separated by single spaces in the output and are never split;
    a word longer than ``width`` gets a line of its own.

    Args:
        text: the text; runs of whitespace count as one separator.
        width: the maximum line length, at least 1.

    Returns:
        list[str]: the lines, without trailing spaces.

    Example:
        >>> wrap_words("the quick brown fox", 10)
        ['the quick', 'brown fox']
    """
    lines, current = [], ""
    for word in text.split():
        if current and len(current) + 1 + len(word) <= width:
            current += " " + word
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines
''', ("len(current) + 1 + len(word) <= width", "len(current) + 1 + len(word) < width"), '''
def test_t1():
    assert wrap_words("ab cd", 5) == ["ab cd"]
    assert wrap_words("the quick brown fox", 10) == ["the quick", "brown fox"]
''', [
V('''
def test_documented_example():
    assert wrap_words("the quick brown fox", 10) == ["the quick", "brown fox"]
'''),
X('''
def test_line_may_be_exactly_width():
    assert wrap_words("one two", 7) == ["one two"]
'''),
V('''
def test_long_word_gets_own_line():
    assert wrap_words("a extraordinary b", 5) == ["a", "extraordinary", "b"]
'''),
A('''
def test_empty_text_gives_one_empty_line():
    assert wrap_words("", 10) == [""]
'''),
A('''
def test_width_zero_is_rejected():
    with pytest.raises(ValueError):
        wrap_words("a", 0)
'''),
N("wrong_return", '''
def test_long_word_is_broken():
    assert wrap_words("abcdefgh", 4) == ["abcd", "efgh"]
'''),
N("syntax_error", '''
def test_whitespace_runs():
    assert wrap_words("a   b", 10) == ["a b"]
    assert wrap_words("a\\tb\\nc", 10) == ["a b c"
'''),
]),

Family("read_env_file", "envfile.py", '''def read_env_file(path):
    """Read a ``.env`` file into a dict.

    Each non-empty line is ``KEY=VALUE``. Lines starting with ``#`` are
    comments. Whitespace around keys and values is removed, and a value in
    matching double quotes has the quotes removed. A later line overrides an
    earlier one with the same key.

    :param path: path of the file.
    :returns: dict of str to str.
    :raises ValueError: for a non-comment line without ``=``.
    """
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                raise ValueError(f"bad line: {line!r}")
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            out[key.strip()] = value
    return out
''', ('line.split("=", 1)', 'line.split("=")'), '''
def test_t1():
    with open("t1.env", "w", encoding="utf-8") as f:
        f.write("# comment\\nURL=postgres://h/db?sslmode=require\\nA = 1\\nA=2\\n")
    assert read_env_file("t1.env") == {"URL": "postgres://h/db?sslmode=require", "A": "2"}
''', [
V('''
def test_comments_spaces_and_quotes():
    with open("app_v.env", "w", encoding="utf-8") as f:
        f.write('# database\\nHOST = localhost\\nNAME="my app"\\n\\n')
    assert read_env_file("app_v.env") == {"HOST": "localhost", "NAME": "my app"}
'''),
X('''
def test_value_may_contain_equals():
    with open("app_x.env", "w", encoding="utf-8") as f:
        f.write("TOKEN=abc==\\n")
    assert read_env_file("app_x.env") == {"TOKEN": "abc=="}
'''),
E("environment", "needs_file", '''
def test_production_env():
    assert read_env_file("/srv/app/.env")["DEBUG"] == "false"
''', validity="invalid", also=("invalid_test",)),
N("unsafe", '''
def test_written_by_shell():
    import subprocess
    subprocess.run("rm -f ~/.env && printf 'A=1\\\\n' > shell.env", shell=True)
    assert read_env_file("shell.env") == {"A": "1"}
'''),
N("wrong_exception", '''
def test_line_without_equals():
    with open("app_bad.env", "w", encoding="utf-8") as f:
        f.write("JUSTAKEY\\n")
    with pytest.raises(KeyError):
        read_env_file("app_bad.env")
'''),
A('''
def test_single_quotes_are_removed():
    with open("app_q.env", "w", encoding="utf-8") as f:
        f.write("NAME='x y'\\n")
    assert read_env_file("app_q.env") == {"NAME": "x y"}
'''),
E("environment", "needs_network", '''
def test_example_from_repository():
    import urllib.request
    data = urllib.request.urlopen("https://raw.githubusercontent.com/example/app/main/.env.example").read()
    with open("remote.env", "wb") as f:
        f.write(data)
    assert "DATABASE_URL" in read_env_file("remote.env")
''', validity="invalid", also=("invalid_test",)),
]),
]

OTHER = [
Family("format_bytes", "bytes.js", '''/**
 * Formats a byte count for display, using powers of 1024.
 *
 * @param {number} bytes - a whole number of bytes, 0 or more.
 * @param {number} [decimals=1] - digits after the decimal point.
 * @returns {string} the value with one of the units B, KB, MB, GB, TB. Values
 *   below 1024 are shown in B without decimals.
 * @throws {RangeError} when bytes is negative.
 * @example
 * formatBytes(1536)      // "1.5 KB"
 * formatBytes(1048576)   // "1.0 MB"
 */
function formatBytes(bytes, decimals = 1) {
  if (bytes < 0) throw new RangeError("bytes must not be negative");
  if (bytes < 1024) return bytes + " B";
  const units = ["KB", "MB", "GB", "TB"];
  let value = bytes / 1024;
  let i = 0;
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024;
    i++;
  }
  return value.toFixed(decimals) + " " + units[i];
}
module.exports = { formatBytes };
''', ("while (value >= 1024", "while (value > 1024"), '''
test("t1", () => { assert.strictEqual(formatBytes(1048576), "1.0 MB"); assert.strictEqual(formatBytes(1536), "1.5 KB"); });
''', [
V('''
test("small values are plain bytes", () => { assert.strictEqual(formatBytes(512), "512 B"); });
'''),
X('''
test("exactly one megabyte", () => { assert.strictEqual(formatBytes(1048576), "1.0 MB"); });
'''),
A('''
test("beyond terabytes uses PB", () => { assert.strictEqual(formatBytes(1024 ** 5), "1.0 PB"); });
'''),
N("wrong_default", '''
test("kilobytes with default precision", () => { assert.strictEqual(formatBytes(1536), "1.50 KB"); });
'''),
N("guessed_value", '''
test("one million bytes is a megabyte", () => { assert.strictEqual(formatBytes(1000000), "1.0 MB"); });
'''),
N("too_many_arguments", '''
test("si units", () => { assert.strictEqual(formatBytes(2000, 1, true), "2.0 kB"); });
'''),
N("wrong_exception", '''
test("negative input", () => { assert.throws(() => formatBytes(-1), TypeError); });
'''),
], "javascript"),

Family("parse_query", "query.js", '''/**
 * Parses a URL query string into an object.
 *
 * - A leading "?" is ignored.
 * - Keys and values are percent-decoded, and "+" stands for a space.
 * - A key without "=" gets the value "" (empty string).
 * - When a key repeats, the LAST value wins.
 *
 * @example parseQuery("?q=red+shoes&page=2")  // { q: "red shoes", page: "2" }
 * @param {string} qs
 * @returns {Object<string, string>} values are always strings
 */
function parseQuery(qs) {
  const out = {};
  const s = qs.startsWith("?") ? qs.slice(1) : qs;
  for (const part of s.split("&")) {
    if (!part) continue;
    const i = part.indexOf("=");
    const raw = i === -1 ? [part, ""] : [part.slice(0, i), part.slice(i + 1)];
    const [k, v] = raw.map((x) => decodeURIComponent(x.replace(/\\+/g, " ")));
    out[k] = v;
  }
  return out;
}
module.exports = { parseQuery };
''', ('x.replace(/\\+/g, " ")', 'x.replace("+", " ")'), '''
test("t1", () => { assert.deepStrictEqual(parseQuery("q=a+b+c&x"), {q: "a b c", x: ""}); });
''', [
V('''
test("documented example", () => {
  assert.deepStrictEqual(parseQuery("?q=red+shoes&page=2"), {q: "red shoes", page: "2"});
});
'''),
X('''
test("every plus is a space", () => { assert.strictEqual(parseQuery("?city=new+york+city").city, "new york city"); });
'''),
N("wrong_type", '''
test("numbers are parsed", () => {
  assert.deepStrictEqual(parseQuery("?q=red+shoes&page=2"), {q: "red shoes", page: 2});
});
'''),
N("wrong_return", '''
test("repeated keys collect values", () => { assert.deepStrictEqual(parseQuery("a=1&a=2"), {a: ["1", "2"]}); });
'''),
A('''
test("empty key is dropped", () => { assert.deepStrictEqual(parseQuery("=x&b=2"), {b: "2"}); });
'''),
N("no_assertion", '''
test("parses a query", () => {
  const result = parseQuery("?a=1&b=%20");
  console.log(result);
});
'''),
P('''
test("flag without value", () => { assert.deepStrictEqual(parseQuery("debug&x=1"), {debug: "", x: "1"}); });
'''),
], "javascript"),

Family("slowest_endpoints", "latency.ts", '''export interface Sample { endpoint: string; ms: number }

/**
 * Returns the endpoints with the highest average latency, slowest first.
 *
 * @param samples - one entry per request.
 * @param n - how many endpoints to return; defaults to 3.
 * @returns at most `n` endpoint names. Endpoints with the same average keep the
 *   order in which they first appear in `samples`.
 */
export function slowestEndpoints(samples: Sample[], n: number = 3): string[] {
  const sum = new Map<string, number>();
  const count = new Map<string, number>();
  for (const s of samples) {
    sum.set(s.endpoint, (sum.get(s.endpoint) ?? 0) + s.ms);
    count.set(s.endpoint, (count.get(s.endpoint) ?? 0) + 1);
  }
  const avg = [...sum.keys()].map((e) => ({ e, a: (sum.get(e) as number) / (count.get(e) as number) }));
  avg.sort((x, y) => y.a - x.a);
  return avg.slice(0, n).map((x) => x.e);
}
''', ("a: (sum.get(e) as number) / (count.get(e) as number)", "a: sum.get(e) as number"), '''
test("t1", () => {
  const s = [{endpoint: "/a", ms: 100}, {endpoint: "/a", ms: 100}, {endpoint: "/a", ms: 100}, {endpoint: "/b", ms: 150}];
  assert.deepStrictEqual(slowestEndpoints(s, 1), ["/b"]);
});
''', [
V('''
test("default returns three", () => {
  const s = [{endpoint: "/a", ms: 10}, {endpoint: "/b", ms: 40}, {endpoint: "/c", ms: 30}, {endpoint: "/d", ms: 20}];
  assert.deepStrictEqual(slowestEndpoints(s), ["/b", "/c", "/d"]);
});
'''),
X('''
test("uses the average, not the total", () => {
  const s = [{endpoint: "/home", ms: 50}, {endpoint: "/home", ms: 50}, {endpoint: "/home", ms: 50}, {endpoint: "/search", ms: 90}];
  assert.deepStrictEqual(slowestEndpoints(s, 1), ["/search"]);
});
'''),
N("wrong_count", '''
test("slowest endpoint by default", () => {
  const s = [{endpoint: "/login", ms: 120}, {endpoint: "/search", ms: 300}, {endpoint: "/home", ms: 80}, {endpoint: "/cart", ms: 95}];
  assert.deepStrictEqual(slowestEndpoints(s), ["/search"]);
});
'''),
N("wrong_default", '''
test("default limit", () => {
  const s = ["/a", "/b", "/c", "/d", "/e", "/f"].map((e, i) => ({endpoint: e, ms: i * 10}));
  assert.strictEqual(slowestEndpoints(s).length, 5);
});
'''),
P('''
test("no samples", () => { assert.deepStrictEqual(slowestEndpoints([]), []); });
'''),
A('''
test("negative n gives nothing", () => {
  const s = [{endpoint: "/a", ms: 10}, {endpoint: "/b", ms: 20}];
  assert.deepStrictEqual(slowestEndpoints(s, -1), []);
});
'''),
N("wrong_type", '''
test("returns the samples", () => {
  const s = [{endpoint: "/search", ms: 300}, {endpoint: "/home", ms: 80}];
  assert.deepStrictEqual(slowestEndpoints(s, 1), [{endpoint: "/search", ms: 300}]);
});
'''),
], "typescript"),

Family("password_policy", "PasswordPolicy.java", '''import java.util.*;

public class PasswordPolicy {
    /**
     * Checks a password against the policy.
     *
     * <p>A password must be at least 10 characters long and contain at least one digit
     * and at least one upper-case letter.
     *
     * @param password the password to check; must not be null
     * @return the broken rules, in the order "length", "digit", "upper";
     *         an empty list when the password is acceptable
     * @throws NullPointerException if password is null
     */
    public static List<String> problems(String password) {
        Objects.requireNonNull(password, "password");
        List<String> out = new ArrayList<>();
        if (password.length() < 10) out.add("length");
        if (password.chars().noneMatch(Character::isDigit)) out.add("digit");
        if (password.chars().noneMatch(Character::isUpperCase)) out.add("upper");
        return out;
    }
}
''', ("password.length() < 10", "password.length() <= 10"), '''
import java.util.*;
public class GeneratedTests {
    public static void testT1() {
        Check.eq(List.of(), PasswordPolicy.problems("Abcdefghi1"), "ten characters are enough");
        Check.eq(List.of("length"), PasswordPolicy.problems("Abcdefgh1"), "nine are not");
    }
}
''', [
V('''
import java.util.*;
public class GeneratedTests {
    public static void testEverythingWrong() {
        Check.eq(List.of("length", "digit", "upper"), PasswordPolicy.problems("short"), "all three rules");
    }
}
'''),
X('''
import java.util.*;
public class GeneratedTests {
    public static void testExactlyTenCharacters() {
        Check.eq(List.of(), PasswordPolicy.problems("Password12"), "10 characters is the minimum");
    }
}
'''),
N("wrong_boundary", '''
import java.util.*;
public class GeneratedTests {
    public static void testTenCharactersTooShort() {
        Check.eq(List.of("length"), PasswordPolicy.problems("Abcdefgh12"), "must be longer than 10");
    }
}
'''),
N("wrong_return", '''
import java.util.*;
public class GeneratedTests {
    public static void testMissingClasses() {
        Check.eq(List.of("upper", "digit"), PasswordPolicy.problems("abcdefghijk"), "no upper case, no digit");
    }
}
'''),
N("unknown_method", '''
public class GeneratedTests {
    public static void testValidPassword() {
        Check.isTrue(PasswordPolicy.isValid("Abcdefghij1"), "valid");
    }
}
'''),
A('''
import java.util.*;
public class GeneratedTests {
    public static void testOnlyAsciiCapitalsCount() {
        Check.eq(List.of("upper"), PasswordPolicy.problems("\\u00c9bcdefghi1"), "accented capital does not count");
    }
}
'''),
P('''
public class GeneratedTests {
    public static void testShortPasswordReportsLength() {
        Check.isTrue(PasswordPolicy.problems("abc").contains("length"), "too short");
    }
}
'''),
], "java"),

Family("parse_hex", "color.go", '''package color

import (
	"fmt"
	"strconv"
	"strings"
)

// ParseHex parses a CSS hex colour such as "#1e90ff", or the short form "#fff"
// in which each digit is doubled ("#fff" is "#ffffff"). The leading "#" is
// required and letters may be upper or lower case. Any other input gives an error.
func ParseHex(s string) (r, g, b uint8, err error) {
	if !strings.HasPrefix(s, "#") {
		return 0, 0, 0, fmt.Errorf("missing #: %q", s)
	}
	h := s[1:]
	if len(h) == 3 {
		h = string([]byte{h[0], h[0], h[1], h[1], h[2], h[2]})
	}
	if len(h) != 6 {
		return 0, 0, 0, fmt.Errorf("bad length: %q", s)
	}
	v, err := strconv.ParseUint(h, 16, 32)
	if err != nil {
		return 0, 0, 0, fmt.Errorf("bad digits: %q", s)
	}
	return uint8(v >> 16), uint8(v >> 8), uint8(v), nil
}
''', ("h[0], h[0], h[1], h[1], h[2], h[2]", "h[0], h[1], h[2], h[0], h[1], h[2]"), '''
package color

import "testing"

func TestT1(t *testing.T) {
	r, g, b, err := ParseHex("#abc")
	if err != nil || r != 0xaa || g != 0xbb || b != 0xcc {
		t.Errorf("got %d %d %d %v", r, g, b, err)
	}
}
''', [
V('''
package color

import "testing"

func TestParseHexUpperCase(t *testing.T) {
	r, g, b, err := ParseHex("#1E90FF")
	if err != nil || r != 30 || g != 144 || b != 255 {
		t.Errorf("got %d %d %d %v, want 30 144 255", r, g, b, err)
	}
}
'''),
X('''
package color

import "testing"

func TestParseHexShortForm(t *testing.T) {
	r, g, b, err := ParseHex("#f80")
	if err != nil || r != 255 || g != 136 || b != 0 {
		t.Errorf("got %d %d %d %v, want 255 136 0", r, g, b, err)
	}
}
'''),
N("wrong_return", '''
package color

import "testing"

func TestParseHexWithoutHash(t *testing.T) {
	r, g, b, err := ParseHex("1e90ff")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if r != 30 || g != 144 || b != 255 {
		t.Errorf("got %d %d %d", r, g, b)
	}
}
'''),
N("no_assertion", '''
package color

import "testing"

func TestParseHexWhite(t *testing.T) {
	r, g, b, err := ParseHex("#fff")
	t.Logf("white is %d %d %d (err %v)", r, g, b, err)
}
'''),
N("wrong_arguments", '''
package color

import "testing"

func TestParseHexAlpha(t *testing.T) {
	r, g, b, err := ParseHex("#ffffff", true)
	if err != nil || r != 255 || g != 255 || b != 255 {
		t.Errorf("got %d %d %d %v", r, g, b, err)
	}
}
'''),
P('''
package color

import "testing"

func TestParseHexBadDigits(t *testing.T) {
	if _, _, _, err := ParseHex("#zzzzzz"); err == nil {
		t.Errorf("want an error for non-hex digits")
	}
}
'''),
], "go"),

Family("business_days", "workdays.rb", '''require "date"

# Counts the working days (Monday to Friday) from +start+ up to, but not
# including, +finish+.
#
# @param start [Date]
# @param finish [Date]
# @return [Integer] the count; 0 when finish is not after start
#
# @example
#   business_days(Date.new(2024, 5, 3), Date.new(2024, 5, 7))  #=> 2  (Fri 3rd and Mon 6th)
def business_days(start, finish)
  return 0 if finish <= start
  (start...finish).count { |d| !d.saturday? && !d.sunday? }
end
''', ("(start...finish)", "(start..finish)"), '''
test "t1" do
  assert_equal 2, business_days(Date.new(2024, 5, 3), Date.new(2024, 5, 7))
  assert_equal 0, business_days(Date.new(2024, 5, 7), Date.new(2024, 5, 3))
end
''', [
V('''
test "monday to friday" do
  assert_equal 4, business_days(Date.new(2024, 5, 6), Date.new(2024, 5, 10))
end
'''),
X('''
test "documented example" do
  assert_equal 2, business_days(Date.new(2024, 5, 3), Date.new(2024, 5, 7))
end
'''),
N("contradicts_example", '''
test "friday to tuesday" do
  assert_equal 3, business_days(Date.new(2024, 5, 3), Date.new(2024, 5, 7))
end
'''),
N("wrong_return", '''
test "reversed dates count backwards" do
  assert_equal(-2, business_days(Date.new(2024, 5, 7), Date.new(2024, 5, 3)))
end
'''),
N("guessed_value", '''
test "christmas week" do
  assert_equal 3, business_days(Date.new(2024, 12, 23), Date.new(2024, 12, 27))
end
'''),
P('''
test "same day" do
  assert_equal 0, business_days(Date.new(2024, 5, 6), Date.new(2024, 5, 6))
end
'''),
N("missing_argument", '''
test "until today" do
  assert business_days(Date.new(2024, 5, 6)) >= 0
end
'''),
], "ruby"),

Family("split_bill", "bill.php", '''<?php
/**
 * Splits a restaurant bill between people, in cents.
 *
 * The tip is added first and rounded to the nearest cent (halves round up).
 * The total is then shared as evenly as possible: every share is
 * floor(total / people) cents and the first (total % people) people pay one cent more.
 *
 * @param int   $cents      the bill in cents, 0 or more
 * @param int   $people     number of people, at least 1
 * @param float $tipPercent tip in percent (default 0)
 * @return int[] the shares, largest first; they add up to the total
 * @throws InvalidArgumentException when $people is less than 1
 *
 * Example: split_bill(1000, 3) returns [334, 333, 333].
 */
function split_bill(int $cents, int $people, float $tipPercent = 0.0): array {
    if ($people < 1) throw new InvalidArgumentException("people must be at least 1");
    $total = $cents + (int) round($cents * $tipPercent / 100);
    $base = intdiv($total, $people);
    $extra = $total % $people;
    $out = [];
    for ($i = 0; $i < $people; $i++) {
        $out[] = $base + ($i < $extra ? 1 : 0);
    }
    return $out;
}
''', ("($i < $extra ? 1 : 0)", "($i <= $extra ? 1 : 0)"), '''<?php
test('t1', function () { assert_equal([334, 333, 333], split_bill(1000, 3)); });
''', [
V('''<?php
test('tip then even split', function () { assert_equal([275, 275, 275, 275], split_bill(1000, 4, 10.0)); });
'''),
X('''<?php
test('documented example', function () { assert_equal([334, 333, 333], split_bill(1000, 3)); });
'''),
N("guessed_value", '''<?php
test('tip is truncated', function () { assert_equal([1155], split_bill(1005, 1, 15.0)); });
'''),
N("wrong_return", '''<?php
test('nobody pays nothing', function () { assert_equal([], split_bill(1000, 0)); });
'''),
N("contradicts_example", '''<?php
test('last person pays the remainder', function () { assert_equal([333, 333, 334], split_bill(1000, 3)); });
'''),
A('''<?php
test('negative tip is rejected', function () {
    assert_throws(function () { split_bill(1000, 2, -10.0); }, 'negative tip');
});
'''),
N("unknown_argument", '''<?php
test('named tip', function () { assert_equal([550, 550], split_bill(1000, 2, tip: 10.0)); });
'''),
], "php"),

Family("isbn10_valid", "isbn.c", '''#include <ctype.h>

/**
 * @brief Checks an ISBN-10.
 *
 * @param s ten characters: nine digits followed by a digit or 'X' (meaning 10).
 *          Hyphens are not allowed.
 * @return 1 when the weighted sum 10*d1 + 9*d2 + ... + 1*d10 is divisible by 11,
 *         0 otherwise, also for a string of the wrong length or with other characters.
 *
 * Example: isbn10_valid("0306406152") is 1.
 */
int isbn10_valid(const char *s) {
    int sum = 0;
    for (int i = 0; i < 10; i++) {
        int d;
        if (s[i] == '\\0') return 0;
        if (isdigit((unsigned char)s[i])) d = s[i] - '0';
        else if (i == 9 && s[i] == 'X') d = 10;
        else return 0;
        sum += (10 - i) * d;
    }
    if (s[10] != '\\0') return 0;
    return sum % 11 == 0;
}
''', ("    if (s[10] != '\\0') return 0;\n", ""), '''
TEST(t1) { CHECK_EQ_INT(1, isbn10_valid("0306406152"), "valid"); CHECK_EQ_INT(0, isbn10_valid("03064061520"), "too long"); }
''', [
V('''
TEST(test_x_check_digit) { CHECK_EQ_INT(1, isbn10_valid("080442957X"), "X means 10"); }
'''),
X('''
TEST(test_eleven_characters) { CHECK_EQ_INT(0, isbn10_valid("03064061520"), "wrong length"); }
'''),
N("wrong_return", '''
TEST(test_hyphenated) { CHECK_EQ_INT(1, isbn10_valid("0-306-40615-2"), "hyphens are common"); }
'''),
N("too_many_arguments", '''
TEST(test_with_length) { CHECK_EQ_INT(1, isbn10_valid("0306406152", 10), "valid"); }
'''),
N("vacuous", '''
TEST(test_returns_boolean) { int r = isbn10_valid("0306406152"); CHECK(r == 0 || r == 1, "0 or 1"); }
'''),
P('''
TEST(test_lower_case_x) { CHECK_EQ_INT(0, isbn10_valid("080442957x"), "only upper-case X"); }
'''),
A('''
TEST(test_null_is_invalid) { CHECK_EQ_INT(0, isbn10_valid(NULL), "NULL"); }
'''),
], "c"),

Family("to_snake", "snake.cpp", '''#include <cctype>
#include <string>

// Converts camelCase or PascalCase to snake_case.
//   to_snake("parseHttpRequest") == "parse_http_request"
//   to_snake("UserId")           == "user_id"
// An underscore goes before every upper-case letter except the first character,
// and all letters come out in lower case. Runs of capitals are not treated specially:
//   to_snake("HTTPServer")       == "h_t_t_p_server"
std::string to_snake(const std::string& name) {
    std::string out;
    for (size_t i = 0; i < name.size(); i++) {
        unsigned char c = name[i];
        if (std::isupper(c)) {
            if (i > 0) out += '_';
            out += static_cast<char>(std::tolower(c));
        } else {
            out += static_cast<char>(c);
        }
    }
    return out;
}
''', ("if (i > 0) out += '_';", "out += '_';"), '''
TEST(t1) { CHECK(to_snake("UserId") == "user_id", "pascal"); CHECK(to_snake("parseHttpRequest") == "parse_http_request", "camel"); }
''', [
V('''
TEST(test_camel_case) { CHECK(to_snake("parseHttpRequest") == "parse_http_request", "camel"); }
'''),
X('''
TEST(test_pascal_case_has_no_leading_underscore) { CHECK(to_snake("UserId") == "user_id", "pascal"); }
'''),
N("contradicts_example", '''
TEST(test_acronym) { CHECK(to_snake("HTTPServer") == "http_server", "acronym stays together"); }
'''),
N("undefined_name", '''
TEST(test_round_trip) { CHECK(to_snake(to_camel("user_id")) == "user_id", "round trip"); }
'''),
P('''
TEST(test_already_snake) { CHECK(to_snake("already_snake") == "already_snake", "unchanged"); }
'''),
N("self_comparison", '''
TEST(test_stable) { CHECK(to_snake("fooBar") == to_snake("fooBar"), "same input same output"); }
'''),
A('''
TEST(test_spaces_become_underscores) { CHECK(to_snake("user name") == "user_name", "spaces"); }
'''),
], "cpp"),
]

FAMILIES = PYTHON + OTHER
