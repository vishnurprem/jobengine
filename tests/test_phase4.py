"""Phase 4: dashboard app + automatic apply. Approval only by the owner; nothing applies without it."""

import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest
from sqlmodel import Session, select

from jobengine import apply as worker
from jobengine import web
from jobengine.config import load_config
from jobengine.db import Application, EventLog, Job, Status, get_engine, log_event, migrate, utcnow
from jobengine.filters import Filters, matches

CFG = load_config()


def _job(**kw):
    d = dict(site="greenhouse", source_url="https://job-boards.greenhouse.io/acme/jobs/1",
             apply_url="https://job-boards.greenhouse.io/acme/jobs/1", external_id="gh:acme:1", company="Acme",
             title="Lead Product Designer", location="Remote, India", location_bucket="remote_india",
             description="x" * 300)
    d.update(kw)
    return Job(**d)


# ---------- form location ----------
@pytest.mark.parametrize("url,kind,form", [
    ("https://jobs.ashbyhq.com/mastra/2b50", "ashby", "https://jobs.ashbyhq.com/mastra/2b50/application"),
    ("https://jobs.lever.co/acme/abc", "lever", "https://jobs.lever.co/acme/abc/apply"),
    ("https://ats.rippling.com/rippling/jobs/9066", "rippling", "https://ats.rippling.com/rippling/jobs/9066/apply"),
    ("https://job-boards.greenhouse.io/acme/jobs/1", "greenhouse",
     "https://boards.greenhouse.io/embed/job_app?for=acme&token=1"),
    ("https://www.okta.com/company/careers/job-listing/?gh_jid=8351641", "greenhouse",
     "https://boards.greenhouse.io/embed/job_app?for=acme&token=8351641"),
])
def test_form_url(url, kind, form):
    assert worker.form_url(_job(apply_url=url)) == (kind, form)


@pytest.mark.parametrize("url", ["https://www.linkedin.com/jobs/view/123", "https://www.naukri.com/job-listings-x"])
def test_account_sites_never_automated(url):
    kind, why = worker.form_url(_job(apply_url=url, source_url=url))
    assert kind is None and "assist-only" in why


def test_unknown_host_asks_for_link():
    kind, why = worker.form_url(_job(apply_url="https://himalayas.app/companies/x/jobs/y", source_url="s"))
    assert kind is None and "application link" in why


# ---------- filters ----------
def _dj(**kw):
    d = {"list": "recommended", "score": 80, "eligible": True, "bucket": "remote_india", "site": "greenhouse",
         "inr_max": None, "age": 3, "company": "Acme", "title": "Lead Product Designer", "location": "Remote",
         "active": True}
    d.update(kw)
    return d


def test_filters():
    f = Filters()
    assert matches(_dj(), f)[0]
    assert not matches(_dj(score=60), f)[0]
    assert not matches(_dj(eligible=False, bucket="restricted:us_only"), f)[0]
    assert matches(_dj(eligible=False, bucket="restricted:us_only"), Filters(include_ineligible=True))[0]
    assert not matches(_dj(inr_max=3_000_000), Filters(min_salary_lpa=45))[0]
    assert matches(_dj(inr_max=None), Filters(min_salary_lpa=45))[0]          # undisclosed kept by default
    assert not matches(_dj(inr_max=None), Filters(hide_undisclosed_salary=True))[0]
    assert not matches(_dj(age=90), f)[0]
    assert not matches(_dj(), Filters(query="principal"))[0]
    assert not matches(_dj(), Filters(exclude_companies=["acme"]))[0]


# ---------- worker safety ----------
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


def test_worker_skips_unapproved(db):
    with Session(db) as s:
        assert worker.apply_one(s, CFG, ctx=None, job_id=1) == "skipped"   # never opens a browser


def test_daily_cap_blocks_before_browser(db):
    with Session(db) as s:
        app = s.exec(select(Application)).one()
        app.status, app.approved_at = Status.approved, utcnow()
        for _ in range(CFG.targeting.max_per_site_per_day):
            log_event(s, "submitted", {"ats": "greenhouse"}, app.id)
        s.commit()
        assert worker.apply_one(s, CFG, ctx=None, job_id=1) == "capped"


def test_dashboard_apply_approves_as_owner_and_routes_by_form(db, monkeypatch):
    """Greenhouse form → filled by code (no Claude in Chrome); a LinkedIn-only job → one Claude run."""
    from jobengine import agent_runner

    by_code, by_claude = [], []
    monkeypatch.setattr(web, "ENGINE", db)
    monkeypatch.setattr(agent_runner, "find_claude", lambda: "claude.exe")
    monkeypatch.setattr(worker, "enqueue", lambda ids, **kw: by_code.extend(ids))
    monkeypatch.setattr(agent_runner, "queue_apply", lambda jobs: by_claude.extend(jobs))
    with Session(db) as s:
        j = _job(site="linkedin", source_url="https://www.linkedin.com/jobs/view/7",
                 apply_url="https://www.linkedin.com/jobs/view/7", external_id="li:7")
        s.add(j)
        s.commit()
        s.add(Application(job_id=j.id, status=Status.scored))
        s.commit()
    r = web.act_apply([1, 2])
    assert r["queued"] == [1, 2] and by_code == [1] and [j["id"] for j in by_claude] == [2]
    with Session(db) as s:
        for app in s.exec(select(Application)).all():
            assert app.status == Status.approved and app.approved_at
        assert any("approved in dashboard" in e.detail for e in s.exec(select(EventLog)).all())


