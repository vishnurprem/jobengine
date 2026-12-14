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


LIMIT_EVENT = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1797205200}}


def test_runner_reads_usage_limit_and_how_the_run_ended():
    info = {}
    agent_runner.outcome(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}}), info)
    assert info == {}
    agent_runner.outcome(json.dumps(LIMIT_EVENT), info)
    agent_runner.outcome(json.dumps({"type": "result", "subtype": "success", "result": "You've hit your limit"}), info)
    assert info["limited_until"] == 1797205200 and "hit your limit" in info["result"]


def test_usage_limit_keeps_the_job_approved_and_waits_for_the_reset(db):
    until = agent_runner.settle({"id": 1, "company": "Acme"}, {"limited_until": 2000.0}, engine=db, now=1000.0)
    assert until == 2000.0
    with Session(db) as s:
        assert s.exec(select(Application)).one().status == Status.approved
    # the limit message alone (no reset time) still pauses, for at least a minute
    assert agent_runner.settle({"id": 1, "company": "Acme"}, {"result": "You've hit your 5-hour limit"},
                               engine=db, now=1000.0) == 1060.0


def test_run_that_ends_without_a_result_is_held_with_continue(db):
    assert agent_runner.settle({"id": 1, "company": "Acme"}, {"subtype": "error_max_turns", "opened": True},
                               engine=db) is None
    with Session(db) as s:
        app = s.exec(select(Application)).one()
        assert app.status == Status.needs_input
        assert "step limit" in json.loads(s.exec(select(EventLog).where(EventLog.type == "held_open")).one().detail)["note"]
    # a recorded result is left alone
    assert agent_runner.settle({"id": 1, "company": "Acme"}, {}, engine=db) is None


def test_jobs_cut_off_mid_form_show_up_on_start(db):
    with Session(db) as s:
        s.add(_job(external_id="gh:acme:2", source_url="https://job-boards.greenhouse.io/acme/jobs/2",
                   apply_url="https://job-boards.greenhouse.io/acme/jobs/2"))
        s.commit()
        s.add(Application(job_id=2, status=Status.approved, approved_at=utcnow()))   # never started: untouched
        s.commit()
        app1 = s.exec(select(Application).where(Application.job_id == 1)).one()
        from jobengine.db import log_event
        log_event(s, "agent_brief", {"route": {}}, app1.id)
        s.commit()
        assert agent.mark_cut_off(s) == [1]
        st = {a.job_id: a.status for a in s.exec(select(Application)).all()}
        assert st == {1: Status.needs_input, 2: Status.approved}


def test_continue_tells_claude_to_resume(db, monkeypatch):
    sent = []
    monkeypatch.setattr(web, "ENGINE", db)
    monkeypatch.setattr(agent_runner, "find_claude", lambda: "claude")
    monkeypatch.setattr(agent_runner, "queue_apply", lambda jobs: sent.extend(jobs))
    with Session(db) as s:
        j = s.get(Job, 1)
        j.site, j.apply_url = "linkedin", "https://www.linkedin.com/jobs/view/9"
        j.source_url = j.apply_url
        s.add(j)
        app = s.exec(select(Application)).one()
        app.status = Status.needs_human
        s.add(app)
        s.commit()
    r = web.act_apply([1])
    assert r["by_claude"] == [1] and sent[0]["resume"] is True


INIT = {"type": "system", "subtype": "init", "session_id": "sess-1"}
REAL = {"type": "assistant", "message": {"model": "claude-sonnet-5-5", "content": [
    {"type": "tool_use", "name": "mcp__claude-in-chrome__navigate", "input": {"url": "https://careers.acme.com"}}]}}


