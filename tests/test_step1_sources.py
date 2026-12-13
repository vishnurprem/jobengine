"""Step 1 sources: free feeds, Workday, and the Send-to-JobEngine clip."""

import json

import pytest
from sqlmodel import Session, select

from jobengine import clip as clipmod
from jobengine.config import load_config
from jobengine.db import Job, get_engine, migrate
from jobengine.discover import feeds
from jobengine.discover.ats import workday
from jobengine.discover.base import Query

CFG = load_config()
Q = Query(titles=["Lead Product Designer"], exclude_keywords=CFG.targeting.title_exclude_keywords)

WWR_RSS = """<rss><channel>
<item><title>Acme AI: Senior Product Designer</title><region>Anywhere in the World</region>
<link>https://weworkremotely.com/remote-jobs/acme-senior-product-designer</link>
<pubDate>Sat, 12 Dec 2026 10:00:00 +0000</pubDate>
<description>&lt;p&gt;Design our AI product.&lt;/p&gt;</description></item>
<item><title>Beta: Senior Accountant</title><region>USA Only</region>
<link>https://weworkremotely.com/remote-jobs/beta-accountant</link><description>x</description></item>
</channel></rss>"""


class FakeHTTP:
    def __init__(self, text=None, data=None, posts=None, gets=None):
        self.text, self.data, self.posts, self.gets = text, data, posts or {}, gets or {}

    def get(self, url, **kw):
        t = self.text

        class R:
            status_code, text = 200, t

            def raise_for_status(self):
                pass
        return R()

    def get_json(self, url, **kw):
        return self.gets.get(url, self.data)

    def request(self, method, url, **kw):
        d = self.posts[url]

        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return d
        return R()


def test_wwr_feed_keeps_design_roles_only():
    jobs = feeds.WeWorkRemotely(FakeHTTP(text=WWR_RSS)).discover(Q)
    assert len(jobs) == 1                      # accountant dropped; the same job in both category feeds kept once
    j = jobs[0]
    assert j.company == "Acme AI" and j.title == "Senior Product Designer" and j.extra["countries"] == []


def test_jobicy_and_arbeitnow():
    jobicy = {"jobs": [{"id": 7, "jobTitle": "Lead Product Designer", "companyName": "Acme", "url": "https://jobicy.com/jobs/7",
                        "jobGeo": "India, UAE", "jobDescription": "<p>Lead design</p>", "pubDate": "2026-12-12T10:00:00+00:00"}]}
    j = feeds.Jobicy(FakeHTTP(data=jobicy)).discover(Q)[0]
    assert j.extra["countries"] == ["India", "UAE"] and j.apply_url == "https://jobicy.com/jobs/7"
    arb = {"data": [{"title": "Product Designer", "remote": True, "url": "https://www.arbeitnow.com/jobs/x", "slug": "x",
                     "company_name": "Gamma", "location": "Berlin", "description": "d", "created_at": 1797000000},
                    {"title": "Product Designer", "remote": False, "url": "https://www.arbeitnow.com/jobs/y", "slug": "y",
                     "company_name": "Delta", "location": "Berlin", "description": "d", "created_at": 1797000000}],
           "links": {}}
    assert [x.company for x in feeds.Arbeitnow(FakeHTTP(data=arb)).discover(Q)] == ["Gamma"]   # remote only


def test_workday_reads_search_then_details(monkeypatch):
    from jobengine.discover import ats

    monkeypatch.setattr(ats, "_wd_wait", lambda: None)
    c = next(x for x in CFG.companies.companies if x.ats == "workday")
    base = f"https://{c.host}/wday/cxs/{c.slug}/{c.site}"
    http = FakeHTTP(posts={f"{base}/jobs": {"jobPostings": [
        {"title": "Lead Product Designer", "externalPath": "/job/Bengaluru/Lead-Product-Designer_R1"},
        {"title": "Chip Design Engineer", "externalPath": "/job/x/Chip_R2"}]}},
        gets={f"{base}/job/Bengaluru/Lead-Product-Designer_R1": {"jobPostingInfo": {
            "jobReqId": "R1", "location": "Bengaluru", "jobDescription": "<p>Lead our design system</p>",
            "startDate": "2026-12-11", "externalUrl": f"https://{c.host}/{c.site}/job/Bengaluru/Lead-Product-Designer_R1"}}})
    jobs = workday(http, c)
    assert [j.title for j in jobs] == ["Lead Product Designer"] and jobs[0].external_id == f"wd:{c.slug}:R1"


