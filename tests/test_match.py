"""Free rules matcher and in-session shortlist import."""

import json

import pytest
from sqlmodel import Session, select

from jobengine.config import load_config
from jobengine.db import Job, Score, get_engine, migrate
from jobengine.match import RulesScorer
from jobengine.pipeline import dedupe, filter_and_score, normalize, store_raw_jobs
from jobengine.shortlist import SESSION_MODEL, export, import_scores
from tests.test_phase1 import LONG, _raw

CFG = load_config()
JD = """About the role
We are a Series B startup building AI agents for finance teams.
Requirements:
- 8+ years of product design experience, including leading a design team
- Strong design systems and interaction design skills in Figma
- Comfortable prototyping in code (React, HTML/CSS)
- Experience shipping AI products
Nice to have:
- Motion design
"""


def _job(desc, title="Lead Product Designer"):
    return Job(site="greenhouse", source_url="u", company="Acme", title=title, description=desc)


def test_profile_skills_are_derived_not_assumed():
    r = RulesScorer(CFG)
    assert {"design systems", "figma", "coded prototypes", "ai products", "leadership"} <= r.has
    assert "front-end code (React/HTML/CSS)" not in r.has      # profile never claims React/HTML/CSS
    assert "motion design" not in r.has


def test_rules_score_reads_requirements_and_gaps():
    res = RulesScorer(CFG).score(_job(JD), "remote_worldwide", "not listed", None, True, [])
    assert res.seniority == 25 and res.location == 15 and res.eligible
    assert "requested: front-end code (React/HTML/CSS)" in res.gaps
    assert "nice-to-have: motion design" in res.gaps
    assert "8+ years" in res.reasons["seniority"]
    assert "not listed" in res.reasons["compensation"] and "₹" not in res.reasons["compensation"]
    assert res.company == 5  # Series B in the post


def test_why_match_uses_only_proof_points():
    res = RulesScorer(CFG).score(_job(JD), "india", "not listed", None, True, [])
    evidence = res.reasons["why_match"].split("Evidence: ")[1].rstrip(".")
    for piece in evidence.split(" | "):
        assert piece in CFG.profile.proof_points


@pytest.mark.parametrize("text", [
    "Candidates must be authorized to work in the United States.",
    "We are unable to sponsor visas for this role.",
    "Fluency in German is required.",
])
def test_hard_eligibility_blocks(text):
    res = RulesScorer(CFG).score(_job(JD + "\n" + text), "remote_worldwide", "not listed", None, True, [])
    assert res.eligible is False and res.reasons["eligibility"]


@pytest.mark.parametrize("text,offers", [
    ("Visa sponsorship is available.", True),
    ("We offer relocation assistance to new employees.", True),
    ("Visa sponsorship : Not available at this time", False),
    ("Relocation assistance will not be provided for this role.", False),
    ("We are unable to offer visa sponsorship.", False),
])
def test_offers_support_handles_negation(text, offers):
    from jobengine.normalize import offers_support

    assert offers_support(text) is offers


@pytest.mark.parametrize("text", [
    "Location: Fully remote within the US. Visa sponsorship : Not available at this time",
    "This is a remote position based in the United States. Relocation assistance will not be provided.",
])
def test_us_only_posts_are_ineligible(text):
    res = RulesScorer(CFG).score(_job(JD + "\n" + text), "remote_unspecified", "not listed", None, True, [])
    assert res.eligible is False


def test_country_list_without_india_is_restricted():
    from jobengine.normalize import classify_location

    li = classify_location("Remote", "", remote=True, countries=["United Arab Emirates", "Germany", "France"])
    assert li.primary is False


def test_years_far_above_profile_penalised():
    res = RulesScorer(CFG).score(_job("Requirements:\n- 18+ years of design leadership" + LONG),
                                 "india", "not listed", None, True, [])
    assert res.seniority < 25


def test_portfolio_matches_tags():
    res = RulesScorer(CFG).score(_job("Design our AI hiring platform for recruiters, B2B SaaS." + LONG),
                                 "india", "not listed", None, True, [])
    assert res.portfolio[0] == "Polaris"


# ---------- shortlist export / import ----------
@pytest.fixture
def session(tmp_path):
    engine = get_engine(tmp_path / "s.db")
    migrate(engine)
    with Session(engine) as s:
        yield s


def _scored(session):
    store_raw_jobs(session, [_raw("greenhouse", "Acme", "Lead Product Designer", ext="gh:a:1", desc=JD + LONG)])
    session.commit()
    normalize(session, CFG)
    dedupe(session)
    filter_and_score(session, CFG)
    return session.exec(select(Job)).one()


def _entry(jid, **over):
    sub = {"points": 99, "reason": "r"}
    d = {"job_id": jid, "seniority": sub, "skills": sub, "compensation": sub, "location": sub, "ai_code": sub,
         "company": sub, "eligible": True, "eligibility_issues": [], "missing_skills": ["React"],
         "portfolio_projects": ["Polaris", "Made Up"], "why_match": "w", "salary_note": "not listed"}
    d.update(over)
    return d


def test_shortlist_roundtrip(session, tmp_path):
    job = _scored(session)
    assert export(session, CFG, tmp_path / "shortlist.json", min_rules_score=0) == 1
    payload = json.loads((tmp_path / "shortlist.json").read_text(encoding="utf-8"))
    assert payload["jobs"][0]["job_id"] == job.id and "description" in payload["jobs"][0]
    (tmp_path / "scores.json").write_text(json.dumps([_entry(job.id), _entry(99999)]), encoding="utf-8")
    ok, errors = import_scores(session, CFG, tmp_path / "scores.json")
    assert ok == 1 and errors == ["unknown job_id 99999"]
    s = session.exec(select(Score).where(Score.job_id == job.id)).one()
    assert s.model == SESSION_MODEL and s.total == 100 and json.loads(s.portfolio_json) == ["Polaris"]
    # A later rules run, even with --rescore, must not overwrite the session score.
    filter_and_score(session, CFG, rescore=True)
    assert session.exec(select(Score).where(Score.job_id == job.id)).one().model == SESSION_MODEL


def test_shortlist_rejects_bad_shape(session, tmp_path):
    job = _scored(session)
    bad = _entry(job.id)
    del bad["skills"]
    (tmp_path / "scores.json").write_text(json.dumps([bad]), encoding="utf-8")
    ok, errors = import_scores(session, CFG, tmp_path / "scores.json")
    assert ok == 0 and "skills" in errors[0]
