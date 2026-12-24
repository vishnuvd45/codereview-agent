"""CSV exports of account data.

Short ranges are streamed straight to the browser. Long ranges become a background job
that writes a file, which can be downloaded for a week. All days are UTC days.
"""
import csv
import io
import logging
import os
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from flask import Blueprint, Response, abort, g, jsonify, request, send_file
from sqlalchemy import func, select, text, update

from app.auth import require_permission
from app.db import SessionLocal, engine
from app.exports.models import ExportJob
from app.queue import QueueUnavailable, enqueue

logger = logging.getLogger(__name__)

bp = Blueprint("exports", __name__, url_prefix="/exports")

EXPORT_DIR = Path(os.environ.get("EXPORT_DIR", "/var/lib/app/exports"))
ROWS_PER_CHUNK = 500
MAX_STREAM_DAYS = 31
MAX_JOB_DAYS = 366
MAX_ACTIVE_JOBS = 5
JOB_TIMEOUT = timedelta(hours=1)
STALE_AFTER = timedelta(hours=6)
RETENTION = timedelta(days=7)

# Spreadsheets run a text cell as a formula when it starts with one of these.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


@dataclass(frozen=True)
class Dataset:
    """What can be exported from one table, and in which order."""

    table: str
    columns: tuple[str, ...]
    date_column: str
    sorts: Mapping[str, str]


DATASETS: Mapping[str, Dataset] = {
    "orders": Dataset(
        table="orders",
        columns=("id", "number", "customer_name", "status", "total_cents", "created_at"),
        date_column="created_at",
        sorts={
            "newest": "created_at DESC, id DESC",
            "oldest": "created_at, id",
            "largest": "total_cents DESC, id DESC",
        },
    ),
    "customers": Dataset(
        table="customers",
        columns=("id", "full_name", "email", "city", "signed_up_at"),
        date_column="signed_up_at",
        sorts={"newest": "signed_up_at DESC, id DESC", "name": "full_name, id"},
    ),
}


@dataclass(frozen=True)
class ExportSpec:
    """A validated request. The dataset and sort are keys of DATASETS and its sorts."""

    account_id: int
    dataset: str
    first_day: date
    last_day: date
    sort: str

    @property
    def filename(self) -> str:
        return f"{self.dataset}_{self.first_day}_{self.last_day}.csv"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_spec(account_id: int, dataset: str, values: Mapping, max_days: int) -> ExportSpec:
    """Validate user input, or answer 404 for an unknown dataset and 400 for the rest."""
    definition = DATASETS.get(dataset)
    if definition is None:
        abort(404, "Unknown dataset")
    sort = str(values.get("sort", "newest"))
    if sort not in definition.sorts:
        abort(400, "Unknown sort order")
    try:
        first_day = date.fromisoformat(str(values.get("from", "")))
        last_day = date.fromisoformat(str(values.get("to", "")))
    except ValueError:
        abort(400, "from and to must be dates such as 2025-03-31")

    # Both days count, so a range of a single day is one day long.
    days = (last_day - first_day).days + 1
    if days < 1 or days > max_days:
        abort(400, f"The range must cover 1 to {max_days} days")
    # In some time zones it is already tomorrow.
    if last_day > _utcnow().date() + timedelta(days=1):
        abort(400, "The range ends in the future")
    return ExportSpec(account_id, dataset, first_day, last_day, sort)


