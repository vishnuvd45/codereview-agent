"""Standalone review worker for JOB_BACKEND=redis.

    JOB_BACKEND=redis REDIS_URL=redis://localhost:6379/0 python -m app.worker

Run the API with REDIS_WORKERS_IN_API=false so only this process takes jobs. Both processes must use the same
database (DATABASE_URL); the worker reads the queued job from it and writes the result back.
"""
import logging
import signal

from app.config import get_settings
from app.jobs import RedisQueue
from app.runs import manager

log = logging.getLogger("codereview-agent.worker")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    s = get_settings()
    if s.job_backend != "redis":
        raise SystemExit("app.worker needs JOB_BACKEND=redis (the in-process queue runs inside the API)")
    q = RedisQueue(manager._work_id, s.redis_url, s.review_workers, s.job_max_queue, in_api=False)
    manager.use_queue(q)
    signal.signal(signal.SIGTERM, lambda *_: q.stop())
    log.info("worker ready: %s, %d review(s) at a time", s.redis_url, s.review_workers)
    q.start_workers()
    while not q._stop.wait(1):
        pass


if __name__ == "__main__":
    main()
