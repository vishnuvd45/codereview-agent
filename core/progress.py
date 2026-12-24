"""The progress line of the command line: which agents run, how far the review is, and how long it may still take.

The time left comes from this machine's own earlier runs in the same mode (kept in <CACHE_DIR>/timings.json). Before the first
run there is no estimate, and none is made up."""
from __future__ import annotations

import json
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import TextIO

from app.config import get_settings

STEPS = ("retrieve", "planner", "static", "quality", "bug", "security", "performance", "slop", "rules", "test_writer", "sandbox", "critic", "fix")
NAMES = {"retrieve": "context", "bug": "bug hunter", "test_writer": "test writer", "sandbox": "tests", "fix": "fixes"}


def _file() -> Path:
    return Path(get_settings().cache_dir) / "timings.json"


def expected_seconds(mode: str) -> float | None:
    """Average seconds per file of the last runs in this mode, or None."""
    try:
        value = json.loads(_file().read_text(encoding="utf-8")).get(mode)
        return float(value) if value else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def remember(mode: str, seconds: float) -> None:
    """Newer runs count more: the average moves half-way to the new value."""
    before = expected_seconds(mode)
    try:
        data = json.loads(_file().read_text(encoding="utf-8")) if before is not None else {}
        data[mode] = round(seconds if before is None else (before + seconds) / 2, 1)
        _file().parent.mkdir(parents=True, exist_ok=True)
        _file().write_text(json.dumps(data), encoding="utf-8")
    except (OSError, ValueError, TypeError):
        pass


def clock(seconds: float) -> str:
    m, s = divmod(int(max(0, seconds)), 60)
    return f"{m}:{s:02}"


class Progress:
    """Feed it the events of a review (`emit`). On a terminal one line is redrawn every second; elsewhere nothing is drawn."""

    def __init__(self, mode: str, files: int = 1, out: TextIO | None = None, live: bool | None = None):
        self.mode, self.files, self.out = mode, max(1, files), out or sys.stderr
        self.live = self.out.isatty() if live is None else live
        self.start = time.monotonic()
        self.expected = expected_seconds(mode)
        self.done_files = 0
        self.running: dict[tuple[str, str], str] = {}         # (file, step) -> name shown
        self.finished: dict[str, set[str]] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._width = 0
        if self.live:
            self._thread = threading.Thread(target=self._tick, daemon=True)
            self._thread.start()

    def emit(self, e: dict) -> None:
        with self._lock:
            file = e.get("file", "")
            if e["type"] == "file":
                self.files, self.done_files = max(1, e["total"]), e["done"]
                if e["status"] != "start":
                    self.finished.pop(e["path"], None)
                    for key in [k for k in self.running if k[0] == e["path"]]:
                        del self.running[key]
            elif e["type"] == "node" and e["node"] in STEPS:
                if e["status"] == "start":
                    self.running[(file, e["node"])] = NAMES.get(e["node"], e["node"])
                else:
                    self.running.pop((file, e["node"]), None)
                    self.finished.setdefault(file, set()).add(e["node"])
        if self.live:
            self._draw()

    def share(self) -> float:
        """0.0 to 1.0: finished files plus the finished steps of the files in work."""
        part = sum(len(s) for s in self.finished.values()) / len(STEPS)
        return min(1.0, (self.done_files + part) / self.files)

    def left(self) -> str:
        """The rest of the time, or "" while there is nothing to base it on."""
        spent = time.monotonic() - self.start
        if self.done_files and self.files > 1:                # this run's own speed is the best guide
            rest = spent / self.done_files * (self.files - self.done_files)
        elif self.expected:
            rest = self.expected * self.files - spent
            if rest <= 0:
                return "longer than last time"
        else:
            return ""
        return f"about {clock(rest)} left"

    def line(self) -> str:
        share = self.share()
        filled = round(share * 20)
        names = list(dict.fromkeys(self.running.values()))
        parts = [f"[{'#' * filled}{'-' * (20 - filled)}] {round(share * 100)}%",
                 f"{self.done_files}/{self.files} files" if self.files > 1 else "", ", ".join(names[:4]) or "working",
                 clock(time.monotonic() - self.start), self.left()]
        return " | ".join(p for p in parts if p)

    def _draw(self) -> None:
        with self._lock:
            text = self.line()[:max(20, shutil.get_terminal_size().columns - 1)]
            self.out.write("\r" + text.ljust(self._width))
            self.out.flush()
            self._width = len(text)

    def _tick(self) -> None:
        while not self._stop.wait(1.0):
            self._draw()

    def close(self) -> None:
        """Removes the line."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self.out.write("\r" + " " * self._width + "\r")
            self.out.flush()
            self._thread = None
