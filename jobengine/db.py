"""SQLite models (sqlmodel) and a small versioned migration runner."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path

from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlmodel import Field, Session, SQLModel, create_engine, select

from .config import DATA_DIR


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class Status(StrEnum):
    discovered = "discovered"
    filtered_out = "filtered_out"
    scored = "scored"
    tailored = "tailored"
    ready = "ready"
    needs_input = "needs_input"
    needs_human = "needs_human"
    approved = "approved"
    rejected = "rejected"
    applied = "applied"
    failed = "failed"
    response = "response"
    interview = "interview"
    offer = "offer"
    closed = "closed"


class Job(SQLModel, table=True):
    __tablename__ = "jobs"
    id: int | None = Field(default=None, primary_key=True)
    site: str = Field(index=True)
    source_url: str = Field(index=True)
    apply_url: str | None = None
    external_id: str | None = Field(default=None, index=True)
    company: str
    client_company: str | None = None
    is_agency: bool = False
    title: str
    location: str | None = None
    location_bucket: str | None = None  # primary | restricted:<bucket> | unknown
    remote_type: str | None = None  # remote | hybrid | onsite | unknown
    salary_min: float | None = None  # base salary only
    salary_max: float | None = None
    currency: str | None = None
    period: str | None = None  # year | month | hour
    bonus_text: str | None = None
    equity_text: str | None = None
    offers_sponsorship: bool | None = None
    offers_relocation: bool | None = None
    description: str | None = None
    posted_at: dt.datetime | None = None
    discovered_at: dt.datetime = Field(default_factory=utcnow)
    last_seen_at: dt.datetime = Field(default_factory=utcnow)
    is_active: bool = True  # false once the posting disappears / expires
    dedupe_key: str | None = Field(default=None, index=True)
    duplicate_of: int | None = Field(default=None, foreign_key="jobs.id")
    filter_reasons_json: str = "[]"
    flags_json: str = "[]"  # e.g. salary_not_listed, stale, restricted_location


class Score(SQLModel, table=True):
    __tablename__ = "scores"
    id: int | None = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="jobs.id", index=True)
    total: int
    seniority: int
    skills: int
    compensation: int
    location: int
    ai_code: int
    company: int
    eligible: bool = True  # hard eligibility overrides the number
    reasons_json: str = "{}"
    gaps_json: str = "[]"  # missing skills / eligibility requirements
    portfolio_json: str = "[]"  # recommended portfolio projects
    model: str
    created_at: dt.datetime = Field(default_factory=utcnow)


class Application(SQLModel, table=True):
    __tablename__ = "applications"
    id: int | None = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="jobs.id", index=True, unique=True)
    status: str = Field(default=Status.discovered, index=True)
    resume_path: str | None = None
    cover_path: str | None = None
    prefill_screenshot: str | None = None
    confirm_screenshot: str | None = None
    flagged_questions_json: str = "[]"
    approved_at: dt.datetime | None = None
    applied_at: dt.datetime | None = None
    follow_up_at: dt.datetime | None = None
    notes: str | None = None


class EventLog(SQLModel, table=True):
    """Append-only audit log. Never updated or deleted (enforced by SQLite triggers)."""

    __tablename__ = "events"
    id: int | None = Field(default=None, primary_key=True)
    application_id: int | None = Field(default=None, foreign_key="applications.id", index=True)
    ts: dt.datetime = Field(default_factory=utcnow)
    type: str
    detail: str = ""


class CompanyCandidate(SQLModel, table=True):
    """Companies seen in job sources but not yet in config/companies.yaml (review, then promote)."""

    __tablename__ = "company_candidates"
    id: int | None = Field(default=None, primary_key=True)
    name: str
    ats: str
    slug: str = Field(index=True)
    seen_via: str
    first_seen_at: dt.datetime = Field(default_factory=utcnow)
    promoted: bool = False


class QuestionBank(SQLModel, table=True):
    """Every question met on an application form, with the answer to reuse next time.

    kind: fact (answered from your profile, reused at once) | sensitive (salary, visa, consent, personal…:
    reused only after you confirm it once) | essay (company-specific; drafted fresh each time, never reused).
    status: approved (reuse) | pending (waiting for you in the dashboard)."""

    __tablename__ = "question_bank"
    id: int | None = Field(default=None, primary_key=True)
    key: str = Field(index=True)
    question: str
    answer: str | None = None
    kind: str = "fact"
    status: str = Field(default="approved", index=True)
    source: str = ""
    options_json: str = "[]"
    times_used: int = 0
    first_job_id: int | None = None
    last_job_id: int | None = None
    created_at: dt.datetime = Field(default_factory=utcnow)
    updated_at: dt.datetime = Field(default_factory=utcnow)


class SchemaVersion(SQLModel, table=True):
    __tablename__ = "schema_version"
    version: int = Field(primary_key=True)
    applied_at: dt.datetime = Field(default_factory=utcnow)


# ---------- migrations ----------
def _m1_initial(engine: Engine) -> None:
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events "
                "BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;"
            )
        )
        conn.execute(
            text(
                "CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events "
                "BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;"
            )
        )


def _m2_question_bank(engine: Engine) -> None:
    QuestionBank.__table__.create(engine, checkfirst=True)


MIGRATIONS: list[Callable[[Engine], None]] = [_m1_initial, _m2_question_bank]


def get_engine(path: Path | None = None) -> Engine:
    import os

    path = path or Path(os.environ.get("JOBENGINE_DB") or DATA_DIR / "jobengine.db")   # JOBENGINE_DB: test copies
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{path.as_posix()}")

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    return engine


def migrate(engine: Engine) -> int:
    """Apply pending migrations; return the resulting schema version."""
    SchemaVersion.__table__.create(engine, checkfirst=True)
    with Session(engine) as s:
        done = {v.version for v in s.exec(select(SchemaVersion)).all()}
    for i, m in enumerate(MIGRATIONS, start=1):
        if i not in done:
            m(engine)
            with Session(engine) as s:
                s.add(SchemaVersion(version=i))
                s.commit()
    return len(MIGRATIONS)


def log_event(
    session: Session, type_: str, detail: dict | str = "", application_id: int | None = None
) -> None:
    if not isinstance(detail, str):
        detail = json.dumps(detail, default=str)
    session.add(EventLog(application_id=application_id, type=type_, detail=detail))


# Statuses only the owner can set, via the review CLI (rule R2).
OWNER_ONLY_STATUSES = {Status.approved, Status.rejected}


def set_status(
    session: Session, app: Application, new: Status, *, by_owner: bool = False, detail: str = ""
) -> None:
    if new in OWNER_ONLY_STATUSES and not by_owner:
        raise PermissionError(f"status '{new}' can only be set by the owner through the review step")
    old = app.status
    app.status = new
    if new == Status.approved:
        app.approved_at = utcnow()
    session.add(app)
    session.flush()
    log_event(session, "status_change", {"from": old, "to": str(new), "detail": detail}, app.id)
