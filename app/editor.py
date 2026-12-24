"""Reviews for an editor: a file as it is in the editor (saved or not), staged changes, a branch, or everything that is not committed. One at a time,
in this process, with progress and cancel. The result is stored like a review of the command line, so the same chat, dismissals and ratings apply."""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from core import change_source, config_file, cross_repo, dismissals, feedback, gate, indexer, review_store
from core.change_source import ChangeError
from core.code_utils import is_reviewable
from core.graph import Cancelled, Options, run_review, run_static_review
from core.models import Review
from core.pr_reviewer import apply_mute, only_severities, review_change

log = logging.getLogger(__name__)
MODES = ("static", "fast", "standard", "deep")
KEEP = 50


class EditorError(ValueError):
    """A request that cannot be carried out; the message is for the person."""


@dataclass
class Job:
    id: str
    kind: str
    label: str
    status: str = "queued"                         # queued | running | done | error | cancelled
    note: str = "waiting"
    result: dict | None = None
    error: str = ""
    created: float = field(default_factory=time.time)
    stop: threading.Event = field(default_factory=threading.Event)

    def as_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "label": self.label, "status": self.status, "note": self.note, "error": self.error, "seconds": round(time.time() - self.created, 1), "result": self.result}


def folder(root: str) -> str:
    """The folder that is open in the editor."""
    p = Path(root).expanduser()
    if not p.is_absolute() or not p.is_dir():
        raise EditorError(f"not a folder on this machine: {root}")
    return str(p.resolve())


def settings(root: str) -> config_file.ReviewConfig:
    try:
        return config_file.of_folder(config_file.parse(change_source.safe_read(root, config_file.FILENAME) or ""), root)
    except config_file.ConfigError as e:
        raise EditorError(str(e)) from e


def result(record: dict, verdict: dict, notes: list[str], errors: list[str]) -> dict:
    """What the editor shows. Text in it can quote the reviewed code: data, not markup."""
    out = []
    for number, path, f in review_store.findings(record):
        fixes = record["files"][path]["review"]["fixes"]
        fix = next((x for x in fixes if x["finding_id"] == f.id and x["status"] == "verified"), None)
        lines = record["files"][path]["code"].split("\n")
        edits = [{"line": e["line"], "end_line": e["end_line"], "replacement": e["replacement"], "text": "\n".join(lines[e["line"] - 1:e["end_line"]])}
                 for e in (fix["edits"] or [fix])] if fix else []
        out.append({"id": f.id, "number": number, "path": path, "line": f.line, "end_line": f.end_line, "text": lines[f.line - 1] if 0 < f.line <= len(lines) else "", "severity": f.severity, "title": f.title, "message": f.message, "evidence": f.evidence, "status": f.status,
                    "verified": f.status in gate.VERIFIED, "rule": f.rule_id, "cwe": f.cwe, "agent": f.agent, "suggestion": f.idea, "fix": {"edits": edits, "verified_by": fix["verified_by"], "diff": fix["diff"]} if fix else None})
    return {"review_id": record["review_id"], "root": record["root"], "label": record["label"], "mode": record["mode"], "findings": out, "blocked": verdict["blocked"], "summary": gate.describe(verdict), "notes": notes, "errors": errors}


def _say(job: Job) -> Callable[[dict], None]:
    def emit(e: dict) -> None:
        where = f"{e['file']}: " if e.get("file") else ""
        if e["type"] == "file":
            job.note = f"{e['done']} of {e['total']} files"
        elif e["type"] == "node" and e["status"] == "start":
            job.note = f"{where}{e['node'].replace('_', ' ')}"
    return emit


def review_text(job: Job, root: str, path: str, code: str, mode: str) -> dict:
    """One file with the text of the editor."""
    cfg = settings(root)
    learned = feedback.learn(feedback.read(root))
    review = run_static_review(path, code, cfg.slop_detection, cfg.rules) if mode == "static" else run_review(
        path, code, repo_dir=root, emit=_say(job), cancelled=job.stop.is_set,
        options=Options(mode=mode, rules=cfg.rules_for(path), slop=cfg.slop_detection, custom=cfg.rules, feedback=feedback.critic_notes(learned)))
    if mute := dismissals.muter(dismissals.read(root)):
        apply_mute(review, mute, code)
    if learned:
        learned.apply(review)
    review, _ = only_severities(review, config_file.shown_severities(cfg.severity_threshold))
    from app.config import get_settings
    verdict = gate.evaluate(review.findings, cfg.fail_on or get_settings().gate_severity, path=path, policy=cfg.merge_policy)
    return _finish([(review, code)], path, mode, root, verdict, list(cfg.pack_notes), review.errors)


