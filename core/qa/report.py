"""What the test commands say, for the terminal and for a pull request."""
from __future__ import annotations

import re

from core.code_utils import language_of
from core.qa.coverage import Coverage, total
from core.qa.generator import Generated
from core.qa.maintainer import Maintained


def of_file(g: Generated) -> list[str]:
    if not g.text:
        out = [f"{g.path}: no tests ({g.note})"]
    else:
        out = [f"{g.path} -> {g.test_path}: {len(g.passed)} tests pass ({g.framework}) for {', '.join(g.functions)}"]
        if g.planted:
            out.append(f"  they notice {g.noticed} of {g.planted} planted mistakes")
    if g.failed:
        out.append("  not included, because they fail. The expectation is wrong, or the code is:")
        out += [f"    {n}: {m[:200]}" for n, m in g.failed.items()]
    if g.dropped:
        out.append("  thrown away: " + "; ".join(f"{n} ({why})" for n, why in list(g.dropped.items())[:4]))
    return out


def text(made: list[Generated], notes: list[str], before: Coverage | None = None, after: Coverage | None = None) -> str:
    out = [line for g in made for line in of_file(g)]
    if before is not None and after is not None:
        out.append(f"Lines reached by tests: {total(before)} % before, {total(after)} % now")
        out += [f"  {g.path}: {before[g.path].percent} % -> {after[g.path].percent} %" for g in made if g.path in before and g.path in after]
    return "\n".join([*out, *(f"Note: {n}" for n in notes)]) or "Nothing to do: every public function has a test."


def of_maintenance(m: Maintained) -> str:
    out = []
    for path, names in m.changed.items():
        out.append(f"{path}: changed {', '.join(names[:8]) or 'outside of functions'}" + (" ..." if len(names) > 8 else ""))
    if m.changed and not m.updates:
        out.append("No test is broken by the change.")
    for u in m.updates:
        out.append(f"\n{u.path}" + (": no test is left, the file goes" if not u.after else ""))
        out += [f"  {a} is called {b} now" for a, b in u.renamed.items()]
        out += [f"  removed: {n} (tests deleted code)" for n in u.removed]
        out += [f"  repaired: {n} (failed with: {why[:160]})" for n, why in u.repaired.items()]
        out += [f"  still fails, unchanged: {n}: {why[:160]}" for n, why in u.left.items()]
        out += ["", u.diff.rstrip("\n")] if u.diff else []
    if any(u.repaired for u in m.updates):
        out.append("\nThese tests passed before the change. Their new expectations say what the code does now: check that this is what you want.")
    for g in m.generated:
        out += of_file(g)
    out += [f"Note: {n}" for n in m.notes]
    if m.result:
        out.append(f"All tests at the end: {m.result.summary}")
    return "\n".join(out) or "Nothing changed."


def comment(made: list[Generated], notes: list[str], pushed: str = "") -> str:
    """For a pull request: tests to take over."""
    good = [g for g in made if g.text]
    if not good and not any(g.failed for g in made):
        return "### Tests\n\nThe changed functions have tests, or none could be written. " + " ".join(_plain(n) for n in notes)
    out = ["### Tests\n\n" + (f"Pushed as {pushed}." if pushed else "New code without tests. These ran and pass:" if good else "New code without tests. No test passed:")]
    for g in good:
        fence = "`" * max(3, 1 + max((len(x) for x in re.findall(r"`+", g.text)), default=0))
        quality = f", they notice {g.noticed} of {g.planted} planted mistakes" if g.planted else ""
        out.append(f"\n<details><summary><code>{_plain(g.test_path)}</code>: {len(g.passed)} tests for {_plain(', '.join(g.functions))}{quality}</summary>\n\n{fence}{language_of(g.test_path)}\n{g.text[:12_000]}{fence}\n\n</details>")
    for g in made:
        if g.failed:
            out.append(f"\nTests for `{_plain(g.path)}` that fail (a wrong expectation, or a bug):\n" + "\n".join(f"- `{_plain(n)}`: {_plain(m)}" for n, m in list(g.failed.items())[:5]))
    return "\n".join([*out, *(f"\n{_plain(n)}" for n in notes)])


def _plain(t: str) -> str:
    return " ".join(t.split()).replace("<", "&lt;").replace("`", "'").replace("@", "@\u200b").replace("](", "]\\(")[:300]