def test_continue_resumes_the_same_claude_conversation_at_the_held_tab(db, monkeypatch):
    info = {}
    for ev in (INIT, REAL):
        agent_runner.outcome(json.dumps(ev), info)
    assert info == {"session": "sess-1", "worked": True, "opened": True}
    with Session(db) as s:
        agent.record_result(s, CFG, 1, "needs_human", hold=True, note="sign in",
                            url="https://careers.acme.com/jobs/1/apply", tab=1824992385)
    agent_runner.settle({"id": 1, "company": "Acme"}, info, engine=db)
    with Session(db) as s:
        assert agent.last_stop(s, 1) == {"session": "sess-1", "url": "https://careers.acme.com/jobs/1/apply",
                                         "tab": 1824992385}
    # Continue: same conversation, told to go back to that tab and keep the owner's changes
    sent = []
    monkeypatch.setattr(web, "ENGINE", db)
    monkeypatch.setattr(agent_runner, "find_claude", lambda: "claude")
    monkeypatch.setattr(agent_runner, "queue_apply", lambda jobs: sent.extend(jobs))
    with Session(db) as s:
        j = s.get(Job, 1)
        j.site = "linkedin"
        j.apply_url = j.source_url = "https://www.linkedin.com/jobs/view/9"
        s.add(j)
        s.commit()
    web.act_apply([1])
    job = sent[0]
    cmd = agent_runner.command("claude", agent_runner.continue_prompt(job), per_job=True,
                               session=job["stop"]["session"])
    assert cmd[cmd.index("--resume") + 1] == "sess-1"
    p = agent_runner.continue_prompt(job)
    assert "tab 1824992385" in p and "Never change a field that already has a value" in p
    assert "do not run `agent brief` again" in p and "careers.acme.com/jobs/1/apply" in p


def test_a_conversation_that_cannot_be_resumed_is_dropped(db):
    with Session(db) as s:
        app = s.exec(select(Application)).one()
        from jobengine.db import log_event
        log_event(s, "agent_session", {"session": "gone"}, app.id)
        s.commit()
    # the resumed run failed at once (no real step, not a usage limit): forget that conversation
    agent_runner.settle({"id": 1, "company": "Acme", "stop": {"session": "gone"}},
                        {"session": "new", "result": "No conversation found"}, engine=db)
    with Session(db) as s:
        assert "session" not in agent.last_stop(s, 1)


def test_usage_limit_does_not_replace_the_conversation_to_resume(db):
    with Session(db) as s:
        app = s.exec(select(Application)).one()
        from jobengine.db import log_event
        log_event(s, "agent_session", {"session": "good"}, app.id)
        s.commit()
    agent_runner.settle({"id": 1, "company": "Acme", "stop": {"session": "good"}},
                        {"session": "refused", "limited_until": 9e9}, engine=db)
    with Session(db) as s:
        assert agent.last_stop(s, 1)["session"] == "good"


def _linkedin(s):
    j = s.get(Job, 1)
    j.site = "linkedin"
    j.apply_url = j.source_url = "https://www.linkedin.com/jobs/view/9"
    s.add(j)
    s.commit()


def _submitted(s, ats, confirmation, n=10):
    from jobengine.db import log_event
    app = s.exec(select(Application)).one()
    for _ in range(n):
        log_event(s, "submitted", {"ats": ats, "confirmation": confirmation}, app.id)
    s.commit()


def test_company_forms_found_on_linkedin_do_not_use_the_linkedin_cap(db):
    with Session(db) as s:
        _linkedin(s)
        _submitted(s, "linkedin", "Lever: Application submitted!")       # old records: really on Lever
        b = agent.brief(s, CFG, 1, wait=False)
        assert b["ok"] and b["easy_apply_allowed"]
        _submitted(s, "linkedin", "Your application was sent to noon!")  # real Easy Apply
        b = agent.brief(s, CFG, 1, wait=False)
        assert b["ok"] and not b["easy_apply_allowed"] and "company's own website" in b["easy_apply_note"]
        assert agent.precheck(s, CFG, 1) is None                         # the company site is still fine
        agent.record_result(s, CFG, 1, "applied", url="https://careers.airarabia.com/apply/1", note="Thanks")
        ev = s.exec(select(EventLog).where(EventLog.type == "submitted")).all()[-1]
        assert json.loads(ev.detail)["ats"] == "careers.airarabia.com"


