"""Phase 5: LinkedIn public discovery, applying through Claude in Chrome, and the learning question bank."""

import json

import pytest
from sqlmodel import Session, select

from jobengine import agent, agent_runner, answers
from jobengine.config import load_config
from jobengine.db import Application, EventLog, Job, QuestionBank, Status, get_engine, log_event, migrate, utcnow
from jobengine.discover.linkedin import parse_detail, parse_search

CFG = load_config()

SEARCH_HTML = """
<li><div class="base-card base-search-card job-search-card" data-entity-urn="urn:li:jobPosting:4471285756">
  <h3 class="base-search-card__title">
        Senior Product Designer
  </h3>
  <h4 class="base-search-card__subtitle"><a href="x">Qualys</a></h4>
  <span class="job-search-card__location">Pune, Maharashtra, India</span>
  <time class="job-search-card__listdate" datetime="2026-12-06">1 week ago</time></div></li>
<li><div class="base-card" data-entity-urn="urn:li:jobPosting:111">
  <h3 class="base-search-card__title">Lead UX &amp; AI Designer</h3>
  <h4 class="base-search-card__subtitle">Acme</h4><span class="job-search-card__location">Remote</span></div></li>
"""
DETAIL_HTML = """
<h2 class="top-card-layout__title font-sans">Senior Product Designer</h2>
<a class="topcard__org-name-link topcard__flavor--black-link">Qualys</a>
<span class="topcard__flavor topcard__flavor--bullet">Pune Division, Maharashtra, India</span>
<button data-tracking-control-name="public_jobs_apply-link-offsite_sign-up">Apply</button>
<div class="show-more-less-html__markup"><p>Design <b>great</b> things.</p><ul><li>10+ years</li></ul></div>
<span class="description__job-criteria-text">Mid-Senior level</span>
<span class="description__job-criteria-text">Full-time</span>
"""


def test_linkedin_parsers():
    cards = parse_search(SEARCH_HTML)
    assert [c["id"] for c in cards] == ["4471285756", "111"]
    assert cards[0] == {"id": "4471285756", "title": "Senior Product Designer", "company": "Qualys",
                        "location": "Pune, Maharashtra, India", "posted": "2026-12-06"}
    assert cards[1]["title"] == "Lead UX & AI Designer"
    d = parse_detail(DETAIL_HTML)
    assert d["title"] == "Senior Product Designer" and d["company"] == "Qualys"
    assert d["apply_mode"] == "company_site" and "10+ years" in d["description"]
    assert d["criteria"] == ["Mid-Senior level", "Full-time"]


def test_linkedin_adapter_stops_at_first_refusal(monkeypatch):
    from jobengine.discover import linkedin
    from jobengine.discover.base import Query
    from jobengine.http import Blocked

    calls = []

    class FakeHttp:
        def __init__(self, *a, **k):
            pass

        def get(self, url, **kw):
            calls.append(url)
            raise Blocked("www.linkedin.com returned 429")

        def close(self):
            pass

    monkeypatch.setattr(linkedin, "PoliteClient", FakeHttp)
    a = linkedin.LinkedInPublic(CFG.targeting.boards.public_linkedin)
    assert a.discover(Query(titles=["x"])) == [] and len(calls) == 1
    assert "stopped for this run" in a.errors[0]


# ---------- route ----------
def _job(**kw):
    d = dict(site="greenhouse", source_url="https://job-boards.greenhouse.io/acme/jobs/1",
             apply_url="https://job-boards.greenhouse.io/acme/jobs/1", external_id="gh:acme:1", company="Acme",
             title="Lead Product Designer", location="Remote, India", location_bucket="remote_india",
             description="x" * 300, flags_json="{}")
    d.update(kw)
    return Job(**d)


