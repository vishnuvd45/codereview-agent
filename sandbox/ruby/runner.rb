# Test harness for Ruby (runs inside the sandbox).
# Loads target.rb, then runs every `test "name" do ... end` block from tests_gen.rb.
require "json"
require "stringio"
require "timeout"

MARKER = "__CRA_RESULTS__"
$cra_tests = []

class CraAssertion < StandardError; end

def test(name, &block)
  $cra_tests << [name.to_s, block]
end
alias it test

def assert(cond, msg = "assertion failed")
  raise CraAssertion, msg unless cond
end

def assert_equal(expected, actual, msg = "values differ")
  same = expected == actual ||
         (expected.is_a?(Numeric) && actual.is_a?(Numeric) && (expected - actual).abs < 1e-9)
  raise CraAssertion, "#{msg} (expected #{expected.inspect}, got #{actual.inspect})" unless same
end

def assert_raises(*classes)
  classes = [StandardError] if classes.empty?
  begin
    yield
  rescue *classes => e
    return e
  end
  raise CraAssertion, "expected #{classes.join(' or ')} to be raised"
end

def cra_where(e)
  line = (e.backtrace || []).find { |l| l.include?("target.rb:") }
  line ? " (target.rb line #{line[/target\.rb:(\d+)/, 1]})" : ""
end

results = []
here = __dir__

[["target.rb", "load file"], ["tests_gen.rb", "load tests"]].each do |file, label|
  break unless results.empty?
  begin
    $stdout = StringIO.new
    load File.join(here, file)
  rescue LoadError => e
    results << { name: label, ok: false, error: "#{e.class}: #{e.message}", kind: "environment" }
  rescue ScriptError, StandardError => e
    results << { name: label, ok: false, error: "#{e.class}: #{e.message}#{cra_where(e)}" }
  ensure
    $stdout = STDOUT
  end
end

$cra_tests.each do |name, block|
  begin
    $stdout = StringIO.new
    Timeout.timeout(3) { block.call }
    results << { name: name, ok: true, error: "" }
  rescue CraAssertion => e
    results << { name: name, ok: false, error: "AssertionError: #{e.message}" }
  rescue Timeout::Error
    results << { name: name, ok: false, error: "Timeout: test ran longer than 3s" }
  rescue Exception => e # rubocop:disable Lint/RescueException
    results << { name: name, ok: false, error: "#{e.class}: #{e.message}#{cra_where(e)}"[0, 400] }
  ensure
    $stdout = STDOUT
  end
end

puts MARKER + JSON.generate(results)
exit(results.any? { |r| !r[:ok] } ? 1 : 0)
