"""Runs a buggy file + tests through the real sandbox for every supported language.
A language is skipped when its tools are not installed (CI has all of them)."""
import os
import shutil

import pytest

from core.sandbox import mode_for, run_tests

CASES = {
"python": ("""def average(xs):
    return sum(xs) / len(xs)

def top(xs, n=1):
    return sorted(xs)[:n]
""", """from shop import top
def test_avg_empty():
    assert average([]) == 0, "empty list"
def test_avg():
    assert average([2, 4]) == 3
def test_top():
    assert top([1, 9, 5]) == [9], "biggest first"
""", "shop"),
"javascript": ("""const jwt = { decode: t => JSON.parse(t) };
function login(users, email, pw) {
  const user = users.find(u => u.email == email);
  if (user.password === pw) return "token";
  return null;
}
export function total(items) { return items.reduce((s, i) => s + i.price, 0); }
""", """test("unknown user returns null", () => {
  assert.strictEqual(login([], "x@y.z", "pw"), null, "should not crash");
});
test("good login", () => {
  assert.strictEqual(login([{email: "a", password: "p"}], "a", "p"), "token");
});
test("total", () => { assert.strictEqual(total([{price: 2}, {price: 3}]), 5); });
""", "auth"),
"typescript": ("""interface Item { price: number; qty: number }
export function cartTotal(items: Item[]): number {
  let total: number = 0;
  for (let i = 1; i < items.length; i++) total += items[i].price * items[i].qty;
  return total;
}
""", """test("sums all items", () => {
  assert.strictEqual(cartTotal([{price: 2, qty: 1}, {price: 3, qty: 2}]), 8, "includes first item");
});
test("empty cart", () => { assert.strictEqual(cartTotal([]), 0); });
""", "cart"),
"java": ("""package com.shop;

import java.util.*;

public class Bank {
    public static boolean transfer(Map<String, Integer> acc, String from, String to, int amount) {
        if (acc.get(from) >= amount) {
            acc.put(from, acc.get(from) - amount);
            acc.put(to, acc.get(to) + amount);
            return true;
        }
        return false;
    }
    public static int average(int[] xs) {
        int s = 0; for (int x : xs) s += x;
        return s / xs.length;
    }
}
""", """import java.util.*;
public class GeneratedTests {
    public static void testNegativeRejected() {
        Map<String, Integer> a = new HashMap<>(Map.of("a", 100, "b", 0));
        Check.isTrue(!Bank.transfer(a, "a", "b", -50), "negative amount must be rejected");
    }
    public static void testAverageEmpty() { Check.eq(0, Bank.average(new int[]{}), "empty array"); }
    public static void testAverage() { Check.eq(3, Bank.average(new int[]{2, 4}), "average"); }
}
""", "Bank"),
"go": ("""package shop

func Average(xs []int) int {
	s := 0
	for _, x := range xs {
		s += x
	}
	return s / len(xs)
}

func Max(xs []int) int {
	m := 0
	for _, x := range xs {
		if x > m {
			m = x
		}
	}
	return m
}
""", """package shop

import "testing"

func TestMaxNegative(t *testing.T) {
	if got := Max([]int{-5, -2, -9}); got != -2 {
		t.Errorf("max of negatives: got %v, want %v", got, -2)
	}
}

func TestAverage(t *testing.T) {
	if got := Average([]int{2, 4}); got != 3 {
		t.Errorf("got %v want 3", got)
	}
}

func TestAverageEmpty(t *testing.T) {
	if got := Average([]int{}); got != 0 {
		t.Errorf("got %v want 0", got)
	}
}

func TestAfterCrash(t *testing.T) {}
""", "shop"),
"ruby": ("""def discount(price, percent)
  price - price * percent / 100
end

def find_user(users, email)
  users.find { |u| u[:email] == email }[:name]
end
""", """test "discount uses decimals" do
  assert_equal 90.5, discount(100.0, 9.5), "9.5 percent off"
end
test "integer discount" do
  assert_equal 90, discount(100, 10)
end
test "missing user returns nil" do
  assert_equal nil, find_user([], "x"), "should not crash"
end
""", "users"),
"php": ("""<?php
function average(array $xs) {
    return array_sum($xs) / count($xs);
}
function get_name(array $user) {
    return $user['name'];
}
""", """<?php
test('average empty', function () { assert_equal(0, average([]), 'empty list'); });
test('average', function () { assert_equal(3, average([2, 4])); });
test('missing name', function () { assert_equal(null, get_name([]), 'no crash'); });
""", "stats"),
"c": ("""#include <stdio.h>
#include <string.h>

int average(int *xs, int n) {
    int s = 0;
    for (int i = 0; i <= n; i++) s += xs[i];
    return s / n;
}

void copy_name(char *dst, const char *src) { strcpy(dst, src); }

int main(void) { printf("hello\\n"); return 0; }
""", """TEST(test_average) {
    int xs[] = {2, 4, 100};
    CHECK_EQ_INT(3, average(xs, 2), "average of 2 and 4");
}
TEST(test_average_empty) {
    int xs[] = {0};
    CHECK_EQ_INT(0, average(xs, 0), "empty");
}
TEST(test_ok) { CHECK(1 == 1, "fine"); }
""", "stats"),
"cpp": ("""#include <vector>
#include <stdexcept>

double average(const std::vector<int>& xs) {
    long s = 0;
    for (int x : xs) s += x;
    return (double)s / xs.size();
}

int at(const std::vector<int>& xs, int i) { return xs.at(i); }
""", """#include <vector>
#include <cmath>
TEST(test_average) { CHECK_EQ_DBL(3.0, average({2, 4}), "average"); }
TEST(test_average_empty) { CHECK(!std::isnan(average({})), "empty vector should not be NaN"); }
TEST(test_at_out_of_range) { CHECK_EQ_INT(0, at({1, 2}, 5), "out of range"); }
""", "stats"),
}