def test_employer_cap_is_checked_before_claude_starts(db, monkeypatch):
    with Session(db) as s:
        j = s.get(Job, 1)
        j.site, j.apply_url = "uxjobs", None
        j.source_url = "https://careers.acme.com/jobs/1"
        s.add(j)
        s.commit()
        _submitted(s, "careers.acme.com", "ok")
        assert "daily cap for careers.acme.com" in agent.precheck(s, CFG, 1)
        app = s.exec(select(Application)).one()
        app.status = Status.needs_input
        s.add(app)
        s.commit()
    monkeypatch.setattr(web, "ENGINE", db)
    monkeypatch.setattr(agent_runner, "find_claude", lambda: "claude")
    monkeypatch.setattr(agent_runner, "queue_apply", lambda jobs: pytest.fail("Claude must not start"))
    r = web.act_apply([1])
    assert r["queued"] == [] and "daily cap" in r["skipped"][0][1]
    with Session(db) as s:                       # nothing changed: it is still under Needs you
        assert s.exec(select(Application)).one().status == Status.needs_input


def test_run_that_never_opened_the_form_is_not_resumed(db):
    with Session(db) as s:
        from jobengine.db import log_event
        app = s.exec(select(Application)).one()
        log_event(s, "agent_session", {"session": "stale"}, app.id)
        s.commit()
    info = {"session": "stale", "worked": True, "result": "Daily cap reached, ending the run."}
    agent_runner.settle({"id": 1, "company": "Acme", "stop": {"session": "stale"}}, info, engine=db)
    with Session(db) as s:
        assert "session" not in agent.last_stop(s, 1)                   # Continue starts afresh
        detail = s.exec(select(Application)).one()
        assert detail.status == Status.needs_input
        note = json.loads(s.exec(select(EventLog).where(EventLog.type == "held_open")).all()[-1].detail)["note"]
        assert "before opening the form" in note and "Daily cap reached" in note


def test_questions_a_form_stopped_on_can_be_answered_in_the_dashboard(db):
    with Session(db) as s:
        agent.record_result(s, CFG, 1, "needs_input", hold=True, questions=["Nationality", "Date of Birth"])
        pend = {r["question"] for r in answers.bank_view(s) if r["status"] == "pending"}
        assert {"Nationality", "Date of Birth"} <= pend
        agent.record_result(s, CFG, 1, "needs_input", hold=True, questions=["Nationality"])   # no duplicates
        assert sum(r["question"] == "Nationality" for r in answers.bank_view(s)) == 1
        for r in answers.bank_view(s):
            if r["status"] == "pending":
                answers.owner_answer(s, r["id"], "Indian" if r["question"] == "Nationality" else "1990-01-01")
        assert agent.ready_to_resume(s, CFG) == [1]


def test_double_click_never_queues_a_running_job(monkeypatch):
    monkeypatch.setattr(agent_runner, "find_claude", lambda: "claude")
    monkeypatch.setitem(agent_runner._PROC, "job", 5)
    monkeypatch.setitem(agent_runner._PROC, "queue_thread", type("T", (), {"is_alive": lambda self: True})())
    monkeypatch.setattr(agent_runner, "_QUEUE", [])
    r = agent_runner.queue_apply([{"id": 5}, {"id": 6}])
    assert r["queued"] == [6] and [j["id"] for j in agent_runner._QUEUE] == [6]


def test_claude_run_is_told_to_continue_in_the_open_tab():
    p = agent_runner.apply_prompt([{"id": 7, "company": "A", "title": "B", "route": "x", "resume": True}])
    assert p.startswith("RESUMING job(s) 7") and "fill only what is still empty" in p
    assert not agent_runner.apply_prompt([{"id": 7, "company": "A", "title": "B", "route": "x"}]).startswith("RESUMING")