@pytest.mark.parametrize("kw,mode,key", [
    ({}, "employer", "greenhouse"),
    ({"site": "linkedin", "apply_url": "https://www.linkedin.com/jobs/view/9", "source_url": "https://www.linkedin.com/jobs/view/9"},
     "board", "linkedin"),
    ({"site": "naukri", "apply_url": "https://www.naukri.com/job-listings-x", "source_url": "https://www.naukri.com/job-listings-x"},
     "board", "naukri"),
    ({"site": "himalayas", "apply_url": "https://acme.wd5.myworkdayjobs.com/x/job/1", "source_url": "https://himalayas.app/c/x"},
     "employer", "acme.wd5.myworkdayjobs.com"),
    ({"site": "uxjobs", "apply_url": None, "source_url": "https://jobs.uxjobs.io/j/1"}, "employer", "jobs.uxjobs.io"),
    ({"apply_url": None, "source_url": "manual:Acme:x"}, "none", None),
])
def test_route(kw, mode, key):
    r = agent.route(_job(**kw))
    assert (r["mode"], r["key"]) == (mode, key)


def test_route_uses_saved_employer_link_for_linkedin_job():
    j = _job(site="linkedin", apply_url="https://www.linkedin.com/jobs/view/9", source_url="https://www.linkedin.com/jobs/view/9",
             flags_json=json.dumps({"form_url": "https://jobs.lever.co/acme/abc"}))
    assert agent.route(j)["key"] == "lever"


# ---------- database fixture ----------
@pytest.fixture
def db(tmp_path):
    engine = get_engine(tmp_path / "t.db")
    migrate(engine)
    with Session(engine) as s:
        j = _job()
        s.add(j)
        s.commit()
        s.add(Application(job_id=j.id, status=Status.scored))
        s.commit()
    return engine


def _approve(s):
    app = s.exec(select(Application)).one()
    app.status, app.approved_at = Status.approved, utcnow()
    s.add(app)
    s.commit()
    return app


# ---------- question bank ----------
@pytest.mark.parametrize("q,kind", [
    ("What is your expected CTC?", "sensitive"), ("Do you require visa sponsorship?", "sensitive"),
    ("I consent to receive text messages", "sensitive"), ("Preferred first name", "fact"),
    ("Which design tools do you use daily?", "fact"),
    ("Why do you want to join Acme?", "essay"), ("Pronouns", "sensitive"),
])
def test_classify(q, kind):
    assert answers.classify(q) == kind


def test_rules_answer_first(db):
    with Session(db) as s:
        job = s.get(Job, 1)
        r = answers.lookup(s, CFG, job, "Email address")
        assert r["status"] == "known" and r["answer"] == CFG.profile.email and r["source"] == "profile.email"


def test_fact_is_learned_and_reused(db):
    with Session(db) as s:
        job = s.get(Job, 1)
        q = "Which design tools do you use daily?"
        assert answers.lookup(s, CFG, job, q)["status"] == "unknown"
        r = answers.learn(s, job, q, "Figma, Framer, Claude Code")
        assert r["use_now"] and r["status"] == "approved"
        # next time, slightly different wording and another company
        other = _job(company="Globex", external_id="gh:globex:2")
        s.add(other)
        s.commit()
        again = answers.lookup(s, CFG, other, "Which design tools do you use daily? *")
        assert again["status"] == "known" and again["answer"] == "Figma, Framer, Claude Code"


def test_sensitive_waits_for_owner_then_reused(db):
    with Session(db) as s:
        job = s.get(Job, 1)
        q = "Are you willing to sign a 2-year service bond?"
        r = answers.learn(s, job, q, "No")
        assert not r["use_now"] and r["status"] == "pending"
        assert answers.lookup(s, CFG, job, q)["status"] == "pending"
        answers.owner_answer(s, r["id"], "No")
        assert answers.lookup(s, CFG, job, q) | {"source": ""} == {"status": "known", "answer": "No", "source": "",
                                                                   "kind": "sensitive"}


def test_learned_answer_must_fit_options(db):
    with Session(db) as s:
        job = s.get(Job, 1)
        answers.learn(s, job, "Highest level of education", "Bachelor's degree")
        r = answers.lookup(s, CFG, job, "Highest level of education", options=["High school", "Bachelor's", "Master's"])
        assert r["answer"] == "Bachelor's"
        r = answers.lookup(s, CFG, job, "Highest level of education", options=["PhD", "Other"])
        assert r["status"] == "unknown"


