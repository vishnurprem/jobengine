import shutil

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlmodel import Session, select
from typer.testing import CliRunner

from jobengine.cli import app
from jobengine.config import CONFIG_DIR, load_config
from jobengine.db import MIGRATIONS, Application, EventLog, Job, Status, get_engine, log_event, migrate, set_status
from jobengine.submit import assert_submittable

runner = CliRunner()


def test_config_loads_and_validates():
    cfg = load_config()
    assert cfg.profile.name == "Vishnu R Prem"
    assert sum(cfg.targeting.rubric.model_dump().values()) == 100
    # A form answer is only given once the profile marks it confirmed.
    if cfg.form_answers.notice_period is not None:
        assert cfg.profile.availability.notice_period_status == "confirmed"


def _copy_config(tmp_path):
    d = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, d)
    return d


def _edit(path, fn):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    fn(data)
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")


def test_rubric_must_sum_to_100(tmp_path):
    d = _copy_config(tmp_path)
    _edit(d / "targeting.yaml", lambda t: t["rubric"].update(company=10))
    with pytest.raises(ValidationError, match="sum to 100"):
        load_config(d)


def test_per_site_cap_cannot_exceed_10(tmp_path):
    d = _copy_config(tmp_path)
    _edit(d / "targeting.yaml", lambda t: t.update(max_per_site_per_day=25))
    with pytest.raises(ValidationError):
        load_config(d)


def test_account_sites_cannot_be_crawled(tmp_path):
    d = _copy_config(tmp_path)

    def f(t):
        for s in t["sites"]:
            if s["name"] == "LinkedIn Jobs":
                s["method"] = "public_feed"

    _edit(d / "targeting.yaml", f)
    with pytest.raises(ValidationError, match="account-tier"):
        load_config(d)


def test_email_only_in_profile(tmp_path):
    d = _copy_config(tmp_path)
    _edit(d / "form_answers.yaml", lambda f: f.update(email="x@y.com"))
    with pytest.raises(ValidationError, match="single source"):
        load_config(d)


@pytest.fixture
def session(tmp_path):
    engine = get_engine(tmp_path / "t.db")
    assert migrate(engine) == len(MIGRATIONS)
    assert migrate(engine) == len(MIGRATIONS)  # idempotent
    with Session(engine) as s:
        yield s


def _app(s):
    job = Job(site="greenhouse", source_url="https://x", company="Acme", title="Lead Product Designer")
    s.add(job)
    s.flush()
    a = Application(job_id=job.id)
    s.add(a)
    s.flush()
    return a


def test_approve_requires_owner(session):
    a = _app(session)
    with pytest.raises(PermissionError):
        set_status(session, a, Status.approved)
    set_status(session, a, Status.approved, by_owner=True)
    assert a.approved_at is not None
    assert session.exec(select(EventLog)).first().type == "status_change"


def test_events_are_append_only(session):
    log_event(session, "test", {"a": 1})
    session.commit()
    ev = session.exec(select(EventLog)).first()
    ev.detail = "tampered"
    session.add(ev)
    with pytest.raises((IntegrityError, OperationalError)):
        session.commit()


def test_submit_requires_owner_approval(session):
    a = _app(session)
    with pytest.raises(PermissionError):
        assert_submittable(a)
    set_status(session, a, Status.approved, by_owner=True)
    assert_submittable(a)            # Phase 4 + approved by owner: allowed


def test_cli_help_and_gates():
    r = runner.invoke(app, ["--help"])
    assert r.exit_code == 0 and "submit" in r.output
    assert runner.invoke(app, ["check-config"]).exit_code == 0
    r = runner.invoke(app, ["run-daily"])
    assert r.exit_code == 2 and "Phase 5" in r.output
    r = runner.invoke(app, ["approve", "1"])            # not an interactive terminal: refused
    assert r.exit_code == 2


def test_no_auto_approve_anywhere():
    import pathlib

    src = pathlib.Path(__file__).resolve().parent.parent / "jobengine"
    for f in src.rglob("*.py"):
        assert "auto_approve" not in f.read_text(encoding="utf-8").replace("-", "_").lower(), f