def test_dashboard_never_resubmits_failed(db, monkeypatch):
    from jobengine import agent_runner

    monkeypatch.setattr(web, "ENGINE", db)
    monkeypatch.setattr(agent_runner, "find_claude", lambda: "claude.exe")
    monkeypatch.setattr(agent_runner, "start", lambda *a, **k: None)
    with Session(db) as s:
        app = s.exec(select(Application)).one()
        app.status = Status.failed
        s.add(app)
        s.commit()
    assert web.act_apply([1])["skipped"][0][1] == "status is failed"


def test_test_fill_does_not_approve(db, monkeypatch):
    monkeypatch.setattr(web, "ENGINE", db)
    monkeypatch.setattr(worker, "enqueue", lambda ids, **kw: None)
    web.act_apply([1], dry_run=True)
    with Session(db) as s:
        assert s.exec(select(Application)).one().status == Status.scored


def test_linkedin_import_with_pasted_description(db, monkeypatch):
    from jobengine import agent

    monkeypatch.setattr(web, "ENGINE", db)
    r = web.act_import("https://www.linkedin.com/jobs/view/123", "We need a Lead Product Designer. " * 20,
                       "Acme AI", "Lead Product Designer", "Bengaluru, India")
    assert r["new"] == 1
    with Session(db) as s:
        j = s.exec(select(Job).where(Job.company == "Acme AI")).one()
        assert j.site == "linkedin"
        assert worker.form_url(j)[0] is None                 # the Playwright filler never touches LinkedIn
        assert agent.route(j)["mode"] == "board"            # Claude applies there in the owner's Chrome


def test_naukri_link_without_description_is_refused(db, monkeypatch):
    monkeypatch.setattr(web, "ENGINE", db)
    with pytest.raises(ValueError, match="signed in"):
        web.act_import("https://www.naukri.com/job-listings-x-123", "", "", "", "")


# ---------- HTTP security ----------
@pytest.fixture
def server(db, monkeypatch):
    monkeypatch.setattr(web, "ENGINE", db)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1]
    httpd.shutdown()


def _post(port, path, body, headers):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("POST", path, json.dumps(body), {"Content-Type": "application/json", **headers})
    r = c.getresponse()
    return r.status, r.read()


def test_post_requires_token(server):
    assert _post(server, "/api/reject", {"ids": [1]}, {})[0] == 403
    assert _post(server, "/api/reject", {"ids": [1]}, {"X-JobEngine-Token": "wrong"})[0] == 403


def test_post_rejects_foreign_origin_and_host(server):
    h = {"X-JobEngine-Token": web.TOKEN}
    assert _post(server, "/api/reject", {"ids": [1]}, {**h, "Origin": "https://evil.example"})[0] == 403
    assert _post(server, "/api/reject", {"ids": [1]}, {**h, "Host": "evil.example"})[0] == 403
    assert _post(server, "/api/reject", {"ids": [1]}, h)[0] == 200


def test_private_tailscale_address(server, monkeypatch):
    h = {"X-JobEngine-Token": web.TOKEN, "Host": "my-pc.tail1234.ts.net"}
    # not through `tailscale serve` (no Tailscale identity header): refused
    assert _post(server, "/api/reject", {"ids": [1]}, h)[0] == 403
    who = {**h, "Tailscale-User-Login": "owner@example.com"}
    assert _post(server, "/api/reject", {"ids": [1]}, who)[0] == 200
    assert _post(server, "/api/reject", {"ids": [1]}, {**who, "Origin": "https://my-pc.tail1234.ts.net"})[0] == 200
    assert _post(server, "/api/reject", {"ids": [1]}, {**who, "Origin": "https://evil.example"})[0] == 403
    # other look-alike hosts stay blocked
    assert _post(server, "/api/reject", {"ids": [1]}, {**who, "Host": "evil.example"})[0] == 403
    monkeypatch.setenv("JOBENGINE_TAILSCALE_USERS", "someone-else@example.com")
    assert _post(server, "/api/reject", {"ids": [1]}, who)[0] == 403


def test_files_cannot_escape_runs(server):
    c = http.client.HTTPConnection("127.0.0.1", server, timeout=10)
    c.request("GET", "/files?p=../.env")
    assert c.getresponse().status == 404