def test_essays_are_never_reused(db):
    with Session(db) as s:
        job = s.get(Job, 1)
        answers.learn(s, job, "Why do you want to join Acme?", "Because …")
        assert answers.lookup(s, CFG, job, "Why do you want to join Acme?")["status"] == "unknown"


def test_passwords_never_stored(db):
    with Session(db) as s:
        r = answers.learn(s, s.get(Job, 1), "Create a password", "")
        with pytest.raises(ValueError, match="never stored"):
            answers.owner_answer(s, r["id"], "hunter2")


# ---------- brief / result ----------
def test_brief_refuses_unapproved(db):
    with Session(db) as s:
        b = agent.brief(s, CFG, 1, wait=False)
        assert not b["ok"] and "not approved" in b["stop"]


def test_brief_and_applied_result(db, monkeypatch, tmp_path):
    monkeypatch.setattr(agent, "_documents", lambda *a: {"resume_pdf": "r.pdf", "cover_letter_pdf": None,
                                                         "cover_letter_text": None, "folder": str(tmp_path)})
    with Session(db) as s:
        _approve(s)
        b = agent.brief(s, CFG, 1, wait=False)
        assert b["ok"] and b["route"]["key"] == "greenhouse" and b["profile"]["email"] == CFG.profile.email
        agent.record_result(s, CFG, 1, "applied", note="Thanks for applying")
        app = s.exec(select(Application)).one()
        assert app.status == Status.applied and app.applied_at and app.follow_up_at
        ev = [json.loads(e.detail) for e in s.exec(select(EventLog).where(EventLog.type == "submitted")).all()]
        assert ev[0]["ats"] == "greenhouse" and ev[0]["by"] == "claude-in-chrome"


def test_applied_requires_owner_approval(db):
    with Session(db) as s:
        with pytest.raises(PermissionError):
            agent.record_result(s, CFG, 1, "applied")


def test_daily_cap(db):
    with Session(db) as s:
        app = _approve(s)
        for _ in range(agent.cap_for(CFG, "greenhouse")):
            log_event(s, "submitted", {"ats": "greenhouse"}, app.id)
        s.commit()
        b = agent.brief(s, CFG, 1, wait=False)
        assert not b["ok"] and "daily cap" in b["stop"]


def test_needs_input_keeps_questions(db):
    with Session(db) as s:
        _approve(s)
        agent.record_result(s, CFG, 1, "needs_input", questions=["Expected CTC", "Visa?"])
        app = s.exec(select(Application)).one()
        assert app.status == Status.needs_input and json.loads(app.flagged_questions_json) == ["Expected CTC", "Visa?"]


# ---------- ingest from Chrome ----------
def test_ingest_board_jobs(db):
    items = [{"site": "linkedin", "url": "https://www.linkedin.com/jobs/search/?currentJobId=555&keywords=x",
              "title": "Lead Product Designer", "company": "Initech", "location": "Bengaluru, Karnataka, India",
              "posted": "2 days ago", "easy_apply": True, "description": "Lead our design team. " * 30},
             {"site": "naukri", "url": "https://www.naukri.com/job-listings-lead-designer-123",
              "title": "Lead Designer", "company": "Hooli", "location": "Remote", "easy_apply": False,
              "employer_url": "https://jobs.lever.co/hooli/1", "description": "Design. " * 50},
             {"site": "indeed", "url": "", "title": "x", "company": "y"}]
    with Session(db) as s:
        r = agent.ingest(s, CFG, items)
        assert r["new"] == 2 and len(r["rejected"]) == 1
        li = s.exec(select(Job).where(Job.company == "Initech")).one()
        assert li.external_id == "linkedin:555" and li.source_url == "https://www.linkedin.com/jobs/view/555"
        assert agent.route(li)["mode"] == "board"
        nk = s.exec(select(Job).where(Job.company == "Hooli")).one()
        assert agent.route(nk)["key"] == "lever"                  # employer form preferred
        assert agent.known_urls(s, ["https://www.linkedin.com/jobs/view/555", "https://www.linkedin.com/jobs/view/1"]) \
            == ["https://www.linkedin.com/jobs/view/555"]
        assert agent.ingest(s, CFG, items[:1])["new"] == 0          # de-duplicated


