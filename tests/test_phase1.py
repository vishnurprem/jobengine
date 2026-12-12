"""Phase 1: adapters (fixtures, no network), normalisation, dedupe, filters, scoring guardrails."""

import datetime as dt
import json
from pathlib import Path

import pytest
from sqlmodel import Session, select

from jobengine.config import load_config
from jobengine.db import Application, Job, Score, Status, get_engine, migrate
from jobengine.dedupe import is_same_role, norm_title
from jobengine.discover import ats
from jobengine.discover.aggregators import ats_from_url, json_ld_jobposting
from jobengine.discover.base import RawJob
from jobengine.imports import account_site, import_url, links_from_email
from jobengine.normalize import annual_inr, classify_location, detect_agency, parse_salary
from jobengine.pipeline import dedupe, export_csv, filter_and_score, normalize, store_raw_jobs
from jobengine.score import HeuristicScorer, LLMScore, SubScore, _clamp
from jobengine.text import title_relevance

FIX = Path(__file__).parent / "fixtures"
CFG = load_config()
LONG = " Design systems, prototyping in code, Figma, AI products, mentoring designers. " * 10


class FakeHTTP:
    """Serves fixture JSON instead of the network."""

    def __init__(self, mapping):
        self.mapping = mapping

    def get_json(self, url, **kw):
        for key, name in self.mapping.items():
            if key in url:
                return json.loads((FIX / name).read_text(encoding="utf-8"))
        raise AssertionError(f"unexpected URL {url}")


# ---------- adapters ----------
def test_greenhouse_fixture():
    c = CFG.companies.companies[0].model_copy(update={"name": "Acme", "slug": "acme", "ats": "greenhouse"})
    jobs = ats.greenhouse(FakeHTTP({"greenhouse": "greenhouse_acme.json"}), c)
    assert [j.title for j in jobs] == ["Lead Product Designer", "Senior Software Engineer"]
    assert "design systems" in jobs[0].description.lower() and "<" not in jobs[0].description
    assert jobs[0].external_id == "gh:acme:101"


def test_lever_fixture_salary():
    c = CFG.companies.companies[0].model_copy(update={"name": "Beta", "slug": "beta", "ats": "lever"})
    jobs = ats.lever(FakeHTTP({"lever": "lever_beta.json"}), c)
    assert jobs[0].extra["salary"] == {"min": 4500000, "max": 6000000, "currency": "INR", "period": "year"}


def test_ashby_fixture_compensation_and_unlisted():
    c = CFG.companies.companies[0].model_copy(update={"name": "Gamma", "slug": "gamma", "ats": "ashby"})
    jobs = ats.ashby(FakeHTTP({"ashby": "ashby_gamma.json"}), c)
    assert len(jobs) == 1  # isListed=false skipped
    assert jobs[0].extra["salary"]["currency"] == "USD" and jobs[0].extra["equity"] is True


def test_ats_from_url():
    assert ats_from_url("https://boards.greenhouse.io/figma/jobs/123") == ("greenhouse", "figma")
    assert ats_from_url("https://jobs.lever.co/razorpay/abc") == ("lever", "razorpay")
    assert ats_from_url("https://jobs.ashbyhq.com/linear/xyz") == ("ashby", "linear")
    assert ats_from_url("https://example.com/careers") is None


def test_json_ld():
    html = '<script type="application/ld+json">{"@type":"JobPosting","title":"Design Lead"}</script>'
    assert json_ld_jobposting(html)["title"] == "Design Lead"


# ---------- title relevance ----------
@pytest.mark.parametrize("title,keep", [
    ("Lead Product Designer", True), ("Staff Product Designer, AI", True), ("Design Engineer", True),
    ("Head of Design", True), ("Senior UX Designer", True), ("Creative Technologist", True),
    ("Graphic Designer", False), ("Senior Software Engineer, Fullstack (Repayments UX)", False),
    ("Staff UX Researcher", False), ("Fire Sprinkler Designer", False), ("Learning Designer", False),
    ("Product Designer (0–2 Years)", False), ("Policy Design Lead, Health", False),
    ("Technical Designer, Children's Sportswear", False), ("Product Design Manager", True),
    ("Product Design Intern", False), ("Data Center Design Engineer", False),
])
def test_title_relevance(title, keep):
    assert title_relevance(title, CFG.targeting.title_exclude_keywords)[0] is keep


# ---------- normalisation ----------
@pytest.mark.parametrize("text,exp", [
    ("Salary: ₹40,00,000 - ₹60,00,000 per annum", (4_000_000, 6_000_000, "INR", "year")),
    ("CTC 45-60 LPA", (4_500_000, 6_000_000, "INR", "year")),
    ("$150k – $190k base salary", (150_000, 190_000, "USD", "year")),
    ("AED 30,000 per month", (30_000, 30_000, "AED", "month")),
])
def test_parse_salary(text, exp):
    s = parse_salary(text)
    assert (s.min, s.max, s.currency, s.period) == exp


