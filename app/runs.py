"""Review jobs: queued in app/jobs.py, run through core.graph.run_review, persisted through app/store.py.

Status flow: queued -> running -> done | error | cancelled. Live events are kept in memory for the web UI
(and mirrored to Redis when JOB_BACKEND=redis so another process can run the job).
"""
from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, field

from app import store
from app.config import get_settings
from app.jobs import InProcessQueue, RedisQueue
from core import observability as obs
from core.diff_parser import ChangeContext
from core.graph import Cancelled, Options, run_review
from core.llm import LLMError
from core.rules_engine import Rule
from core.slop import SlopConfig

log = logging.getLogger(__name__)
MAX_KEEP = 50  # finished runs kept in memory (history lives in the database)
FINISHED = ("done", "error", "cancelled")

NORMAL_SLOP = SlopConfig()


@dataclass
class Run:
    id: str
    filename: str
    code: str
    repo_dir: str | None
    mode: str = "standard"
    source: str = "web"
    change: ChangeContext | None = None   # reviews of a pull request; kept in memory only (not known to a separate worker process)
    use_tests: bool = True
    slop: SlopConfig | None = NORMAL_SLOP
    feedback: tuple[str, ...] = ()
    custom: tuple[Rule, ...] = ()
    rules: tuple[str, ...] = ()           # the project's own rules (.codereview.yml)
    events: list[dict] = field(default_factory=list)
    status: str = "queued"  # queued | running | done | error | cancelled
    review: dict | None = None
    cancel: bool = False
    submitted: float = field(default_factory=time.time)
    started: float = 0.0
    finished: float = 0.0


