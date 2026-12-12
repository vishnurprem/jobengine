"""In-session scoring without API credit.

`jobengine shortlist export` writes the best rules-scored jobs to runs/<date>/shortlist.json.
Claude Code (in this desktop app, on your subscription) reads it and writes shortlist_scores.json.
`jobengine shortlist import` validates every entry with the same schema and limits as the API scorer
(points clamped to the rubric, portfolio names whitelisted, unknown job ids rejected) and stores them as
model="claude-code-session". Rules re-scoring never overwrites these."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import ValidationError
from sqlmodel import Session, select

from .config import Config
from .db import Application, Job, Score, Status, log_event, set_status
from .score import FALLBACK_MODELS, LLMScore, _clamp

SESSION_MODEL = "claude-code-session"


def export(session: Session, cfg: Config, path: Path, n: int = 25, min_rules_score: int = 45) -> int:
    t = cfg.targeting
    rows = session.exec(select(Job, Score).where(Score.job_id == Job.id)).all()
    picked = [(j, s) for j, s in rows if s.eligible and s.model in FALLBACK_MODELS and s.total >= min_rules_score
              and json.loads(j.filter_reasons_json or "[]") == []]
    picked.sort(key=lambda r: -r[1].total)
    picked = picked[:n]
    w = t.rubric.model_dump()
    payload = {
        "instructions": (
            "Score each job for the candidate using ONLY facts in profile.yaml. Return a JSON list, one object "
            "per job, with keys: job_id, seniority, skills, compensation, location, ai_code, company (each "
            "{points, reason}), eligible, eligibility_issues, missing_skills, portfolio_projects, why_match, "
            "salary_note. Max points per factor: " + json.dumps(w) + ". Do not invent salary numbers."),
        "portfolio_projects": [p.name for p in cfg.profile.portfolio_projects],
        "proof_points": cfg.profile.proof_points,
        "jobs": [{
            "job_id": j.id, "title": j.title, "company": j.client_company or j.company, "location": j.location,
            "location_bucket": j.location_bucket, "salary": _salary(j), "posted": str(j.posted_at or "")[:10],
            "rules_score": s.total, "url": j.source_url, "description": (j.description or "")[:5000],
        } for j, s in picked],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
    return len(picked)


def _salary(j: Job) -> str:
    if j.salary_min is None and j.salary_max is None:
        return "not listed"
    return f"{j.currency} {j.salary_min}-{j.salary_max} per {j.period or 'year'} (base)"


def import_scores(session: Session, cfg: Config, path: Path) -> tuple[int, list[str]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data["scores"] if isinstance(data, dict) else data
    ok, errors = 0, []
    for item in items:
        jid = item.get("job_id")
        job = session.get(Job, jid) if isinstance(jid, int) else None
        if job is None:
            errors.append(f"unknown job_id {jid!r}")
            continue
        try:
            parsed = LLMScore.model_validate({k: v for k, v in item.items() if k != "job_id"})
        except ValidationError as e:
            errors.append(f"job {jid}: {e.errors()[0]['loc']} {e.errors()[0]['msg']}")
            continue
        res = _clamp(parsed, cfg, SESSION_MODEL)
        if "secondary_location" in (job.flags_json or ""):
            res.eligible = False
        for old in session.exec(select(Score).where(Score.job_id == job.id)).all():
            session.delete(old)
        session.add(Score(job_id=job.id, total=res.total, seniority=res.seniority, skills=res.skills,
                          compensation=res.compensation, location=res.location, ai_code=res.ai_code,
                          company=res.company, eligible=res.eligible, reasons_json=json.dumps(res.reasons),
                          gaps_json=json.dumps(res.gaps), portfolio_json=json.dumps(res.portfolio),
                          model=SESSION_MODEL))
        app = session.exec(select(Application).where(Application.job_id == job.id)).first()
        if app:
            if app.status in (Status.discovered, Status.filtered_out):
                set_status(session, app, Status.scored, detail=f"{res.total} ({SESSION_MODEL})")
            else:
                log_event(session, "rescored", {"job_id": job.id, "total": res.total, "model": SESSION_MODEL},
                          app.id)
        ok += 1
    session.commit()
    return ok, errors