def test_bonus_not_parsed_as_salary():
    assert not parse_salary("Annual bonus of up to $20,000 and equity.").known


def test_funding_not_parsed_as_salary():
    assert not parse_salary("We raised $35M from top investors.").known
    assert not parse_salary("Backed by $35,000,000 in Series A funding").known
    s = parse_salary("We raised $35M. Salary: $150,000 - $180,000")
    assert (s.min, s.max) == (150_000, 180_000)


def test_annual_inr():
    s = parse_salary("AED 30,000 per month")
    lo, hi = annual_inr(s, CFG.targeting.compensation.fx_to_inr)
    assert hi == pytest.approx(30_000 * 12 * 23.2)


@pytest.mark.parametrize("loc,kw,bucket,primary", [
    ("Bengaluru, India", {}, "india", True),
    ("Dubai, UAE", {}, "uae", True),
    ("Remote - Worldwide", {}, "remote_worldwide", True),
    ("Remote, APAC", {}, "remote_apac", True),
    ("San Francisco, CA", {}, "restricted:us_only", False),
    ("London, UK", {}, "restricted:uk_only", False),
    ("AU - Sydney", {"remote": True}, "restricted:other_country_only", False),
    ("Remote", {"countries": ["India"], "remote": True}, "remote_india", True),
    ("Remote", {"countries": [], "remote": True}, "remote_worldwide", True),
    ("Remote", {"countries": ["United States"], "remote": True}, "restricted:us_only", False),
    ("Remote", {}, "remote_unspecified", True),
])
def test_classify_location(loc, kw, bucket, primary):
    li = classify_location(loc, "", **kw)
    assert (li.bucket, li.primary) == (bucket, primary)


def test_restricted_with_sponsorship_is_primary():
    li = classify_location("New York, NY", "We offer visa sponsorship available for this role.")
    assert li.bucket == "restricted:us_only" and li.primary


def test_agency_detection():
    assert detect_agency("TalentHunt Recruitment", "Our client, Zeta, is hiring a design lead") == (True, "Zeta")
    assert detect_agency("Acme Staffing", "We are hiring for a fast growing startup")[0] is True
    assert detect_agency("Figma", "Join our design team") == (False, None)


# ---------- dedupe ----------
def test_same_role_rules():
    assert is_same_role("Brex", "Staff Product Designer", "Brex Inc", "Staff Product Designer (Remote)")
    assert not is_same_role("Brex", "Staff Product Designer, AI", "Brex", "Staff Product Designer")
    assert not is_same_role("Brex", "Senior Product Designer, Payments", "Brex", "Senior Product Designer, Billing")
    assert norm_title("Sr. Product Designer - Remote") == norm_title("Senior Product Designer")


# ---------- pipeline on an in-memory DB ----------
@pytest.fixture
def session(tmp_path):
    engine = get_engine(tmp_path / "p1.db")
    migrate(engine)
    with Session(engine) as s:
        yield s


def _raw(site, company, title, loc="Bengaluru, India", ext=None, desc=LONG, days=3, **extra):
    return RawJob(site=site, source_url=f"https://{site}.example/{company}/{title}".replace(" ", "-"),
                  external_id=ext, company=company, title=title, location=loc, description=desc,
                  posted_at=dt.datetime.now(dt.UTC) - dt.timedelta(days=days), extra=extra)


def test_pipeline_filters_dedupes_and_scores(session):
    raws = [
        _raw("greenhouse", "Acme", "Lead Product Designer", ext="gh:acme:1"),
        _raw("himalayas", "Acme", "Lead Product Designer", ext="h:1"),               # duplicate of ATS row
        _raw("greenhouse", "SpeedRadio", "Design Lead", ext="gh:sr:1"),              # excluded company
        _raw("lever", "TalentHunt Recruitment", "Senior Product Designer", ext="l:1",
             desc="We are hiring on behalf of a client." + LONG),                    # agency, no client named
        _raw("lever", "Cheap Co", "Senior Product Designer", ext="l:2",
             desc="Salary: ₹20,00,000 - ₹25,00,000 per annum." + LONG),              # below floor
        _raw("greenhouse", "Old Co", "Staff Product Designer", ext="gh:old:1", days=200),  # stale
        _raw("greenhouse", "US Co", "Principal Product Designer", loc="New York, NY", ext="gh:us:1"),
    ]
    store_raw_jobs(session, raws)
    session.commit()
    normalize(session, CFG)
    assert dedupe(session) == 1
    st = filter_and_score(session, CFG)
    assert st["scored"] >= 2
    jobs = {(j.company, j.site): j for j in session.exec(select(Job)).all()}
    reasons = {k: json.loads(j.filter_reasons_json) for k, j in jobs.items()}
    assert any(r.startswith("duplicate_of") for r in reasons[("Acme", "himalayas")])
    assert reasons[("SpeedRadio", "greenhouse")] == ["excluded_company"]
    assert "agency_without_named_client" in reasons[("TalentHunt Recruitment", "lever")]
    assert any(r.startswith("salary_below_floor") for r in reasons[("Cheap Co", "lever")])
    assert any(r.startswith("stale") for r in reasons[("Old Co", "greenhouse")])
    us = jobs[("US Co", "greenhouse")]
    assert session.exec(select(Score).where(Score.job_id == us.id)).one().eligible is False
    apps = {a.job_id: a.status for a in session.exec(select(Application)).all()}
    assert apps[jobs[("Acme", "greenhouse")].id] == Status.scored
    assert apps[jobs[("SpeedRadio", "greenhouse")].id] == Status.filtered_out