class RunManager:
    def __init__(self):
        self.runs: dict[str, Run] = {}
        self.lock = threading.Lock()
        self._queue: InProcessQueue | RedisQueue | None = None

    @property
    def queue(self) -> InProcessQueue | RedisQueue:
        if self._queue is None:
            s = get_settings()
            if s.job_backend == "redis":
                in_api = os.getenv("REDIS_WORKERS_IN_API", "true").lower() in ("1", "true", "yes")
                self._queue = RedisQueue(self._work_id, s.redis_url, s.review_workers, s.job_max_queue, in_api)
            else:
                self._queue = InProcessQueue(self._work_id, s.review_workers, s.job_max_queue)
        return self._queue

    def use_queue(self, q: InProcessQueue | RedisQueue) -> None:
        """Tests and the standalone worker swap the queue implementation."""
        self._queue = q

    def start(self, filename: str, code: str, repo_dir: str | None = None, mode: str = "standard",
              source: str = "web", change: ChangeContext | None = None, use_tests: bool = True,
              rules: tuple[str, ...] = (), slop: SlopConfig | None = NORMAL_SLOP,
              feedback: tuple[str, ...] = (), custom: tuple[Rule, ...] = ()) -> Run:
        run = Run(id=uuid.uuid4().hex[:12], filename=filename, code=code, repo_dir=repo_dir, mode=mode, source=source,
                  change=change, use_tests=use_tests, rules=rules, slop=slop, feedback=feedback, custom=custom)
        if self._local_workers():
            with self.lock:
                self.runs[run.id] = run
                self._trim()
        store.create_queued(run.id, source, filename, code, mode, repo_dir)
        try:
            pos = self.queue.submit(run.id)
        except Exception as e:
            with self.lock:
                self.runs.pop(run.id, None)
            store.set_status(run.id, "error", error=str(e))
            obs.count(obs.REVIEW_REJECTED, "queue_full" if "full" in str(e).lower() else "error")
            raise
        obs.count(obs.REVIEW_REQUESTS, source, mode)
        log.info("review queued", extra={"review_id": run.id, "source": source, "mode": mode, "position": pos})
        self._emit(run, {"type": "log", "tag": "queue", "level": "info",
                         "msg": f"queued (position {pos}, {self.queue.workers} review(s) at a time)"})
        return run

    def _local_workers(self) -> bool:
        """False when a separate `python -m app.worker` process runs the jobs: status then lives in the database
        and live events in Redis, so this process must not keep its own (stale) copy of the run."""
        q = self.queue
        return not (isinstance(q, RedisQueue) and not q.in_api)

    def get(self, run_id: str) -> Run | None:
        return self.runs.get(run_id)

    def wait(self, run_id: str, timeout: float) -> tuple[str, dict | None]:
        """Block until a job finishes (bounded). Returns (status, review dict or None)."""
        end = time.time() + timeout
        while True:
            run = self.runs.get(run_id)
            if run is not None:
                status, review = run.status, run.review
            else:
                saved = store.get(run_id) or {}
                status, review = saved.get("status", "error"), saved.get("review")
            if status in FINISHED:
                return status, review
            if time.time() >= end:
                return "timeout", None
            time.sleep(0.2)

    def position(self, run_id: str) -> int | None:
        return self.queue.position(run_id)

    def cancel(self, run_id: str) -> bool:
        run = self.runs.get(run_id)
        if run and run.status in ("queued", "running"):
            run.cancel = True
            if isinstance(self._queue, RedisQueue):
                self._queue.request_cancel(run_id)
            return True
        if run is None and isinstance(self._queue, RedisQueue):
            saved = store.get(run_id)
            if saved and saved["status"] in ("queued", "running"):
                self._queue.request_cancel(run_id)
                return True
        return False

    def _emit(self, run: Run, ev: dict) -> None:
        run.events.append(ev)
        if isinstance(self._queue, RedisQueue):
            try:
                self._queue.push_event(run.id, ev)
            except Exception as e:
                log.debug("could not mirror event for %s: %s", run.id, e)

    def _load(self, run_id: str) -> Run | None:
        """A job submitted by another process (Redis worker): rebuild it from the database."""
        saved = store.get(run_id)
        if not saved:
            return None
        run = Run(id=run_id, filename=saved["filename"], code=saved["code"], repo_dir=saved.get("repo_path"),
                  mode=saved.get("mode") or "standard", source=saved.get("source") or "web",
                  submitted=saved.get("created") or time.time())
        with self.lock:
            self.runs[run_id] = run
        return run

    def _cancelled(self, run: Run) -> bool:
        if run.cancel:
            return True
        if isinstance(self._queue, RedisQueue):
            try:
                run.cancel = self._queue.cancel_requested(run.id)
            except Exception:
                return False
        return run.cancel

    def _work_id(self, run_id: str) -> None:
        run = self.runs.get(run_id) or self._load(run_id)
        if run is None:
            log.warning("job %s not found", run_id)
            return
        self._work(run)

    def _work(self, run: Run) -> None:
        # the review id is the correlation id of everything this job logs and traces (worker threads included)
        with obs.correlation(run.id):
            self._work_inner(run)
        obs.observe_finished(run.status, round(run.started - run.submitted, 2) if run.started else None)
        log.info("review finished", extra={"review_id": run.id, "status": run.status,
                                           "seconds": round(run.finished - run.started, 2) if run.started else None})

    def _work_inner(self, run: Run) -> None:
        def emit(ev: dict) -> None:
            self._emit(run, ev)
        run.started = time.time()
        queued = round(run.started - run.submitted, 2)
        if self._cancelled(run):
            run.status, run.finished = "cancelled", time.time()
            store.set_status(run.id, "cancelled", queue_seconds=queued)
            emit({"type": "end", "status": "cancelled", "msg": "Review cancelled before it started."})
            return
        run.status = "running"
        store.set_status(run.id, "running", queue_seconds=queued)
        try:
            review = run_review(run.filename, run.code, repo_dir=run.repo_dir, emit=emit,
                                cancelled=lambda: self._cancelled(run), options=Options(mode=run.mode, use_tests=run.use_tests, rules=run.rules, slop=run.slop, feedback=run.feedback, custom=run.custom),
                                change=run.change)
            review.queue_seconds = queued
            run.review = review.model_dump()
            store.save(run.id, run.source, run.filename, run.code, "done", review)
            run.status = "done"
            emit({"type": "result", "review": run.review})
        except Cancelled:
            run.status = "cancelled"
            store.set_status(run.id, "cancelled")
            emit({"type": "end", "status": "cancelled", "msg": "Review stopped."})
        except LLMError as e:
            run.status = "error"
            store.set_status(run.id, "error", error=str(e))
            emit({"type": "end", "status": "error", "msg": str(e)})
        except Exception as e:
            log.exception("review %s failed", run.id)
            run.status = "error"
            store.set_status(run.id, "error", error=str(e))
            emit({"type": "end", "status": "error", "msg": f"Review failed: {e}"})
        finally:
            run.finished = time.time()

    def _trim(self) -> None:
        done = sorted((r for r in self.runs.values() if r.status in FINISHED), key=lambda r: r.finished)
        for r in done[:-MAX_KEEP]:
            self.runs.pop(r.id, None)


manager = RunManager()
