"""A job held for a question goes back in the apply queue as soon as the owner answers it in the dashboard."""

import json

import pytest
from sqlmodel import Session, select

from jobengine import agent, agent_runner, answers, web
from jobengine import apply as worker
from jobengine.config import load_config
from jobengine.db import Application, EventLog, Job, Status, get_engine, migrate, utcnow

CFG = load_config()
Q = "By selecting YES, I consent to receive recruiting SMS messages from Acme."


def _job(**kw):
    d = dict(site="greenhouse", source_url="https://job-boards.greenhouse.io/acme/jobs/1",
             apply_url="https://job-boards.greenhouse.io/acme/jobs/1", external_id="gh:acme:1", company="Acme",
             title="Lead Product Designer", location="Remote, India", location_bucket="remote_india",
             description="x" * 300, flags_json="{}")
    d.update(kw)
    return Job(**d)


@pytest.fixture
def db(tmp_path):
    engine = get_engine(tmp_path / "t.db")
    migrate(engine)
    with Session(engine) as s:
        j = _job()
        s.add(j)
        s.commit()
        s.add(Application(job_id=j.id, status=Status.approved, approved_at=utcnow()))
        s.commit()
    return engine


def _hold(s, status="needs_input"):
    r = answers.learn(s, s.get(Job, 1), Q, "Yes", options=["Yes", "No"])     # sensitive -> pending
    agent.record_result(s, CFG, 1, status, questions=[Q], hold=True)
    return r["id"]


def test_ready_only_after_every_question_is_answered(db):
    with Session(db) as s:
        qid = _hold(s)
        assert agent.ready_to_resume(s, CFG) == []
        answers.owner_answer(s, qid, "Yes")
        assert agent.ready_to_resume(s, CFG) == [1]


def test_captcha_holds_and_unapproved_jobs_never_resume(db):
    with Session(db) as s:
        qid = _hold(s, "needs_human")
        answers.owner_answer(s, qid, "Yes")
        assert agent.ready_to_resume(s, CFG) == []
        app = s.exec(select(Application)).one()
        app.status, app.approved_at = Status.needs_input, None
        s.add(app)
        s.commit()
        assert agent.ready_to_resume(s, CFG) == []


def test_answer_in_dashboard_requeues_the_held_job(db, monkeypatch):
    queued = []
    monkeypatch.setattr(web, "ENGINE", db)
    monkeypatch.setattr(worker, "enqueue", lambda ids, **k: queued.extend(ids))
    with Session(db) as s:
        qid = _hold(s)
    r = web.act_answer(qid, "Yes")
    assert r["resumed"] == [1] and queued == [1]
    with Session(db) as s:
        assert s.exec(select(Application)).one().status == Status.approved
        ev = s.exec(select(EventLog).where(EventLog.type == "status_change")).all()[-1]
        assert "you answered its question" in json.loads(ev.detail)["detail"]
    # Saving an answer that nothing is waiting for queues nothing.
    queued.clear()
    assert web.act_answer(qid, "Yes")["resumed"] == [] and queued == []


def test_claude_run_is_told_to_continue_in_the_open_tab():
    p = agent_runner.apply_prompt([{"id": 7, "company": "A", "title": "B", "route": "x", "resume": True}])
    assert p.startswith("RESUMING job(s) 7") and "fill only what is still empty" in p
    assert not agent_runner.apply_prompt([{"id": 7, "company": "A", "title": "B", "route": "x"}]).startswith("RESUMING")