def _cell(value: object) -> object:
    """Format one value. Only text can carry a formula, so numbers keep their sign."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str) and value.startswith(FORMULA_PREFIXES):
        return "'" + value
    return value


def _csv_chunks(spec: ExportSpec) -> Iterator[str]:
    """Yield the file piece by piece.

    The generator runs after the view has returned, so it opens its own connection and
    reads nothing from the request.
    """
    definition = DATASETS[spec.dataset]
    query = text(
        f"SELECT {', '.join(definition.columns)} FROM {definition.table}"
        f" WHERE account_id = :account_id"
        f" AND {definition.date_column} >= :start AND {definition.date_column} < :end"
        f" ORDER BY {definition.sorts[spec.sort]}"
    )
    params = {
        "account_id": spec.account_id,
        "start": datetime.combine(spec.first_day, time.min, timezone.utc),
        "end": datetime.combine(spec.last_day + timedelta(days=1), time.min, timezone.utc),
    }

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    buffer.write("\ufeff")  # lets Excel recognize UTF-8
    writer.writerow(definition.columns)
    yield buffer.getvalue()

    with engine.connect().execution_options(yield_per=ROWS_PER_CHUNK) as connection:
        for rows in connection.execute(query, params).partitions():
            buffer.seek(0)
            buffer.truncate()
            writer.writerows([_cell(value) for value in row] for row in rows)
            yield buffer.getvalue()


def _file_path(job_id: str) -> Path:
    """Job ids are made by the server and looked up in the table before they get here."""
    return EXPORT_DIR / f"{job_id}.csv"


def _load_job(db, job_id: str) -> ExportJob:
    """Load a job of the current account, or answer 404."""
    job = db.scalars(
        select(ExportJob).where(ExportJob.id == job_id, ExportJob.account_id == g.account_id)
    ).one_or_none()
    if job is None:
        abort(404, "Export not found")
    return job


def _job_json(job: ExportJob) -> dict:
    return {
        "id": job.id,
        "dataset": job.dataset,
        "from": job.first_day.isoformat(),
        "to": job.last_day.isoformat(),
        "status": job.status,
        "expires_at": job.expires_at.isoformat() if job.expires_at else None,
    }


@bp.get("/<dataset>.csv")
@require_permission("exports")
def stream_export(dataset: str) -> Response:
    """Send a short range directly."""
    spec = _parse_spec(g.account_id, dataset, request.args, MAX_STREAM_DAYS)
    response = Response(_csv_chunks(spec), mimetype="text/csv")
    response.headers["Content-Disposition"] = f'attachment; filename="{spec.filename}"'
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.post("/jobs")
@require_permission("exports")
def create_job():
    """Queue a long range. The answer has the id to poll."""
    payload = request.get_json()
    if not isinstance(payload, dict):
        abort(400, "Send a JSON object")
    spec = _parse_spec(g.account_id, str(payload.get("dataset", "")), payload, MAX_JOB_DAYS)

    with SessionLocal() as db:
        # A courtesy limit. Two requests at the same moment may both pass, which is fine.
        active = db.scalar(
            select(func.count())
            .select_from(ExportJob)
            .where(
                ExportJob.account_id == spec.account_id,
                ExportJob.status.in_(("queued", "running")),
            )
        )
        if active >= MAX_ACTIVE_JOBS:
            abort(429, "Wait until your running exports are finished")

        job = ExportJob(
            id=uuid.uuid4().hex,
            account_id=spec.account_id,
            dataset=spec.dataset,
            first_day=spec.first_day,
            last_day=spec.last_day,
            sort=spec.sort,
            status="queued",
            created_at=_utcnow(),
        )
        db.add(job)
        # The worker must be able to see the row, so commit before the job is queued.
        db.commit()
        try:
            enqueue(
                "app.exports.views.run_export",
                job.id,
                timeout_seconds=int(JOB_TIMEOUT.total_seconds()),
            )
        except QueueUnavailable:
            logger.exception("Export %s could not be queued", job.id)
            job.status = "failed"
            db.commit()
            abort(503, "Exports are not available right now")
        return jsonify(_job_json(job)), 202


@bp.get("/jobs/<job_id>")
@require_permission("exports")
def get_job(job_id: str):
    """Report the state of a background export."""
    with SessionLocal() as db:
        return jsonify(_job_json(_load_job(db, job_id)))


@bp.get("/jobs/<job_id>/file")
@require_permission("exports")
def download_job(job_id: str):
    """Send the finished file while it is kept."""
    with SessionLocal() as db:
        job = _load_job(db, job_id)
    if job.status != "ready" or job.expires_at <= _utcnow():
        abort(404, "This file is not available")
    name = f"{job.dataset}_{job.first_day}_{job.last_day}.csv"
    return send_file(_file_path(job.id), mimetype="text/csv", as_attachment=True, download_name=name)


def run_export(job_id: str) -> None:
    """Worker task: write the file of one job.

    The queue can deliver a task twice. Only the delivery that moves the row from queued
    to running does the work.
    """
    with SessionLocal() as db:
        claimed = db.execute(
            update(ExportJob)
            .where(ExportJob.id == job_id, ExportJob.status == "queued")
            .values(status="running")
        )
        db.commit()
        if claimed.rowcount == 0:
            return

        job = db.get(ExportJob, job_id)
        spec = ExportSpec(job.account_id, job.dataset, job.first_day, job.last_day, job.sort)
        db.commit()  # no open transaction while the file is written

        final_path = _file_path(job_id)
        partial_path = final_path.with_suffix(".part")
        try:
            with partial_path.open("w", encoding="utf-8", newline="") as handle:
                for chunk in _csv_chunks(spec):
                    handle.write(chunk)
            os.replace(partial_path, final_path)
            job.status = "ready"
            job.expires_at = _utcnow() + RETENTION
            db.commit()
        except Exception:
            db.rollback()
            partial_path.unlink(missing_ok=True)
            final_path.unlink(missing_ok=True)
            job.status = "failed"
            db.commit()
            raise  # the worker logs it


def purge_exports() -> int:
    """Hourly task: delete expired files and give up on jobs whose worker died."""
    now = _utcnow()
    with SessionLocal() as db:
        db.execute(
            update(ExportJob)
            .where(
                ExportJob.status.in_(("queued", "running")),
                ExportJob.created_at < now - STALE_AFTER,
            )
            .values(status="failed")
        )
        db.commit()

        expired = db.scalars(
            select(ExportJob).where(ExportJob.status == "ready", ExportJob.expires_at <= now)
        ).all()
        for job in expired:
            # A file that is already gone must not keep the row from being updated.
            _file_path(job.id).unlink(missing_ok=True)
            job.status = "expired"
        db.commit()
    return len(expired)
