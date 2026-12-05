<?php
// Test harness for PHP (runs inside the sandbox).
// Loads target.php, then runs every test('name', function () { ... }) from tests_gen.php.

const CRA_MARKER = '__CRA_RESULTS__';
$CRA_TESTS = [];

class CraAssertion extends Exception {}

function test($name, $fn) { global $CRA_TESTS; $CRA_TESTS[] = [(string) $name, $fn]; }

function assert_true($cond, $msg = 'assertion failed') {
    if (!$cond) throw new CraAssertion($msg);
}

function assert_equal($expected, $actual, $msg = 'values differ') {
    $same = $expected === $actual
        || (is_numeric($expected) && is_numeric($actual) && abs($expected - $actual) < 1e-9)
        || (is_array($expected) && $expected == $actual);
    if (!$same) {
        throw new CraAssertion($msg . ' (expected ' . var_export($expected, true) . ', got ' . var_export($actual, true) . ')');
    }
}

function assert_throws($fn, $msg = 'expected an exception') {
    try { $fn(); } catch (Throwable $t) { return $t; }
    throw new CraAssertion($msg);
}

function cra_where(Throwable $t) {
    if (str_ends_with($t->getFile(), 'target.php')) return ' (target.php line ' . $t->getLine() . ')';
    foreach ($t->getTrace() as $f) {
        if (isset($f['file']) && str_ends_with($f['file'], 'target.php')) return ' (target.php line ' . $f['line'] . ')';
    }
    return '';
}

// Warnings such as "Undefined array key" become exceptions, so tests can see them.
set_error_handler(function ($no, $str, $file, $line) { throw new ErrorException($str, 0, $no, $file, $line); });

$results = [];
$CRA_CURRENT = null;
$CRA_DONE = false;
register_shutdown_function(function () {
    global $results, $CRA_CURRENT, $CRA_DONE, $CRA_TESTS;
    if ($CRA_DONE) return;
    while (ob_get_level()) ob_end_clean();
    $err = error_get_last();
    $why = ($err && str_contains($err['message'], 'Maximum execution time')) ? 'Timeout: test ran longer than 3s'
        : ('Fatal error: ' . ($err['message'] ?? 'script stopped'));
    if ($CRA_CURRENT !== null) $results[] = ['name' => $CRA_CURRENT, 'ok' => false, 'error' => $why];
    $seen = array_column($results, 'name');
    foreach ($CRA_TESTS as [$n, $f]) {
        if (!in_array($n, $seen, true)) $results[] = ['name' => $n, 'ok' => false, 'error' => 'not run: an earlier test stopped the script'];
    }
    echo CRA_MARKER . json_encode($results) . "\n";
    exit(1);
});
foreach ([['target.php', 'load file'], ['tests_gen.php', 'load tests']] as [$file, $label]) {
    if ($results) break;
    ob_start();
    try {
        require __DIR__ . '/' . $file;
    } catch (Throwable $t) {
        $results[] = ['name' => $label, 'ok' => false, 'error' => get_class($t) . ': ' . $t->getMessage() . cra_where($t)];
    } finally {
        ob_end_clean();
    }
}

foreach ($CRA_TESTS as [$name, $fn]) {
    $CRA_CURRENT = $name;
    set_time_limit(3);
    ob_start();
    try {
        $fn();
        $results[] = ['name' => $name, 'ok' => true, 'error' => ''];
    } catch (CraAssertion $e) {
        $results[] = ['name' => $name, 'ok' => false, 'error' => 'AssertionError: ' . $e->getMessage()];
    } catch (Throwable $t) {
        $results[] = ['name' => $name, 'ok' => false, 'error' => substr(get_class($t) . ': ' . $t->getMessage() . cra_where($t), 0, 400)];
    } finally {
        ob_end_clean();
    }
}

$CRA_CURRENT = null;
$CRA_DONE = true;
echo CRA_MARKER . json_encode($results) . "\n";
exit(count(array_filter($results, fn($r) => !$r['ok'])) ? 1 : 0);
