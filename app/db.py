"""Database layer: SQLAlchemy models, engine and Alembic migrations.

SQLite (one file, nothing to install) is the default. Set DATABASE_URL to use Postgres, e.g.
postgresql+psycopg://user:pass@localhost:5432/codereview (needs `pip install "psycopg[binary]"`).
The schema is created and upgraded by Alembic (`migrations/`); on first use the app runs
`alembic upgrade head` itself unless DB_AUTO_MIGRATE=false.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import (
    BigInteger,
    Boolean,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.config import get_settings

ROOT = Path(__file__).resolve().parent.parent


class Base(DeclarativeBase):
    pass


class ReviewRow(Base):
    """One review job. `review` keeps the full Review JSON; the child tables hold queryable copies."""
    __tablename__ = "reviews"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    created: Mapped[float | None] = mapped_column(Float, index=True)
    source: Mapped[str | None] = mapped_column(String(200))
    filename: Mapped[str | None] = mapped_column(String(300))
    risk: Mapped[str | None] = mapped_column(String(16))
    comments: Mapped[int | None] = mapped_column(Integer, default=0)       # findings shown (never the rejected ones)
    seconds: Mapped[float | None] = mapped_column(Float, default=0)
    status: Mapped[str | None] = mapped_column(String(16), index=True)    # queued | running | done | error | cancelled
    code: Mapped[str | None] = mapped_column(Text)
    review: Mapped[str | None] = mapped_column(Text)
    updated: Mapped[float | None] = mapped_column(Float)
    language: Mapped[str | None] = mapped_column(String(40))
    mode: Mapped[str | None] = mapped_column(String(16))
    verified: Mapped[int | None] = mapped_column(Integer, default=0)       # confirmed + supported findings
    queue_seconds: Mapped[float | None] = mapped_column(Float, default=0)
    tokens: Mapped[int | None] = mapped_column(Integer, default=0)
    fallbacks: Mapped[int | None] = mapped_column(Integer, default=0)
    cached: Mapped[bool | None] = mapped_column(Boolean, default=False)
    repo_path: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)


def _fk() -> ForeignKey:
    return ForeignKey("reviews.id", ondelete="CASCADE")


class FindingRow(Base):
    __tablename__ = "findings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_id: Mapped[str] = mapped_column(String(40), _fk(), index=True)
    finding_id: Mapped[str] = mapped_column(String(40), default="")
    file: Mapped[str] = mapped_column(String(300), default="")
    line: Mapped[int] = mapped_column(Integer, default=0)
    end_line: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(40), default="")
    severity: Mapped[str] = mapped_column(String(16), default="")
    confidence: Mapped[str] = mapped_column(String(16), default="")
    status: Mapped[str] = mapped_column(String(16), default="", index=True)  # confirmed|supported|unverified|rejected
    agent: Mapped[str] = mapped_column(String(60), default="")
    rule_id: Mapped[str] = mapped_column(String(120), default="")
    cwe: Mapped[str] = mapped_column(String(40), default="")
    owasp: Mapped[str] = mapped_column(String(80), default="")
    message: Mapped[str] = mapped_column(Text, default="")
    evidence: Mapped[str] = mapped_column(Text, default="")
    fix: Mapped[str] = mapped_column(Text, default="")
    reason: Mapped[str] = mapped_column(Text, default="")       # why a finding was rejected / removed


class AgentExecutionRow(Base):
    __tablename__ = "agent_executions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_id: Mapped[str] = mapped_column(String(40), _fk(), index=True)
    node: Mapped[str] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(16), default="done")   # done | error | skip
    ms: Mapped[int] = mapped_column(Integer, default=0)
    model: Mapped[str] = mapped_column(String(120), default="")
    calls: Mapped[int] = mapped_column(Integer, default=0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    queued_s: Mapped[float | None] = mapped_column(Float)
    retries: Mapped[int] = mapped_column(Integer, default=0)
    fallbacks: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")


class TestResultRow(Base):
    __test__ = False
    __tablename__ = "test_results"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_id: Mapped[str] = mapped_column(String(40), _fk(), index=True)
    name: Mapped[str] = mapped_column(String(300))
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    outcome: Mapped[str] = mapped_column(String(30), default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")


class PatchRow(Base):
    __tablename__ = "patches"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_id: Mapped[str] = mapped_column(String(40), _fk(), index=True)
    fix_id: Mapped[str] = mapped_column(String(40))
    finding_id: Mapped[str] = mapped_column(String(40), default="")
    status: Mapped[str] = mapped_column(String(16), default="unverified")   # verified | failed | unverified
    approval: Mapped[str] = mapped_column(String(16), default="pending")   # pending | approved | rejected
    regression_risk: Mapped[str] = mapped_column(String(16), default="")
    iterations: Mapped[int] = mapped_column(Integer, default=0)
    model: Mapped[str] = mapped_column(String(120), default="")
    diff: Mapped[str] = mapped_column(Text, default="")


class ApprovalRow(Base):
    __tablename__ = "approvals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_id: Mapped[str] = mapped_column(String(40), _fk(), index=True)
    fix_id: Mapped[str] = mapped_column(String(40))
    decision: Mapped[str] = mapped_column(String(16))
    note: Mapped[str] = mapped_column(Text, default="")
    actor: Mapped[str] = mapped_column(String(80), default="")
    created: Mapped[float] = mapped_column(Float, default=time.time)


class FeedbackRow(Base):
    __tablename__ = "feedback"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_id: Mapped[str] = mapped_column(String(40), _fk(), index=True)
    finding_id: Mapped[str] = mapped_column(String(40))   # "" for a missed vulnerability
    # accept | reject | false_positive | severity_change | missed_vulnerability
    verdict: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(16), default="")
    note: Mapped[str] = mapped_column(Text, default="")
    actor: Mapped[str] = mapped_column(String(80), default="")
    created: Mapped[float] = mapped_column(Float, default=time.time)
    line: Mapped[int | None] = mapped_column(Integer, nullable=True)       # missed vulnerability location
    end_line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    category: Mapped[str | None] = mapped_column(String(40), nullable=True)
    finding: Mapped[str | None] = mapped_column(Text, nullable=True)      # JSON snapshot of the finding


class AuditRow(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created: Mapped[float] = mapped_column(Float, default=time.time, index=True)
    actor: Mapped[str] = mapped_column(String(80), default="")
    action: Mapped[str] = mapped_column(String(60))
    target: Mapped[str] = mapped_column(String(120), default="")
    detail: Mapped[str] = mapped_column(Text, default="")


class DeliveryRow(Base):
    """GitHub webhook deliveries already handled (X-GitHub-Delivery), so a redelivery does not review twice."""
    __tablename__ = "webhook_deliveries"
    delivery_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    event: Mapped[str] = mapped_column(String(40), default="")
    created: Mapped[float] = mapped_column(Float, default=time.time)


class TeamMemoryRow(Base):
    """A decision made in a pull request comment (app/team_memory.py)."""
    __tablename__ = "team_memory"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    repo: Mapped[str] = mapped_column(String(200), index=True)
    kind: Mapped[str] = mapped_column(String(20))                          # finding | rule | instruction
    key: Mapped[str] = mapped_column(String(200))                          # fingerprint, rule id, or hash of the text
    title: Mapped[str] = mapped_column(Text, default="")
    note: Mapped[str] = mapped_column(Text, default="")
    actor: Mapped[str] = mapped_column(String(80), default="")
    source: Mapped[str] = mapped_column(String(300), default="")
    created: Mapped[float] = mapped_column(Float, default=time.time)


class PullStateRow(Base):
    """Automatic reviews of a pull request can be paused."""
    __tablename__ = "pull_state"
    key: Mapped[str] = mapped_column(String(220), primary_key=True)        # owner/repo#number
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    actor: Mapped[str] = mapped_column(String(80), default="")
    updated: Mapped[float] = mapped_column(Float, default=time.time)


class PullReviewRow(Base):
    """The last review of a pull request (app/pr_state.py): for questions about it, and to work out its check again."""
    __tablename__ = "pull_reviews"
    key: Mapped[str] = mapped_column(String(220), primary_key=True)        # owner/repo#number
    repo: Mapped[str] = mapped_column(String(200), index=True)
    number: Mapped[int] = mapped_column(Integer)
    sha: Mapped[str] = mapped_column(String(64), default="")
    author: Mapped[str] = mapped_column(String(80), default="")
    title: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(String(300), default="")
    check_kind: Mapped[str] = mapped_column(String(10), default="")        # check | status | ""
    check_id: Mapped[int] = mapped_column(BigInteger, default=0)
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    risk_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    state: Mapped[str] = mapped_column(String(20), default="open")         # open | merged | closed
    policy: Mapped[str] = mapped_column(Text, default="{}")                # JSON: threshold, merge policy, failed checks
    record: Mapped[str] = mapped_column(Text, default="{}")                # JSON: core/review_store.py
    created: Mapped[float] = mapped_column(Float, default=time.time)
    updated: Mapped[float] = mapped_column(Float, default=time.time, index=True)


class FindingHistoryRow(Base):
    """A finding of a pull request and what became of it (core/post_merge.py)."""
    __tablename__ = "finding_history"
    __table_args__ = (UniqueConstraint("repo", "number", "fingerprint", name="uq_finding_history"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    repo: Mapped[str] = mapped_column(String(200), index=True)
    number: Mapped[int] = mapped_column(Integer)
    fingerprint: Mapped[str] = mapped_column(String(16))
    finding_id: Mapped[str] = mapped_column(String(16), default="")
    path: Mapped[str] = mapped_column(String(500), default="")
    line: Mapped[int] = mapped_column(Integer, default=0)
    severity: Mapped[str] = mapped_column(String(12), default="")
    category: Mapped[str] = mapped_column(String(40), default="")
    rule: Mapped[str] = mapped_column(String(120), default="")
    title: Mapped[str] = mapped_column(Text, default="")
    message: Mapped[str] = mapped_column(Text, default="")
    code: Mapped[str] = mapped_column(Text, default="")                    # the line the finding is on
    around: Mapped[str] = mapped_column(String(64), default="")            # hash of the function around it
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    author: Mapped[str] = mapped_column(String(80), default="")
    sha: Mapped[str] = mapped_column(String(64), default="")
    outcome: Mapped[str] = mapped_column(String(12), default="open")       # open | fixed | as_is | unclear | dismissed | closed | resolved
    decided_by: Mapped[str] = mapped_column(String(80), default="")
    first_seen: Mapped[float] = mapped_column(Float, default=time.time, index=True)
    last_seen: Mapped[float] = mapped_column(Float, default=time.time)
    merged: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    ticket: Mapped[str] = mapped_column(String(300), default="")


class RatingRow(Base):
    """Whether a finding helped (core/feedback.py)."""
    __tablename__ = "ratings"
    __table_args__ = (UniqueConstraint("repo", "fingerprint", "actor", name="uq_rating"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    repo: Mapped[str] = mapped_column(String(200), index=True)
    fingerprint: Mapped[str] = mapped_column(String(16))
    pattern: Mapped[str] = mapped_column(String(200), default="")
    category: Mapped[str] = mapped_column(String(40), default="")
    severity: Mapped[str] = mapped_column(String(12), default="")
    title: Mapped[str] = mapped_column(Text, default="")
    path: Mapped[str] = mapped_column(String(500), default="")
    good: Mapped[bool] = mapped_column(Boolean, default=False)
    actor: Mapped[str] = mapped_column(String(80), default="")
    created: Mapped[float] = mapped_column(Float, default=time.time)


class UserRow(Base):
    """A person (app/accounts.py)."""
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    name: Mapped[str | None] = mapped_column(String(120), default="")
    role: Mapped[str] = mapped_column(String(12), default="viewer")
    password: Mapped[str | None] = mapped_column(String(200))              # scrypt; None: single sign-on only
    provider: Mapped[str | None] = mapped_column(String(12))
    subject: Mapped[str | None] = mapped_column(String(300))               # who the identity provider says this is
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created: Mapped[float | None] = mapped_column(Float, default=time.time)
    last_login: Mapped[float | None] = mapped_column(Float)


class SessionRow(Base):
    __tablename__ = "sessions"
    hash: Mapped[str] = mapped_column(String(64), primary_key=True)        # of the cookie; the cookie itself is not stored
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created: Mapped[float | None] = mapped_column(Float, default=time.time)
    expires: Mapped[float | None] = mapped_column(Float, index=True)


class ApiTokenRow(Base):
    __tablename__ = "api_tokens"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str | None] = mapped_column(String(80))
    created: Mapped[float | None] = mapped_column(Float, default=time.time)
    last_used: Mapped[float | None] = mapped_column(Float)


class OrgSettingRow(Base):
    __tablename__ = "org_settings"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)
    updated: Mapped[float | None] = mapped_column(Float, default=time.time)
    updated_by: Mapped[str | None] = mapped_column(String(254))


class StoredKeyRow(Base):
    """A key of a model provider or a ticket system, encrypted."""
    __tablename__ = "stored_keys"
    name: Mapped[str] = mapped_column(String(60), primary_key=True)
    locked: Mapped[str] = mapped_column(Text)
    hint: Mapped[str | None] = mapped_column(String(8))                    # the last characters
    updated: Mapped[float | None] = mapped_column(Float, default=time.time)
    updated_by: Mapped[str | None] = mapped_column(String(254))


# ---------------- engine ----------------

_engines: dict[str, Engine] = {}
_sessions: dict[str, sessionmaker] = {}
_migrated: set[str] = set()
_lock = threading.Lock()


def is_sqlite(url: str | None = None) -> bool:
    return (url or get_settings().database_url).startswith("sqlite")


def _make_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        path = url.split("///", 1)[-1]
        if path and path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        eng = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30}, future=True)

        @event.listens_for(eng, "connect")
        def _pragmas(dbapi_conn, _record):  # cascade deletes need foreign keys on in SQLite
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()
        return eng
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5, future=True)


def engine(url: str | None = None) -> Engine:
    url = url or get_settings().database_url
    with _lock:
        if url not in _engines:
            _engines[url] = _make_engine(url)
            _sessions[url] = sessionmaker(bind=_engines[url], expire_on_commit=False, future=True)
    if url not in _migrated:
        migrate(url)
    return _engines[url]


def migrate(url: str | None = None) -> None:
    """`alembic upgrade head` for this database (idempotent). Without auto-migrate, tables must already exist."""
    url = url or get_settings().database_url
    with _lock:
        if url in _migrated:
            return
        if get_settings().db_auto_migrate:
            from alembic import command
            from alembic.config import Config
            cfg = Config(str(ROOT / "alembic.ini"))
            cfg.set_main_option("script_location", str(ROOT / "migrations"))
            cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
            cfg.attributes["engine"] = _engines.get(url)
            command.upgrade(cfg, "head")
        _migrated.add(url)


@contextmanager
def session(url: str | None = None) -> Iterator[Session]:
    engine(url)
    s = _sessions[url or get_settings().database_url]()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def ping() -> tuple[bool, str]:
    """Readiness check: can we reach the database and is the schema at the latest migration?"""
    try:
        with engine().connect() as c:
            c.execute(text("SELECT 1"))
            ver = c.execute(text("SELECT version_num FROM alembic_version")).scalar()
        return True, f"ok (migration {ver})"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:200]}"


def reset_for_tests() -> None:
    with _lock:
        for e in _engines.values():
            e.dispose()
        _engines.clear()
        _sessions.clear()
        _migrated.clear()
