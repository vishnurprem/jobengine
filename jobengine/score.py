"""Fit scoring (decision 11 rubric). LLM reads the job semantically; code enforces weights and
hard eligibility. Default scorer is the free rules matcher (match.py); the API scorer is opt-in
(targeting.yaml scorer: llm). Scores written in a Claude Code session are imported by review.py."""

from __future__ import annotations

import json
import os

from pydantic import BaseModel, Field

from .config import Config

PROMPT_VERSION = "score-v1"


class SubScore(BaseModel):
    points: int = Field(description="Points awarded, from 0 up to this factor's maximum")
    reason: str = Field(description="One line explaining the points, citing the job post")


class LLMScore(BaseModel):
    seniority: SubScore
    skills: SubScore
    compensation: SubScore
    location: SubScore
    ai_code: SubScore
    company: SubScore
    eligible: bool = Field(description="False if a hard requirement rules the candidate out")
    eligibility_issues: list[str] = Field(description="Hard blockers: work authorisation, location, "
                                                      "required degree/language, years far above, etc.")
    missing_skills: list[str] = Field(description="Must-haves in the post not evidenced by the profile")
    portfolio_projects: list[str] = Field(description="Names chosen ONLY from the given portfolio list")
    why_match: str = Field(description="Two sentences: why this job fits, grounded in profile facts")
    salary_note: str = Field(description="What the post says about base/bonus/equity, or 'not listed'")


class ScoreResult(BaseModel):
    total: int
    seniority: int
    skills: int
    compensation: int
    location: int
    ai_code: int
    company: int
    eligible: bool
    reasons: dict[str, str]
    gaps: list[str]
    portfolio: list[str]
    model: str


def _system_prompt(cfg: Config) -> str:
    p, t = cfg.profile, cfg.targeting
    w = t.rubric
    comp = t.compensation
    profile_view = {
        "headline_variants": p.headline_variants, "summary": p.summary,
        "experience": [e.model_dump() for e in p.experience], "skills": p.skills, "tools": p.tools,
        "certifications": p.certifications, "education": p.education, "proof_points": p.proof_points,
    }
    return f"""You score job postings for one candidate. Be strict and evidence-based.

CANDIDATE PROFILE (the only facts about the candidate; never assume skills that are not here):
{json.dumps(profile_view, indent=1, default=str)}

Candidate is based in Trivandrum, India; Indian citizen; needs visa sponsorship to work outside India;
open to relocating to Dubai. Treat titles semantically: e.g. "Staff Product Designer", "Design Engineer",
"Founding Designer", "UX Engineer", "AI Experience Designer" can all fit.

RUBRIC (points; respect each maximum):
- seniority (max {w.seniority}): Lead/Staff/Principal/Head/Director/Founding designer = full; Senior Product
  Designer ~ {round(w.seniority * 0.72)}; mid-level or below = 0. Also penalise if required years are far
  above 10+.
- skills (max {w.skills}): how well the post's must-haves are covered by profile bullets/skills/tools.
- compensation (max {w.compensation}): targets — minimum INR {comp.floor_inr_per_year:,}/yr base, preferred
  INR {comp.preferred_inr_per_year:,}+; international remote INR {comp.international_remote_inr_per_year.min:,.0f}
  to {comp.international_remote_inr_per_year.max:,.0f}+; Dubai AED {comp.dubai_aed_per_month.min:,.0f}-
  {comp.dubai_aed_per_month.max:,.0f}/month. Compare BASE salary only. If salary is not listed, give about
  half marks based on company type and region, say "not listed", and do NOT invent a number.
- location (max {w.location}): remote worldwide / remote India / remote APAC incl. India / Dubai-UAE /
  India = full. Remote with unclear region = partial. Restricted to US/UK/EU without sponsorship = 0.
- ai_code (max {w.ai_code}): AI products, agentic UX, design engineering, coded prototypes.
- company (max {w.company}): funded startup / strong product company = full; services firm = about half.

Hard eligibility: set eligible=false only for real blockers in the post (e.g. must be US-based / US work
authorisation with no sponsorship, required degree or language the profile lacks).
portfolio_projects must be chosen only from: {[pp.name for pp in p.portfolio_projects]}.
Keep every reason to one line."""


def _job_text(job, loc_bucket: str | None, salary_line: str) -> str:
    desc = (job.description or "")[:14000]
    return (f"TITLE: {job.title}\nCOMPANY: {job.client_company or job.company}\n"
            f"LOCATION: {job.location} (classified: {loc_bucket})\nSALARY: {salary_line}\n"
            f"POSTED: {job.posted_at}\n\nDESCRIPTION:\n{desc}")


def _clamp(s: LLMScore, cfg: Config, model: str) -> ScoreResult:
    w = cfg.targeting.rubric.model_dump()
    pts = {k: max(0, min(getattr(s, k).points, w[k])) for k in w}
    allowed = {pp.name for pp in cfg.profile.portfolio_projects}
    reasons = {k: getattr(s, k).reason for k in w}
    reasons["why_match"] = s.why_match
    reasons["salary_note"] = s.salary_note
    if s.eligibility_issues:
        reasons["eligibility"] = "; ".join(s.eligibility_issues)
    return ScoreResult(total=sum(pts.values()), **pts, eligible=s.eligible, reasons=reasons,
                       gaps=s.missing_skills + [f"eligibility: {x}" for x in s.eligibility_issues],
                       portfolio=[x for x in s.portfolio_projects if x in allowed], model=model)


class LLMScorer:
    def __init__(self, cfg: Config):
        import anthropic

        self.cfg = cfg
        self.model = os.environ.get("JOBENGINE_MODEL") or cfg.targeting.model
        self.client = anthropic.Anthropic()
        self.system = [{"type": "text", "text": _system_prompt(cfg), "cache_control": {"type": "ephemeral"}}]

    def score(self, job, loc_bucket: str | None, salary_line: str) -> ScoreResult:
        resp = self.client.messages.parse(
            model=self.model,
            max_tokens=8000,
            system=self.system,
            output_config={"effort": "medium"},
            messages=[{"role": "user", "content": _job_text(job, loc_bucket, salary_line)}],
            output_format=LLMScore,
        )
        if resp.stop_reason == "refusal" or resp.parsed_output is None:
            raise RuntimeError(f"model returned no score (stop_reason={resp.stop_reason})")
        return _clamp(resp.parsed_output, self.cfg, f"{self.model}/{PROMPT_VERSION}")


# ---------------- scorer selection ----------------
# Scores that are cheap to recompute; anything else (LLM, Claude Code session) is never overwritten by them.
FALLBACK_MODELS = {"heuristic-v1", "rules-v2"}


def HeuristicScorer(cfg: Config):  # noqa: N802 - kept for callers/tests; the free scorer is now RulesScorer
    from .match import RulesScorer

    return RulesScorer(cfg)


def get_scorer(cfg: Config):
    """Free rules matcher unless targeting.yaml sets scorer: llm AND an API credential exists."""
    from dotenv import load_dotenv

    from .config import ROOT
    from .match import RulesScorer

    if os.environ.get("JOBENGINE_SCORER") == "heuristic" or cfg.targeting.scorer != "llm":
        return RulesScorer(cfg)
    load_dotenv(ROOT / ".env")
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return LLMScorer(cfg)
    return RulesScorer(cfg)
