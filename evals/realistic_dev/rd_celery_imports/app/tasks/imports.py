"""Background tasks that import customer files.

An account uploads either one CSV file or a ZIP archive with a CSV and the
documents that belong to the customers. The upload endpoint stores the file in
the bucket, inserts a row in `imports` with status 'running' and queues one of
the tasks below.
"""
import csv
import logging
import os
import re
import shutil
import tempfile
import zipfile

import psycopg2
import requests
from celery import shared_task

from app import mailer, storage
from app.config import PARTNER_FEEDS
from app.db import pool

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_UNPACKED_BYTES = 500 * 1024 * 1024
MAX_ARCHIVE_FILES = 2_000
REQUIRED_COLUMNS = {"external_id", "email", "name"}
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

UPSERT_CUSTOMER = """
    INSERT INTO customers (account_id, external_id, email, name)
    VALUES (%s, %s, %s, %s)
    ON CONFLICT (account_id, external_id)
    DO UPDATE SET email = EXCLUDED.email, name = EXCLUDED.name
    RETURNING (xmax = 0) AS created
"""


class ImportRejected(Exception):
    """The file cannot be imported; the text is shown to the account."""


def _load_import(conn, import_id):
    """Return (account_id, storage_key) of an import."""
    with conn.cursor() as cur:
        cur.execute("SELECT account_id, storage_key FROM imports WHERE id = %s", (import_id,))
        row = cur.fetchone()
    if row is None:
        raise ImportRejected("Import does not exist")
    return row


def _set_status(import_id, status, message=None, imported=None):
    """Record the outcome in a transaction of its own."""
    conn = pool.getconn()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE imports SET status = %s, message = %s, imported = %s,"
                " updated_at = now() WHERE id = %s",
                (status, message, imported, import_id),
            )
    finally:
        pool.putconn(conn)


def _fetch_upload(storage_key, path):
    """Copy an upload from the bucket to a local file, refusing oversized ones."""
    if storage.size_of(storage_key) > MAX_UPLOAD_BYTES:
        raise ImportRejected("File is larger than 50 MB")
    storage.download_to(storage_key, path)


def _read_customers(path):
    """Yield (external_id, email, name) for every row, checking each one."""
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        try:
            missing = REQUIRED_COLUMNS - set(reader.fieldnames or [])
            if missing:
                raise ImportRejected("Missing columns: " + ", ".join(sorted(missing)))
            for row in reader:
                external_id = (row["external_id"] or "").strip()
                email = (row["email"] or "").strip().lower()
                name = (row["name"] or "").strip()
                if not external_id or len(email) > 254 or not EMAIL_RE.fullmatch(email):
                    raise ImportRejected(f"Line {reader.line_num}: invalid id or email")
                yield external_id, email, name
        except (UnicodeDecodeError, csv.Error) as exc:
            raise ImportRejected("File is not a valid UTF-8 CSV") from exc


def _unpack(archive_path, target_dir):
    """Unpack an archive below target_dir and return the paths of its files."""
    paths = []
    with zipfile.ZipFile(archive_path) as archive:
        members = [info for info in archive.infolist() if not info.is_dir()]
        if len(members) > MAX_ARCHIVE_FILES:
            raise ImportRejected("Archive has too many files")
        if sum(info.file_size for info in members) > MAX_UNPACKED_BYTES:
            raise ImportRejected("Archive is too large when unpacked")
        for info in members:
            path = os.path.join(target_dir, info.filename)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with archive.open(info) as source, open(path, "wb") as target:
                shutil.copyfileobj(source, target)
            paths.append(path)
    return paths


@shared_task(bind=True, max_retries=5, default_retry_delay=60)
def import_customers(self, import_id):
    """Import one CSV file. All rows are stored in one transaction or none."""
    conn = pool.getconn()
    imported = 0
    rejected = None
    try:
        account_id, storage_key = _load_import(conn, import_id)
        with tempfile.TemporaryDirectory(prefix="import-") as workdir:
            path = os.path.join(workdir, "customers.csv")
            _fetch_upload(storage_key, path)
            with conn.cursor() as cur:
                for external_id, email, name in _read_customers(path):
                    cur.execute(UPSERT_CUSTOMER, (account_id, external_id, email, name))
                    created = cur.fetchone()[0]
                    if created:
                        mailer.send_welcome(email, name)
                    imported += 1
        conn.commit()
    except ImportRejected as exc:
        conn.rollback()
        rejected = str(exc)
    except psycopg2.OperationalError as exc:
        logger.warning("import %s: database problem, trying again", import_id)
        raise self.retry(exc=exc)
    finally:
        pool.putconn(conn)
    if rejected is not None:
        _set_status(import_id, "failed", message=rejected)
        return
    _set_status(import_id, "done", imported=imported)
    logger.info("import %s finished with %s customers", import_id, imported)


@shared_task
def import_documents(import_id):
    """Unpack a ZIP archive and store its files as documents of the account."""
    conn = pool.getconn()
    try:
        account_id, storage_key = _load_import(conn, import_id)
    except ImportRejected:
        logger.warning("import %s does not exist", import_id)
        return
    finally:
        pool.putconn(conn)

    try:
        with tempfile.TemporaryDirectory(prefix="import-") as workdir:
            archive_path = os.path.join(workdir, "upload.zip")
            _fetch_upload(storage_key, archive_path)
            unpack_dir = os.path.join(workdir, "files")
            paths = _unpack(archive_path, unpack_dir)
            for path in paths:
                name = os.path.relpath(path, unpack_dir)
                storage.upload_from(path, f"documents/{account_id}/{import_id}/{name}")
    except (zipfile.BadZipFile, RuntimeError):
        # RuntimeError covers encrypted members and unknown compression methods.
        _set_status(import_id, "failed", message="File is not a readable ZIP archive")
        return
    except ImportRejected as exc:
        _set_status(import_id, "failed", message=str(exc))
        return
    _set_status(import_id, "done", imported=len(paths))


@shared_task(bind=True, max_retries=3, default_retry_delay=300)
def sync_partner_feed(self, partner, account_id):
    """Fetch the nightly export of a partner and update its customers.

    Partner customers get no welcome mail, the partner writes to them itself.
    """
    url = PARTNER_FEEDS[partner]
    try:
        response = requests.get(url, timeout=(5, 60))
        response.raise_for_status()
    except requests.RequestException as exc:
        raise self.retry(exc=exc)

    with tempfile.TemporaryDirectory(prefix="feed-") as workdir:
        path = os.path.join(workdir, "customers.csv")
        with open(path, "wb") as handle:
            handle.write(response.content)
        conn = pool.getconn()
        try:
            with conn, conn.cursor() as cur:
                for external_id, email, name in _read_customers(path):
                    cur.execute(UPSERT_CUSTOMER, (account_id, external_id, email, name))
        finally:
            pool.putconn(conn)
    logger.info("feed of %s synced for account %s", partner, account_id)


@shared_task
def expire_stuck_imports(max_age_hours=6):
    """Mark imports as failed whose worker went away. Runs every ten minutes."""
    conn = pool.getconn()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id FROM imports WHERE status = 'running'"
            " AND updated_at < now() - make_interval(hours => %s)",
            (max_age_hours,),
        )
        stuck = [row[0] for row in cur.fetchall()]
    if not stuck:
        return 0
    with conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE imports SET status = 'failed', message = 'Import timed out',"
            " updated_at = now() WHERE id = ANY(%s) AND status = 'running'",
            (stuck,),
        )
        expired = cur.rowcount
    pool.putconn(conn)
    logger.warning("expired %s stuck imports", expired)
    return expired