# ---------- runner ----------
def test_runner_command_limits_tools():
    cmd = agent_runner.command("claude.exe", "hi")
    assert cmd[:3] == ["claude.exe", "-p", "hi"] and "--chrome" in cmd
    allowed = cmd[cmd.index("--allowedTools") + 1:]
    assert all(t.startswith(("Bash(.venv/Scripts/python.exe -m jobengine.cli agent", "Read",
                             "mcp__claude-in-chrome")) for t in allowed)
    assert "--dangerously-skip-permissions" not in cmd


def test_runner_describe_stream_events():
    ev = {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Opening Acme's form\nmore"},
        {"type": "tool_use", "name": "Bash", "input": {"command": agent_runner.PY + " brief 3"}},
        {"type": "tool_use", "name": "mcp__claude-in-chrome__navigate", "input": {"url": "https://x.y/apply"}}]}}
    assert agent_runner.describe(json.dumps(ev)) == ["Opening Acme's form", "→ jobengine agent brief 3",
                                                     "→ open https://x.y/apply"]
    assert agent_runner.describe(json.dumps({"type": "result", "result": "3 applied"})) == ["done: 3 applied"]


def test_apply_without_claude_installed_explains(db, monkeypatch):
    from jobengine import web

    monkeypatch.setattr(web, "ENGINE", db)
    monkeypatch.setattr(agent_runner, "find_claude", lambda: None)
    with Session(db) as s:                       # a job only Claude in Chrome can apply to (no ATS form)
        j = s.exec(select(Job)).first()
        j.apply_url = j.source_url = "https://www.linkedin.com/jobs/view/5"
        j.external_id, j.site = "li:5", "linkedin"
        s.add(j)
        s.commit()
    r = web.act_apply([1])
    assert r["queued"] == [] and "install" in r["skipped"][0][1]
    with Session(db) as s:
        assert s.exec(select(Application)).one().status == Status.scored     # nothing approved


def test_question_bank_migration(db):
    with Session(db) as s:
        assert s.exec(select(QuestionBank)).all() == []


@pytest.mark.parametrize("q,expected", [
    ("Do you require visa sponsorship to work in the US?", "Yes"),
    ("Will you now or in the future require sponsorship?", "No"),            # India-based job
    ("Are you legally authorized to work in the United Kingdom?", "No"),
    ("Are you authorized to work for us?", "Yes"),                            # "us" is not the USA
])
def test_country_named_in_question(db, q, expected):
    with Session(db) as s:
        assert answers.lookup(s, CFG, s.get(Job, 1), q, options=["Yes", "No"], ftype="radio")["answer"] == expected


def test_brief_tailors_approved_job_and_keeps_approval(db, tmp_path, monkeypatch):
    from jobengine import pipeline

    monkeypatch.setattr(pipeline, "run_dir", lambda *a: tmp_path)
    with Session(db) as s:
        job = s.get(Job, 1)
        job.description = ("Lead Product Designer to own design systems, prototyping in code, Figma, user research "
                           "and AI products. 10+ years. ") * 6
        s.add(job)
        _approve(s)
        b = agent.brief(s, CFG, 1, wait=False)
        assert b["ok"], b
        assert b["documents"]["resume_pdf"].endswith(".pdf")
        assert s.exec(select(Application)).one().status == Status.approved


# ---------- held forms: the owner finishes them in Claude's window ----------
def test_held_job_can_be_marked_applied_after_owner_finishes(db):
    with Session(db) as s:
        _approve(s)
        agent.record_result(s, CFG, 1, "needs_human", note="CAPTCHA", hold=True)
        app = s.exec(select(Application)).one()
        assert app.status == Status.needs_human
        assert s.exec(select(EventLog).where(EventLog.type == "held_open")).first()
        agent.record_result(s, CFG, 1, "applied", note="Thank you for applying")
        assert s.exec(select(Application)).one().status == Status.applied


