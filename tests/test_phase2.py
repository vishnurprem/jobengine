"""Phase 2: traceability guardrail (R1), cover-letter rules, rendering checks, status flow."""

import json

import pytest
from sqlmodel import Session, select

from jobengine.config import load_config
from jobengine.db import Application, Status, get_engine, migrate
from jobengine.phase2 import apply_tailoring
from jobengine.pipeline import dedupe, filter_and_score, normalize, store_raw_jobs
from jobengine.tailor import (
    CoverLetter,
    Tailoring,
    proper_nouns,
    rules_tailor,
    verify_cover_letter,
    verify_traceability,
)
from tests.test_phase1 import LONG, _raw

CFG = load_config()
P = CFG.profile
JD = ("Mastra is the open-source TypeScript framework for building AI agents. Figure out how to simplify the "
      "Figma-to-code workflow to accelerate prototyping, and reduce the gap between design and implementation. "
      + LONG)


def _resume():
    return rules_tailor(1, "Founding Product Designer", JD, CFG).resume


def _letter(**over):
    paras = [
        "Mastra is the open-source TypeScript framework for building AI agents, and your post asks a designer to "
        "simplify the Figma-to-code workflow to accelerate prototyping. That is the part of product design I "
        "enjoy most, and the reason this founding role stands out to me.",
        "At SpeedRadio I own product design end to end across iOS, Android and web, working directly with the "
        "founders. I ship prototypes as working code; the front-end team builds from them and QA tests against "
        "them, so design intent survives implementation. Before that I designed Polaris, an AI staffing product "
        "that secured $5M in seed funding, and at Proicere Digital I shipped the BAM admin panel with "
        "AI-assisted development; it is still in production.",
        "You can see the work at vishnurprem.com. I would welcome a conversation about where design can help "
        "Mastra next, and how I could help close the gap between design and implementation for your team.",
    ]
    d = {"paragraphs": paras, "source_snippet": "simplify the Figma-to-code workflow to accelerate prototyping"}
    d.update(over)
    return CoverLetter(**d)


# ---------- resume guardrail ----------
def test_rules_tailor_always_traceable():
    assert verify_traceability(_resume(), CFG) == []


def test_light_rewording_passes():
    r = _resume()
    b = r.roles[0].bullets[0]
    r.roles[0].bullets[0] = b.replace("Own ", "Owning ", 1) if b.startswith("Own ") else b + ""
    assert verify_traceability(r, CFG) == []


def test_fabricated_bullet_fails():
    r = _resume()
    r.roles[0].bullets.append("Led a 20-person design org and grew revenue 3x with a new pricing model.")
    errs = verify_traceability(r, CFG)
    assert any("not traceable" in e for e in errs) and any("number 20" in e for e in errs)


def test_new_number_fails_even_in_close_rewording():
    r = _resume()
    r.roles[1].bullets = ["Improved engineering efficiency by 45% through a streamlined design-to-development "
                          "handoff."]
    assert any("number 45" in e for e in verify_traceability(r, CFG))


def test_titles_companies_dates_must_be_exact():
    r = _resume()
    r.roles[0].title = "Head of Product Design"
    assert any("do not match profile exactly" in e for e in verify_traceability(r, CFG))
    r = _resume()
    r.roles[1].start = "2023-06"
    assert any("do not match profile exactly" in e for e in verify_traceability(r, CFG))


def test_unknown_skill_tool_and_headline_fail():
    r = _resume()
    r.skills.append("Swift")
    r.tools.append("Cursor")
    r.headline = "Principal Designer"
    errs = verify_traceability(r, CFG)
    assert any("skill not in profile" in e for e in errs)
    assert any("tool not in profile" in e for e in errs)
    assert any("headline" in e for e in errs)


def test_invented_summary_sentence_fails():
    r = _resume()
    r.summary = "Award-winning designer who scaled a unicorn to 50 million users."
    assert verify_traceability(r, CFG)


# ---------- cover letter ----------
def test_good_letter_passes():
    assert verify_cover_letter(_letter(), CFG, JD, "Mastra", "Founding Product Designer") == []


def test_snippet_must_be_verbatim():
    errs = verify_cover_letter(_letter(source_snippet="you are building the best agent platform"), CFG, JD,
                               "Mastra", "Founding Product Designer")
    assert any("verbatim" in e for e in errs)


def test_banned_phrase_and_invented_facts_fail():
    paras = list(_letter().paragraphs)
    paras[0] = "I am writing to express my passionate interest. " + paras[0]
    paras[1] += " At Google I grew retention 40%."
    errs = verify_cover_letter(_letter(paragraphs=paras), CFG, JD, "Mastra", "Founding Product Designer")
    joined = " ".join(errs)
    assert "banned phrase" in joined and "number 40" in joined and "Google" in joined


def test_length_limits():
    errs = verify_cover_letter(_letter(paragraphs=["Short.", "Polaris secured $5M in seed funding.",
                                                   "vishnurprem.com"]), CFG, JD, "Mastra", "x")
    assert any("length" in e for e in errs)


def test_proper_nouns_ignore_sentence_starts():
    assert proper_nouns("The team at Mastra. This is good.") == {"Mastra"}
    assert proper_nouns("Setting strategy is my work. Earlier, I led design.") == set()
    assert proper_nouns("Google hired me. Earlier I was at Meta.") == {"Google", "Meta"}


# ---------- apply: verify -> render -> status ----------
@pytest.fixture
def session(tmp_path):
    engine = get_engine(tmp_path / "t.db")
    migrate(engine)
    with Session(engine) as s:
        store_raw_jobs(s, [_raw("greenhouse", "Mastra", "Founding Product Designer", ext="gh:m:1", desc=JD)])
        s.commit()
        normalize(s, CFG)
        dedupe(s)
        filter_and_score(s, CFG)
        yield s


def _app(s):
    return s.exec(select(Application)).one()


def test_rejected_twice_goes_to_needs_input_and_never_renders(session, tmp_path):
    bad = _resume()
    bad.roles[0].bullets = ["Invented a time machine for 7 clients."]
    t = Tailoring(job_id=1, resume=bad)
    r1 = apply_tailoring(session, CFG, t, tmp_path, "test")
    assert r1["status"] == "rejected" and _app(session).status == Status.scored
    r2 = apply_tailoring(session, CFG, t, tmp_path, "test")
    assert r2["status"] == "needs_input" and _app(session).status == Status.needs_input
    assert not list(tmp_path.glob("**/*.pdf"))
    assert json.loads(_app(session).flagged_questions_json)


@pytest.mark.slow
def test_verified_content_renders_ats_safe_pdfs(session, tmp_path):
    t = Tailoring(job_id=1, resume=_resume(), cover_letter=_letter())
    res = apply_tailoring(session, CFG, t, tmp_path, "test")
    assert res["status"] == "tailored", res["errors"]
    assert res["resume_pages"] <= 2
    app = _app(session)
    assert app.status == Status.tailored and app.resume_path.endswith("Vishnu_R_Prem_Resume_Mastra.pdf")
    assert "founder-led" in (app.notes or "")
    txt = next(tmp_path.glob("**/Vishnu_R_Prem_Resume_Mastra.txt")).read_text(encoding="utf-8")
    assert "Vishnu R Prem" in txt and "SpeedRadio" in txt
