"""Pull requests waiting for a review.

At most MAX_PR_REVIEWS run at the same time; the rest wait in order (PR_QUEUE_MAX). Inside a review every file still goes
through the review job queue (app/jobs.py), so a small GPU serves one model call at a time however many pull requests are open.

One pull request is never reviewed twice at once: a push while its review waits replaces the waiting commit, and a push while
its review runs stops that review, because its result would be out of date. The check of a replaced commit is closed as
"cancelled". The queue lives in this process: after a restart GitHub shows the check as running until the next push.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

log = logging.getLogger(__name__)


@dataclass
class PullJob:
    installation_id: int
    repo: str
    number: int
    sha: str = ""
    check: object = None                           # handle of the check run that shows "queued"
    full: bool = False                             # review unchanged files again too
    cancelled: threading.Event = field(default_factory=threading.Event)

    @property
    def key(self) -> str:
        return f"{self.repo}#{self.number}"


class PullQueue:
    """`review(job)` does the work; `dropped(job, reason)` is told about a job that will not run."""

    def __init__(self, review: Callable[[PullJob], object], dropped: Callable[[PullJob, str], object],
                 workers: int = 5, max_waiting: int = 100):
        self.review, self.dropped = review, dropped
        self.workers, self.max_waiting = max(1, workers), max(1, max_waiting)
        self._waiting: list[PullJob] = []
        self._running: dict[str, PullJob] = {}
        self._threads = 0
        self._cv = threading.Condition()

    def submit(self, job: PullJob) -> str:
        """"queued", "replaced" (a newer commit of a pull request that was waiting) or "full"."""
        with self._cv:
            old = next((j for j in self._waiting if j.key == job.key), None)
            if old is not None:
                self._waiting[self._waiting.index(old)] = job          # keeps its place in the line
                state = "replaced"
            elif len(self._waiting) >= self.max_waiting:
                state = "full"
            else:
                self._waiting.append(job)
                state = "queued"
            if state != "full":
                running = self._running.get(job.key)
                if running is not None:
                    running.cancelled.set()
                if self._threads < self.workers and self._next():
                    self._threads += 1
                    threading.Thread(target=self._loop, name=f"pr-review-{self._threads}", daemon=True).start()
        if old is not None:
            self._drop(old, "a newer commit was pushed")
        elif state == "full":
            self._drop(job, f"{self.max_waiting} pull requests are already waiting (PR_QUEUE_MAX)")
        return state

    def _next(self) -> PullJob | None:
        return next((j for j in self._waiting if j.key not in self._running), None)

    def _drop(self, job: PullJob, reason: str) -> None:
        try:
            self.dropped(job, reason)
        except Exception:
            log.exception("could not report %s as dropped", job.key)

    def _loop(self) -> None:
        while True:
            with self._cv:
                job = self._next()
                if job is None:
                    self._threads -= 1
                    self._cv.notify_all()
                    return
                self._waiting.remove(job)
                self._running[job.key] = job
            try:
                self.review(job)
            except Exception:
                log.exception("review of %s failed", job.key)
            finally:
                with self._cv:
                    self._running.pop(job.key, None)
                    self._cv.notify_all()

    def stats(self) -> dict:
        with self._cv:
            return {"running": len(self._running), "waiting": len(self._waiting), "max_running": self.workers, "max_waiting": self.max_waiting}

    def wait_idle(self, timeout: float = 30) -> bool:
        with self._cv:
            return self._cv.wait_for(lambda: not self._waiting and not self._running, timeout)