# what each language's run must show: test name -> passes?
EXPECT = {
    "python": {"test_avg_empty": False, "test_avg": True, "test_top": False},
    "javascript": {"unknown user returns null": False, "good login": True, "total": True},
    "typescript": {"sums all items": False, "empty cart": True},
    "java": {"testAverage": True, "testAverageEmpty": False, "testNegativeRejected": False},
    "go": {"TestMaxNegative": False, "TestAverage": True, "TestAverageEmpty": False, "TestAfterCrash": False},
    "ruby": {"discount uses decimals": True, "integer discount": True, "missing user returns nil": False},
    "php": {"average empty": False, "average": True, "missing name": False},
    "c": {"test_average": False, "test_average_empty": False, "test_ok": True},
    "cpp": {"test_average": True, "test_average_empty": False, "test_at_out_of_range": False},
}


@pytest.mark.parametrize("lang", list(CASES))
def test_language_sandbox(lang):
    if mode_for(lang) != "local":
        pytest.skip(f"{lang} test tools are not available on this machine")
    code, tests, module = CASES[lang]
    results, mode = run_tests(code, tests, module_name=module, language=lang)
    assert mode == "local"
    assert {r.name: r.ok for r in results} == EXPECT[lang]
    failing = [r for r in results if not r.ok]
    assert all(r.error for r in failing)


@pytest.mark.parametrize("lang,code,tests", [
    ("python", "def spin():\n    while True:\n        pass\n", "def test_spin():\n    spin()\n"),
    ("javascript", "function spin() { for (;;) {} }\n", "test('spin', () => spin());"),
])
def test_infinite_loop_times_out_per_test(lang, code, tests):
    if lang != "python" and not shutil.which("node"):
        pytest.skip("node not installed")
    results, _ = run_tests(code, tests, language=lang)
    assert results[0].error.startswith("Timeout")


def test_missing_library_is_marked_as_environment():
    if not shutil.which("node"):
        pytest.skip("node not installed")
    results, _ = run_tests("const express = require('express');\n", "test('x', () => {});", language="javascript")
    assert results[0].name == "load file" and "environment problem" in results[0].error


def test_local_sandbox_hides_the_real_home_folder():
    """A generated test that writes to ~ must not reach the user's home folder in local mode."""
    if mode_for("python") != "local":
        pytest.skip("python sandbox is not local here")
    real_home = os.path.expanduser("~")
    tests = ("import os\n\ndef test_home():\n"
             f"    assert os.path.expanduser('~') != {real_home!r}\n"
             "    assert os.environ.get('USERPROFILE') == os.environ['HOME']\n")
    results, _ = run_tests("def f():\n    return 1\n", tests, language="python")
    assert {r.name: r.ok for r in results} == {"test_home": True}
