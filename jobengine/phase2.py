"""Phase 2 orchestration: export a tailoring request, apply tailored content (verify -> render), diff view."""

from __future__ import annotations

import html
import json
import re
from pathlib import Path

from pydantic import ValidationError
from sqlmodel import Session, select

from .config import ROOT, Config
from .db import Application, EventLog, Job, Status, log_event, set_status
from .render import job_dir, render_job
from .tailor import Tailoring, best_match, rules_tailor, verify_cover_letter, verify_traceability

MAX_ATTEMPTS = 2  # first try + one regeneration (spec §6 guardrail)


def _job_app(session: Session, job_id: int) -> tuple[Job, Application]:
    job = session.get(Job, job_id)
    app = session.exec(select(Application).where(Application.job_id == job_id)).first() if job else None
    if not job or not app:
        raise ValueError(f"job {job_id} not found")
    return job, app


def export_request(session: Session, cfg: Config, job_ids: list[int], path: Path) -> int:
    jobs = []
    for jid in job_ids:
        job, _ = _job_app(session, jid)
        jobs.append({"job_id": job.id, "company": job.client_company or job.company, "title": job.title,
                     "location": job.location, "url": job.source_url, "description": job.description or ""})
    payload = {
        "rules": [
            "Resume: headline must be one of profile.headline_variants exactly.",
            "Summary: sentences must be close rewordings (>=85% similar) of profile summary sentences, "
            "proof_points or bullets. Lead with the sentence most relevant to the job.",
            "Roles: every profile role, with title/company/start/end copied exactly; 1-5 bullets each, chosen "
            "and ordered for the job; each bullet a light rewording (>=85% similar) of that role's bullets.",
            "Skills/tools: subsets of profile.skills/tools, reordered for the job. No new numbers anywhere.",
            "Cover letter: follow voice.md; source_snippet must be copied verbatim from the job description; "
            "every number and proper noun must come from profile.yaml or the job post.",
        ],
        "voice_md": cfg.voice,
        "profile": json.loads(cfg.profile.model_dump_json()),
        "jobs": jobs,
        "output_shape": {"job_id": 0, "resume": {"headline": "", "summary": "", "roles": [
            {"title": "", "company": "", "start": "", "end": "", "bullets": [""]}], "skills": [], "tools": []},
            "cover_letter": {"paragraphs": ["", "", ""], "source_snippet": ""}},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
    return len(jobs)


def _attempts(session: Session, app_id: int) -> int:
    return len(session.exec(select(EventLog).where(EventLog.application_id == app_id,
                                                  EventLog.type == "tailor_rejected")).all())


def apply_tailoring(session: Session, cfg: Config, t: Tailoring, run_dir: Path, source: str) -> dict:
    """Verify, then render. Returns {"status", "errors", ...}. Never renders unverified content."""
    job, app = _job_app(session, t.job_id)
    # approved: the owner clicked Apply before a resume existed; the apply step tailors it first and the
    # owner's approval stays in place.
    if app.status not in (Status.scored, Status.tailored, Status.needs_input, Status.approved):
        return {"status": "skipped", "errors": [f"application is '{app.status}', not ready for tailoring"]}
    was_approved = app.status == Status.approved
    company = job.client_company or job.company
    errors = verify_traceability(t.resume, cfg)
    if t.cover_letter:
        errors += verify_cover_letter(t.cover_letter, cfg, job.description or "", company, job.title)
    if errors:
        attempts = _attempts(session, app.id) + 1
        log_event(session, "tailor_rejected", {"source": source, "errors": errors[:20], "attempt": attempts},
                  app.id)
        session.flush()
        if attempts >= MAX_ATTEMPTS:
            app.flagged_questions_json = json.dumps(errors[:20])
            set_status(session, app, Status.needs_input, detail=f"tailoring failed {attempts}x")
        session.commit()
        return {"status": "needs_input" if attempts >= MAX_ATTEMPTS else "rejected", "errors": errors,
                "attempt": attempts}
    out = job_dir(run_dir, company, job.title)
    (out / "tailoring.json").write_text(t.model_dump_json(indent=1), encoding="utf-8")
    res = render_job(cfg, out, company, job.title, t.resume, t.cover_letter)
    if res["errors"]:
        log_event(session, "render_failed", {"errors": res["errors"]}, app.id)
        set_status(session, app, Status.needs_input, detail="render check failed")
        session.commit()
        return {"status": "needs_input", "errors": res["errors"]}
    app.resume_path, app.cover_path = res["resume"], res["cover"]
    notes = []
    if not t.cover_letter:
        notes.append("no cover letter yet")
    if re.search(r"\bfounding (product )?design|directly with the founders|y ?combinator|\byc\b",
                 f"{job.title} {job.description}", re.I) or \
            job.site in ("wellfound",):
        designed = ROOT / "assets" / "designed_resume.pdf"
        notes.append(f"founder-led: also attach {designed}" + ("" if designed.exists() else " (file not added yet)"))
    app.notes = "; ".join(notes) or None
    if was_approved:
        session.add(app)
        log_event(session, "tailored", {"detail": f"{source}; resume {res['resume_pages']}p; stays approved"}, app.id)
    else:
        set_status(session, app, Status.tailored, detail=f"{source}; resume {res['resume_pages']}p")
    session.commit()
    return {"status": "tailored", "errors": [], **res, "notes": notes}


def import_tailoring(session: Session, cfg: Config, path: Path, run_dir: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for item in data if isinstance(data, list) else [data]:
        try:
            t = Tailoring.model_validate(item)
        except ValidationError as e:
            out.append({"job_id": item.get("job_id"), "status": "invalid", "errors": [str(e.errors()[0])]})
            continue
        out.append({"job_id": t.job_id, **apply_tailoring(session, cfg, t, run_dir, "claude-code-session")})
    return out


def rules(session: Session, cfg: Config, job_ids: list[int], run_dir: Path) -> list[dict]:
    out = []
    for jid in job_ids:
        job, _ = _job_app(session, jid)
        t = rules_tailor(jid, job.title, job.description or "", cfg)
        out.append({"job_id": jid, **apply_tailoring(session, cfg, t, run_dir, "rules-tailor")})
    return out


# ---------------- diff view ----------------
def diff_view(session: Session, cfg: Config, run_dir: Path) -> Path:
    blocks = []
    for f in sorted(run_dir.glob("*/tailoring.json")):
        t = Tailoring.model_validate_json(f.read_text(encoding="utf-8"))
        job = session.get(Job, t.job_id)
        rows = []
        for e in cfg.profile.experience:
            role = next((r for r in t.resume.roles if r.company == e.company and r.start == e.start), None)
            used = {}
            for i, b in enumerate(role.bullets if role else []):
                m, score = best_match(b, e.bullets)
                used[m] = (i + 1, b, score)
            for mb in e.bullets:
                if mb in used:
                    pos, tb, score = used[mb]
                    same = tb.strip() == mb.strip()
                    rows.append(f"<tr class='used'><td>{html.escape(e.company)}</td><td>#{pos}</td>"
                                f"<td>{html.escape(mb)}</td><td>{'verbatim' if same else html.escape(tb)}</td>"
                                f"<td>{score:.0f}</td></tr>")
                else:
                    rows.append(f"<tr class='unused'><td>{html.escape(e.company)}</td><td>–</td>"
                                f"<td>{html.escape(mb)}</td><td>not used</td><td></td></tr>")
        blocks.append(
            f"<h2>{html.escape(job.client_company or job.company)} — {html.escape(job.title)} <small>#{job.id}</small>"
            f"</h2><p><b>Headline:</b> {html.escape(t.resume.headline)}<br><b>Summary:</b> "
            f"{html.escape(t.resume.summary)}<br><b>Skills order:</b> {html.escape(' · '.join(t.resume.skills))}</p>"
            "<table><tr><th>Role</th><th>Pos</th><th>Master bullet</th><th>In this resume</th><th>Match</th></tr>"
            + "".join(rows) + "</table>"
            + (f"<p><b>Cover letter cites:</b> “{html.escape(t.cover_letter.source_snippet)}”</p>"
               if t.cover_letter else ""))
    page = ("<!DOCTYPE html><meta charset='utf-8'><title>Tailoring diff</title><style>body{font:14px/1.5 "
            "system-ui,sans-serif;max-width:1100px;margin:30px auto;padding:0 20px;color:#1b1c1e}table{border-collapse:"
            "collapse;width:100%;font-size:13px;margin-bottom:12px}td,th{border-bottom:1px solid #e5e5e5;padding:6px;"
            "vertical-align:top;text-align:left}tr.unused td{color:#9a9da3}tr.used td:nth-child(2){font-weight:600}"
            "h2{margin-top:36px}small{color:#9a9da3;font-weight:400}</style><h1>Which master bullets each resume uses"
            "</h1>" + "".join(blocks))
    out = run_dir / "tailoring_diff.html"
    out.write_text(page, encoding="utf-8")
    return out
