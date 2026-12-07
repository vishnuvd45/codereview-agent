"""Headless-browser smoke test of every dashboard section (Playwright + Chromium).

Start the server first, e.g. with the scripted stub model: `python scripts/demo_stub.py --port 8765`, then
    python scripts/ui_smoke.py --url http://127.0.0.1:8765 [--screenshots docs/screenshots]

Runs the Python sample in standard mode, opens every tab, exports each report format, checks for console errors
(external font requests blocked by the network are reported separately) and exits 1 on any failure.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

TABS = ["overview", "review", "security", "tests", "fixes", "agents", "history"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8765")
    ap.add_argument("--screenshots", default="")
    ap.add_argument("--timeout", type=int, default=180, help="seconds to wait for the review")
    args = ap.parse_args()
    shots = Path(args.screenshots) if args.screenshots else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    errors, external, failures = [], [], []

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2 if shots else 1)

        def on_console(msg):
            if msg.type == "error":
                (external if "fonts.g" in (msg.location or {}).get("url", "") or "ERR_" in msg.text else errors).append(msg.text)
        page.on("console", on_console)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        page.on("requestfailed", lambda r: external.append(r.url) if "fonts.g" in r.url else errors.append(f"request failed: {r.url}"))

        page.goto(args.url, wait_until="domcontentloaded")
        page.wait_for_timeout(1500)
        page.click("#t-review")
        page.select_option("#sample", index=0)
        page.select_option("#mode", "standard")
        page.wait_for_timeout(500)
        if shots:
            page.screenshot(path=str(shots / "01-submit.png"))
        page.click("#run")
        page.wait_for_selector("#results.on", timeout=args.timeout * 1000)
        page.wait_for_timeout(1500)
        cv = page.inner_text("#cv")
        if "SQL injection" not in cv:
            failures.append("review results do not show the SQL injection finding")
        if shots:
            page.screenshot(path=str(shots / "02-review-results.png"), full_page=False)
            page.locator("#cv").screenshot(path=str(shots / "03-findings.png"))
            if page.locator("#removed").is_visible():
                page.locator("#removed").screenshot(path=str(shots / "04-rejected.png"))

        for i, tab in enumerate(TABS):
            page.click(f"#t-{tab}")
            page.wait_for_timeout(1200)
            panel = page.locator(f"#tab-{tab}")
            if not panel.is_visible():
                failures.append(f"tab {tab} not visible")
            elif not panel.inner_text().strip():
                failures.append(f"tab {tab} is empty")
            if shots and tab != "review":
                page.screenshot(path=str(shots / f"1{i}-{tab}.png"), full_page=False)

        page.click("#t-review")
        for fmt in ("json", "md", "html", "sarif", "pdf"):
            page.select_option("#repFmt", fmt)
            with page.expect_download(timeout=20000) as dl:
                page.click("#repBtn")
            if not dl.value.suggested_filename:
                failures.append(f"report {fmt}: no download")

        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_timeout(500)
        if page.evaluate("document.documentElement.scrollWidth") > 391:
            failures.append("horizontal scroll at 390 px")
        browser.close()

    print(f"tabs checked: {len(TABS)} · report formats: 5 · console errors: {len(errors)} · "
          f"blocked external requests (fonts): {len(external)}")
    for e in errors + failures:
        print("FAIL:", e)
    return 1 if errors or failures else 0


if __name__ == "__main__":
    sys.exit(main())