def test_never_approved_job_cannot_be_marked_applied_by_claude(db):
    with Session(db) as s:
        app = s.exec(select(Application)).one()
        app.status = Status.needs_human               # but approved_at is None
        s.add(app)
        s.commit()
        with pytest.raises(PermissionError):
            agent.record_result(s, CFG, 1, "applied")


def test_wait_reports_answers_given_in_dashboard(db, monkeypatch):
    monkeypatch.setattr(agent.time, "sleep", lambda s: None)
    with Session(db) as s:
        _approve(s)
        q = "Are you willing to sign a 2-year service bond?"
        r = answers.learn(s, s.get(Job, 1), q, "No")
        agent.record_result(s, CFG, 1, "needs_input", questions=[q], hold=True)
        w = agent.wait_for_owner(s, CFG, 1, 30)
        assert w["still_waiting_for"] == [q] and not w["stop_waiting"]
        answers.owner_answer(s, r["id"], "No")
        w = agent.wait_for_owner(s, CFG, 1, 30)
        assert w["answered_now"] == {q: "No"} and w["still_waiting_for"] == []


def test_wait_stops_when_owner_marks_applied(db, monkeypatch):
    monkeypatch.setattr(agent.time, "sleep", lambda s: None)
    with Session(db) as s:
        _approve(s)
        agent.record_result(s, CFG, 1, "needs_human", hold=True)
        app = s.exec(select(Application)).one()
        app.status = Status.applied                   # owner clicked "I finished it"
        s.add(app)
        s.commit()
        assert agent.wait_for_owner(s, CFG, 1, 30)["stop_waiting"]


def test_runner_flags_needs_you_and_asks_for_new_window():
    cmd = agent_runner.PY + ' result 7 --status needs_human --hold --note "CAPTCHA"'
    ev = {"type": "assistant",
          "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": cmd}}]}}
    assert agent_runner.describe(json.dumps(ev))[0].startswith("⚠ NEEDS YOU: job #7")
    p = agent_runner.apply_prompt([{"id": 7, "company": "A", "title": "B", "route": "greenhouse form"}])
    assert "createIfEmpty: true" in p and "never close" in p


def test_stage_collects_jobs_without_file_writes(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import jobengine.config as config
    from jobengine.cli import app

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    job = {"site": "naukri", "url": "https://www.naukri.com/job-listings-x-1", "title": "Lead Designer",
           "company": "Kapiva", "description": "Design. " * 50}
    r = CliRunner().invoke(app, ["agent", "stage"], input=json.dumps(job))
    assert r.exit_code == 0 and json.loads(r.stdout)["staged"] == 1
    r = CliRunner().invoke(app, ["agent", "stage"], input=json.dumps([job, {**job, "url": job["url"] + "2"}]))
    assert json.loads(r.stdout) | {"file": ""} == {"staged": 1, "duplicates_skipped": 1, "inbox_total": 2, "file": ""}
    staged = json.loads(next(tmp_path.glob("inbox/chrome_*.json")).read_text(encoding="utf-8"))
    assert [s["url"] for s in staged] == [job["url"], job["url"] + "2"]


def test_stage_with_options(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import jobengine.config as config
    from jobengine.cli import app

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    r = CliRunner().invoke(app, ["agent", "stage", "--site", "linkedin", "--url", "https://www.linkedin.com/jobs/view/7",
                                 "--title", "Lead Product Designer", "--company", "noon", "--easy-apply", "yes",
                                 "--description", "Lead design. " * 40])
    assert r.exit_code == 0 and json.loads(r.stdout)["staged"] == 1
    staged = json.loads(next(tmp_path.glob("inbox/chrome_*.json")).read_text(encoding="utf-8"))
    assert staged[0]["easy_apply"] is True and staged[0]["company"] == "noon"
