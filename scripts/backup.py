"""Back up the review database (works on Windows, Linux and macOS; no sqlite3 binary needed).

    python scripts/backup.py                 # SQLite (default): consistent online copy -> backups/reviews-<time>.db
    python scripts/backup.py --keep 7        # also delete all but the newest 7 backups
    python scripts/backup.py --postgres      # profile "full": pg_dump inside the compose postgres container

The SQLite copy uses SQLite's online backup API, so it is consistent even while the app is running, and it is
checked with PRAGMA integrity_check. Restore: stop the app, copy the backup over data/reviews.db, start the app.
Postgres restore: see docs/DEPLOYMENT.md.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def sqlite_path() -> Path:
    url = os.getenv("DATABASE_URL", "").strip()
    if url.startswith("sqlite:///"):
        p = Path(url[len("sqlite:///"):])
    elif url:
        raise SystemExit(f"DATABASE_URL is not SQLite ({url.split(':', 1)[0]}); use --postgres")
    else:
        p = Path(os.getenv("DB_PATH", "data/reviews.db"))
    return p if p.is_absolute() else ROOT / p


def backup_sqlite(src: Path, out_dir: Path, stamp: str) -> Path:
    if not src.exists():
        raise SystemExit(f"no database at {src}")
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"reviews-{stamp}.db"
    # closing(): `with sqlite3.connect()` only commits; an unclosed connection keeps the file locked on Windows
    with closing(sqlite3.connect(f"file:{src}?mode=ro", uri=True)) as s, closing(sqlite3.connect(dest)) as d:
        s.backup(d)
    with closing(sqlite3.connect(dest)) as d:
        ok = d.execute("PRAGMA integrity_check").fetchone()[0]
        reviews = d.execute("SELECT count(*) FROM reviews").fetchone()[0] if d.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='reviews'").fetchone() else 0
    if ok != "ok":
        dest.unlink(missing_ok=True)
        raise SystemExit(f"backup failed the integrity check: {ok}")
    print(f"SQLite backup: {dest} ({dest.stat().st_size // 1024} KB, {reviews} reviews, integrity ok)")
    return dest


def backup_postgres(out_dir: Path, stamp: str) -> Path:
    if not shutil.which("docker"):
        raise SystemExit("docker not found. Manual: pg_dump -Fc \"$DATABASE_URL\" > backups/cra.dump")
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"cra-{stamp}.dump"
    cmd = ["docker", "compose", "--profile", "full", "exec", "-T", "postgres", "pg_dump", "-U", "cra", "-d", "cra", "-Fc"]
    with open(dest, "wb") as f:
        r = subprocess.run(cmd, cwd=ROOT, stdout=f, stderr=subprocess.PIPE, timeout=600)
    if r.returncode != 0 or dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        raise SystemExit("pg_dump failed: " + r.stderr.decode(errors="replace")[:300])
    print(f"Postgres backup: {dest} ({dest.stat().st_size // 1024} KB)")
    return dest


def prune(out_dir: Path, keep: int, pattern: str) -> list[Path]:
    files = sorted(out_dir.glob(pattern), key=lambda p: p.name, reverse=True)
    gone = files[keep:]
    for p in gone:
        p.unlink()
    return gone


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Back up the review database")
    ap.add_argument("--postgres", action="store_true", help="dump the compose Postgres (profile full)")
    ap.add_argument("--out", default=str(ROOT / "backups"))
    ap.add_argument("--keep", type=int, default=0, help="keep only the newest N backups (0 = keep all)")
    ap.add_argument("--db", help="SQLite file (default: DATABASE_URL / DB_PATH / data/reviews.db)")
    args = ap.parse_args(argv)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(args.out)
    if args.postgres:
        backup_postgres(out, stamp)
        pattern = "cra-*.dump"
    else:
        backup_sqlite(Path(args.db) if args.db else sqlite_path(), out, stamp)
        pattern = "reviews-*.db"
    if args.keep > 0:
        for p in prune(out, args.keep, pattern):
            print(f"deleted old backup {p.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