def test_export_csv_lists(session, tmp_path):
    store_raw_jobs(session, [_raw("greenhouse", "Acme", "Lead Product Designer", ext="gh:a:1"),
                             _raw("greenhouse", "US Co", "Lead Product Designer", loc="Austin, TX", ext="gh:u:1")])
    session.commit()
    normalize(session, CFG)
    dedupe(session)
    filter_and_score(session, CFG)
    rows = export_csv(session, CFG, tmp_path / "d.csv")
    lists = {r["company"]: r["list"] for r in rows}
    assert lists["US Co"] == "secondary_restricted"
    assert (tmp_path / "d.csv").read_text(encoding="utf-8-sig").startswith("rank,job_id")


def test_llm_only_for_target_locations_and_limit(session, monkeypatch):
    """Regression: restricted jobs must use the keyword scorer; the limit caps only LLM calls."""
    from jobengine import score as score_mod

    calls = []

    class FakeLLM:
        model = "fake-llm"

        def score(self, job, bucket, sal):
            calls.append(job.company)
            r = HeuristicScorer(CFG).score(job, bucket, sal, None, True, [])
            return r.model_copy(update={"model": "fake-llm"})

    monkeypatch.setattr(score_mod, "get_scorer", lambda cfg: FakeLLM())
    store_raw_jobs(session, [
        _raw("greenhouse", "IndiaCo", "Lead Product Designer", ext="gh:i:1", days=5),
        _raw("greenhouse", "IndiaCo2", "Staff Product Designer", ext="gh:i:2", days=9),
        _raw("greenhouse", "USCo", "Lead Product Designer", loc="Austin, TX", ext="gh:u:1", days=1),
    ])
    session.commit()
    normalize(session, CFG)
    dedupe(session)
    st = filter_and_score(session, CFG, limit=1)
    assert calls == ["IndiaCo"] and st["score_errors"] == []
    models = {j.company: s.model for j, s in session.exec(select(Job, Score).where(Score.job_id == Job.id)).all()}
    assert models == {"IndiaCo": "fake-llm", "USCo": "rules-v2"}


def test_dashboard_builds(session, tmp_path):
    from jobengine.dashboard import build

    store_raw_jobs(session, [_raw("greenhouse", "Acme", "Lead Product Designer", ext="gh:a:1")])
    session.commit()
    normalize(session, CFG)
    dedupe(session)
    filter_and_score(session, CFG)
    html = build(session, CFG, tmp_path / "dash.html").read_text(encoding="utf-8")
    assert "Lead Product Designer" in html and "</script>" in html
    assert "<\\/" in html or "</b" not in html.split('id="data"')[1].split("</script>")[0]


# ---------- scoring guardrails ----------
def test_clamp_respects_weights_and_portfolio_whitelist():
    s = LLMScore(seniority=SubScore(points=99, reason="x"), skills=SubScore(points=25, reason="x"),
                 compensation=SubScore(points=-5, reason="x"), location=SubScore(points=15, reason="x"),
                 ai_code=SubScore(points=10, reason="x"), company=SubScore(points=5, reason="x"),
                 eligible=True, eligibility_issues=[], missing_skills=["Rive"],
                 portfolio_projects=["Polaris", "Invented Project"], why_match="w", salary_note="not listed")
    r = _clamp(s, CFG, "m")
    assert r.seniority == 25 and r.compensation == 0 and r.total == 80
    assert r.portfolio == ["Polaris"]


def test_heuristic_scorer_runs_without_key():
    job = Job(site="greenhouse", source_url="u", company="Acme", title="Lead Product Designer", description=LONG)
    r = HeuristicScorer(CFG).score(job, "india", "not listed", None, True, ["ai_native"])
    assert 0 <= r.total <= 100 and r.seniority == 25 and r.model == "rules-v2"


# ---------- imports ----------
def test_account_sites_are_never_fetched(session):
    msg, n = import_url(session, "https://www.linkedin.com/jobs/view/1234567890/")
    assert n == 0 and "import-only" in msg
    assert account_site("https://www.naukri.com/job-listings-x") == "Naukri"


def test_alert_email_links():
    links = links_from_email(FIX / "linkedin_alert.eml")
    urls = [x["url"] for x in links]
    assert "https://www.linkedin.com/comm/jobs/view/4000000001" in urls
    assert "https://jobs.lever.co/beta/abc-123" in urls
