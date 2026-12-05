"""Runs reviews in background threads and keeps their live events for the web UI."""
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field

from app import store
from core.graph import Cancelled, Options, run_review
from core.llm import LLMError

log = logging.getLogger(__name__)
MAX_KEEP = 50  # finished runs kept in memory (history lives in SQLite)


@dataclass
class Run:
    id: str
    filename: str
    code: str
    repo_dir: str | None
    mode: str = "standard"
    events: list[dict] = field(default_factory=list)
    status: str = "running"  # running | done | error | cancelled
    review: dict | None = None
    cancel: bool = False
    finished: float = 0.0


class RunManager:
    def __init__(self):
        self.runs: dict[str, Run] = {}
        self.lock = threading.Lock()

    def start(self, filename: str, code: str, repo_dir: str | None = None, mode: str = "standard") -> Run:
        run = Run(id=uuid.uuid4().hex[:12], filename=filename, code=code, repo_dir=repo_dir, mode=mode)
        with self.lock:
            self.runs[run.id] = run
            self._trim()
        threading.Thread(target=self._work, args=(run,), daemon=True).start()
        return run

    def get(self, run_id: str) -> Run | None:
        return self.runs.get(run_id)

    def cancel(self, run_id: str) -> bool:
        run = self.runs.get(run_id)
        if run and run.status == "running":
            run.cancel = True
            return True
        return False

    def _work(self, run: Run) -> None:
        emit = run.events.append
        try:
            review = run_review(run.filename, run.code, repo_dir=run.repo_dir, emit=emit,
                                cancelled=lambda: run.cancel, options=Options(mode=run.mode))
            run.review = review.model_dump()
            run.status = "done"
            emit({"type": "result", "review": run.review})
            store.save(run.id, "web", run.filename, run.code, "done", review)
        except Cancelled:
            run.status = "cancelled"
            emit({"type": "end", "status": "cancelled", "msg": "Review stopped."})
        except LLMError as e:
            run.status = "error"
            emit({"type": "end", "status": "error", "msg": str(e)})
        except Exception as e:  # noqa: BLE001
            log.exception("review %s failed", run.id)
            run.status = "error"
            emit({"type": "end", "status": "error", "msg": f"Review failed: {e}"})
        finally:
            run.finished = time.time()

    def _trim(self) -> None:
        done = sorted((r for r in self.runs.values() if r.status != "running"), key=lambda r: r.finished)
        for r in done[:-MAX_KEEP]:
            self.runs.pop(r.id, None)


manager = RunManager()