def _finish(reviews: list[tuple[Review, str]], label: str, mode: str, root: str, verdict: dict, notes: list[str], errors: list[str]) -> dict:
    record = review_store.make(reviews, label=label, mode=mode, root=root)
    review_store.keep(record)
    return result(record, verdict, notes, errors)


def default_branch(root: str) -> str:
    """The branch that a branch is compared with: what origin calls its main branch, else main or master."""
    for ref in ("refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/master", "refs/heads/main", "refs/heads/master"):
        try:
            change_source.git(root, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
            return ref.removeprefix("refs/remotes/").removeprefix("refs/heads/")
        except ChangeError:
            continue
    raise EditorError("no main branch found: set codereview.baseBranch")


def review_changes(job: Job, root: str, kind: str, base: str, mode: str) -> dict:
    """staged: what a commit would record. working: everything not committed. branch: this branch since it left `base`."""
    if kind == "branch":
        base = base or default_branch(root)
        start = change_source.git(root, "merge-base", change_source._commit(root, base), "HEAD").strip()
        cs = change_source.from_git(root, start)
        cs.label = f"this branch against {base}"
    else:
        cs = change_source.from_git(root, "HEAD", kind == "staged")
    with cs:
        cfg = settings(root)
        r = review_change(cs, mode="standard" if mode == "static" else mode, static_only=mode == "static", emit=_say(job), cancelled=job.stop.is_set, threshold=cfg.fail_on or None, ignore_patterns=cfg.ignore_patterns,
                          rules_for=cfg.rules_for, severities=config_file.shown_severities(cfg.severity_threshold), checks=cfg.checks, builtin_checks={"tests": "off", **dict(cfg.builtin_checks)},
                          mute=dismissals.muter(dismissals.for_change(cs)), index_store=str(indexer.store_of(cs.root)) if cs.root and not cs.temp else None, slop=cfg.slop_detection, custom=cfg.rules,
                          policy=cfg.merge_policy, learned=feedback.learn(feedback.read(root)), security="scan" if cfg.security_scan else "", cve=cfg.security_cve,
                          services=cfg.cross_repo, services_reach=cross_repo.local_reach(root))
        top = change_source.git(root, "rev-parse", "--show-toplevel").strip()
        return _finish([(x, cs.read(x.filename) or "") for x in r.reviews], r.label, r.mode, top, r.gate, [*r.impact, *r.notes, *cfg.pack_notes], [f"{f.path}: {f.error}" for f in r.files if f.error])


class Jobs:
    """The reviews an editor asked for. A new review of the same thing replaces one that still waits or runs."""

    def __init__(self) -> None:
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="editor")

    def start(self, kind: str, label: str, work: Callable[[Job], dict]) -> Job:
        job = Job(uuid.uuid4().hex[:12], kind, label)
        with self._lock:
            for old in self._jobs.values():
                if old.status in ("queued", "running") and (old.kind, old.label) == (kind, label):
                    old.stop.set()
            self._jobs[job.id] = job
            while len(self._jobs) > KEEP:
                self._jobs.popitem(last=False)
        self._pool.submit(self._run, job, work)
        return job

    def _run(self, job: Job, work: Callable[[Job], dict]) -> None:
        if job.stop.is_set():
            job.status = "cancelled"
            return
        job.status, job.note = "running", "starting"
        try:
            job.result = work(job)
            job.status, job.note = ("cancelled", "") if job.stop.is_set() else ("done", "")
        except Cancelled:
            job.status = "cancelled"
        except (EditorError, ChangeError, config_file.ConfigError) as e:
            job.status, job.error = "error", str(e)
        except Exception as e:
            log.exception("editor review failed")
            job.status, job.error = "error", f"{type(e).__name__}: {str(e)[:300]}"

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None or job.status not in ("queued", "running"):
            return False
        job.stop.set()
        return True


jobs = Jobs()


def reviewable(path: str) -> bool:
    return is_reviewable(path) and not path.startswith(("/", "..")) and ".." not in Path(path).parts
