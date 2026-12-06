"""Review job queue.

inprocess (default): a bounded in-memory queue served by REVIEW_WORKERS threads (default 1, because a 4 GB GPU
can serve only one model call at a time; a second concurrent review would just wait at the model gate).

redis (optional, JOB_BACKEND=redis): job ids go to a Redis list. Workers run inside the API process
(REDIS_WORKERS_IN_API=true, default) or in a separate process: `python -m app.worker`. Live events are mirrored to
Redis so the API can stream progress of a job that another process runs. Needs `pip install redis` and a server.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable

log = logging.getLogger(__name__)
Handler = Callable[[str], None]


class QueueFull(Exception):
    pass


class InProcessQueue:
    backend = "inprocess"

    def __init__(self, handler: Handler, workers: int = 1, max_size: int = 50):
        self.handler, self.workers, self.max_size = handler, max(1, workers), max(1, max_size)
        self._q: queue.Queue[str] = queue.Queue()
        self._pending: list[str] = []
        self._active: set[str] = set()
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self.processed = 0

    def _ensure_workers(self) -> None:
        self._threads = [t for t in self._threads if t.is_alive()]
        while len(self._threads) < self.workers:
            t = threading.Thread(target=self._loop, name=f"review-worker-{len(self._threads)}", daemon=True)
            t.start()
            self._threads.append(t)

    def submit(self, job_id: str) -> int:
        with self._lock:
            if len(self._pending) >= self.max_size:
                raise QueueFull(f"{len(self._pending)} reviews are already waiting (JOB_MAX_QUEUE={self.max_size})")
            self._pending.append(job_id)
            pos = len(self._pending)
            self._ensure_workers()
        self._q.put(job_id)
        return pos

    def _loop(self) -> None:
        while True:
            job_id = self._q.get()
            with self._lock:
                if job_id in self._pending:
                    self._pending.remove(job_id)
                self._active.add(job_id)
            try:
                self.handler(job_id)
            except Exception:
                log.exception("job %s crashed", job_id)
            finally:
                with self._lock:
                    self._active.discard(job_id)
                    self.processed += 1
                self._q.task_done()

    def position(self, job_id: str) -> int | None:
        """1 = next to start. None when the job is not waiting (running, finished or unknown)."""
        with self._lock:
            return self._pending.index(job_id) + 1 if job_id in self._pending else None

    def stats(self) -> dict:
        with self._lock:
            alive = sum(t.is_alive() for t in self._threads)
            return {"backend": self.backend, "workers": self.workers, "workers_alive": alive,
                    "waiting": len(self._pending), "running": len(self._active), "max_queue": self.max_size,
                    "processed": self.processed}

    def healthy(self) -> bool:
        return True   # workers start on demand


class RedisQueue:
    backend = "redis"
    KEY = "cra:jobs"

    def __init__(self, handler: Handler, url: str, workers: int = 1, max_size: int = 50, in_api: bool = True,
                 client=None):
        if client is None:
            import redis  # optional dependency
            client = redis.Redis.from_url(url, decode_responses=True, socket_timeout=10)
        self.r = client
        self.handler, self.workers, self.max_size, self.in_api = handler, max(1, workers), max(1, max_size), in_api
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.processed = 0

    def submit(self, job_id: str) -> int:
        if self.r.llen(self.KEY) >= self.max_size:
            raise QueueFull(f"{self.r.llen(self.KEY)} reviews are already waiting (JOB_MAX_QUEUE={self.max_size})")
        pos = self.r.rpush(self.KEY, job_id)
        if self.in_api:
            self.start_workers()
        return int(pos)

    def start_workers(self) -> None:
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            while len(self._threads) < self.workers:
                t = threading.Thread(target=self.work_forever, name="redis-review-worker", daemon=True)
                t.start()
                self._threads.append(t)

    def work_once(self, timeout: int = 1) -> bool:
        item = self.r.blpop([self.KEY], timeout=timeout)
        if not item:
            return False
        job_id = item[1]
        self.r.sadd("cra:active", job_id)
        try:
            self.handler(job_id)
        except Exception:
            log.exception("job %s crashed", job_id)
        finally:
            self.r.srem("cra:active", job_id)
            self.processed += 1
        return True

    def work_forever(self) -> None:
        while not self._stop.is_set():
            try:
                self.work_once(timeout=1)
            except Exception as e:  # noqa: BLE001 - Redis down: wait and retry (bounded backoff)
                log.warning("redis worker: %s", e)
                self._stop.wait(5)

    def stop(self) -> None:
        self._stop.set()

    def position(self, job_id: str) -> int | None:
        items = self.r.lrange(self.KEY, 0, -1)
        return items.index(job_id) + 1 if job_id in items else None

    def stats(self) -> dict:
        return {"backend": self.backend, "workers": self.workers if self.in_api else 0,
                "workers_alive": sum(t.is_alive() for t in self._threads), "waiting": self.r.llen(self.KEY),
                "running": self.r.scard("cra:active"), "max_queue": self.max_size, "processed": self.processed,
                "workers_in_api": self.in_api}

    def healthy(self) -> bool:
        try:
            return bool(self.r.ping())
        except Exception:  # noqa: BLE001
            return False

    # live events for jobs run by another process
    def push_event(self, job_id: str, ev: dict) -> None:
        import json
        key = f"cra:events:{job_id}"
        self.r.rpush(key, json.dumps(ev, default=str))
        self.r.expire(key, 86400)

    def events(self, job_id: str, start: int) -> list[dict]:
        import json
        return [json.loads(x) for x in self.r.lrange(f"cra:events:{job_id}", start, -1)]

    def request_cancel(self, job_id: str) -> None:
        self.r.set(f"cra:cancel:{job_id}", "1", ex=86400)

    def cancel_requested(self, job_id: str) -> bool:
        return bool(self.r.exists(f"cra:cancel:{job_id}"))


def wait_until(pred: Callable[[], bool], timeout: float, step: float = 0.05) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()