# ---------- Send to JobEngine ----------
@pytest.fixture
def s(tmp_path):
    engine = get_engine(tmp_path / "t.db")
    migrate(engine)
    with Session(engine) as session:
        yield session


def test_clip_job_page_uses_structured_data(s):
    ld = {"@context": "https://schema.org", "@type": "JobPosting", "title": "Lead Product Designer",
          "hiringOrganization": {"@type": "Organization", "name": "Zeta"},
          "jobLocation": {"@type": "Place", "address": {"addressLocality": "Bengaluru", "addressCountry": "IN"}},
          "description": "<p>" + "Own the design system and AI workflows. " * 20 + "</p>", "datePosted": "2026-12-12"}
    r = clipmod.clip(s, CFG, {"url": "https://www.naukri.com/job-listings-lead-product-designer-zeta-123?src=x",
                              "title": "Lead Product Designer - Zeta", "ld": [json.dumps(ld)], "links": [], "text": ""})
    assert r["kind"] == "job" and r["new"] == 1
    j = s.exec(select(Job)).one()
    assert j.site == "naukri" and j.company == "Zeta" and "Bengaluru" in j.location
    assert j.source_url == "https://www.naukri.com/job-listings-lead-product-designer-zeta-123"   # tracking stripped


def test_clip_search_page_saves_leads(s):
    links = [{"href": f"https://www.naukri.com/job-listings-designer-{i}", "text": f"Senior Product Designer {i}",
              "card": f"Senior Product Designer {i}\nCompany {i}\n4.1\n8-12 Yrs\nBengaluru"} for i in range(3)]
    links.append({"href": "https://www.naukri.com/login", "text": "Login", "card": "Login"})
    r = clipmod.clip(s, CFG, {"url": "https://www.naukri.com/senior-product-designer-jobs", "title": "Jobs",
                              "ld": [], "links": links, "text": "x"})
    assert r["kind"] == "leads" and r["new"] == 3
    jobs = s.exec(select(Job)).all()
    assert {j.company for j in jobs} == {"Company 0", "Company 1", "Company 2"} and jobs[0].location == "Bengaluru"


def test_scan_cards_are_saved_in_one_step(s):
    from jobengine.clip import save_cards

    lines = "\n".join([
        "https://www.linkedin.com/jobs/view/111/?trk=x ;; Lead Product Designer ;; Lead Product Designer | Lead Product Designer with verification | Acme AI | Bengaluru, Karnataka, India | 2 days ago",
        "https://in.indeed.com/viewjob?jk=abc ;; Senior Product Designer ;; Senior Product Designer | Beta Labs | Remote | Posted 1 day ago",
        "https://www.linkedin.com/jobs/view/111/ ;; Lead Product Designer ;; Lead Product Designer | Acme AI",   # duplicate
        "garbage line"])
    r = save_cards(s, CFG, lines)
    assert r["cards"] == 2 and r["new"] == 2
    by = {j.site: j for j in s.exec(select(Job)).all()}
    assert by["linkedin"].company == "Acme AI" and by["linkedin"].source_url == "https://www.linkedin.com/jobs/view/111"
    assert by["indeed"].source_url == "https://in.indeed.com/viewjob?jk=abc" and by["indeed"].company == "Beta Labs"


def test_scheduler_slots():
    import datetime as dt

    from jobengine.web import due_slots

    now = dt.datetime(2026, 12, 14, 13, 5)
    assert due_slots(["07:00", "13:00", "19:00"], now, set()) == ["2026-12-14 13:00"]       # 07:00 is >2 h old
    assert due_slots(["13:00"], now, {"2026-12-14 13:00"}) == []                            # runs once
    assert due_slots(["19:00"], now, set()) == []


def test_naukri_is_never_scanned():
    assert all("naukri" not in str(c.url) for c in CFG.targeting.boards.chrome_searches)


def test_clean_url_keeps_job_ids():
    from jobengine.imports import clean_url

    assert clean_url("https://in.indeed.com/viewjob?jk=abc123&from=serp#x") == "https://in.indeed.com/viewjob?jk=abc123"
    assert clean_url("https://www.naukri.com/job-listings-x-1?src=jobsearch") == "https://www.naukri.com/job-listings-x-1"
    assert clean_url("https://www.linkedin.com/jobs/view/42/?trk=abc") == "https://www.linkedin.com/jobs/view/42"


def test_clip_rejects_pages_without_jobs(s):
    with pytest.raises(ValueError, match="no job found"):
        clipmod.clip(s, CFG, {"url": "https://www.naukri.com/", "title": "Naukri", "ld": [], "links": [], "text": "hi"})
