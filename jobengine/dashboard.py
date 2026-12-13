"""Local status dashboard: one self-contained HTML file built from the database (no server, nothing
leaves the laptop). Regenerated after every run; open with `jobengine dashboard --open`."""

from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlmodel import Session, select

from .config import ROOT, RUNS_DIR, Config
from .db import Application, CompanyCandidate, EventLog, Job, Score
from .phases import CURRENT_PHASE

PIPELINE = ["discovered", "filtered_out", "scored", "tailored", "needs_input", "needs_human", "ready",
            "approved", "rejected", "applied", "failed", "response", "interview", "offer", "closed"]


def _flags(job: Job) -> list[str]:
    try:
        d = json.loads(job.flags_json or "{}")
        return list(d.get("flags", [])) if isinstance(d, dict) else []
    except ValueError:
        return []


def _annual_inr_max(job: Job):
    try:
        d = json.loads(job.flags_json or "{}")
        v = (d.get("annual_inr") or [None, None])[1] if isinstance(d, dict) else None
        return int(v) if v else None
    except (ValueError, TypeError):
        return None


def _app_details(a: Application | None) -> dict:
    from .web import rel

    if a is None:
        return {}
    plan = []
    if a.resume_path:
        pf = Path(a.resume_path).parent / "fill_plan.json"
        if pf.exists():
            try:
                plan = [{"q": x["label"], "a": x["value"], "src": x["source"]}
                        for x in json.loads(pf.read_text(encoding="utf-8")).get("answers", [])]
            except (ValueError, KeyError):
                plan = []
    return {"approved_at": a.approved_at.isoformat(timespec="minutes") if a.approved_at else "",
            "resume": rel(a.resume_path), "cover": rel(a.cover_path),
            "prefill_shot": rel(a.prefill_screenshot), "confirm_shot": rel(a.confirm_screenshot),
            "flagged": json.loads(a.flagged_questions_json or "[]"), "plan": plan,
            "follow_up": a.follow_up_at.date().isoformat() if a.follow_up_at else ""}


def collect(session: Session, cfg: Config, live: bool = False) -> dict:
    from .agent import route
    from .answers import bank_view
    from .apply import form_url
    from .filters import load as load_filters
    from .filters import matches

    flt = load_filters()
    t = cfg.targeting
    scores = {s.job_id: s for s in session.exec(select(Score)).all()}
    apps = {a.job_id: a for a in session.exec(select(Application)).all()}
    now = dt.datetime.now(dt.UTC)
    jobs = []
    for j in session.exec(select(Job)).all():
        s, a = scores.get(j.id), apps.get(j.id)
        reasons = json.loads(j.filter_reasons_json or "[]")
        posted = j.posted_at if (j.posted_at is None or j.posted_at.tzinfo) else j.posted_at.replace(tzinfo=dt.UTC)
        lead = '"lead": true' in (j.flags_json or "")
        if reasons == ["description_missing"] and lead and not j.duplicate_of:
            lst = "lead"                     # clipped from a search page: open the job and click Send again
        elif reasons:
            lst = "duplicate" if j.duplicate_of else "filtered"
        elif s is None:
            lst = "unscored"
        elif not s.eligible:
            lst = "restricted"
        elif s.total >= t.min_fit_score:
            lst = "recommended"
        else:
            lst = "below"
        sr = json.loads(s.reasons_json) if s else {}
        salary = "not listed"
        if j.salary_min or j.salary_max:
            inr = (j.currency or "").upper() == "INR"
            salary = f"{j.currency or ''} {_num(j.salary_min, inr)}–{_num(j.salary_max, inr)} / {j.period or 'year'}"
        jobs.append({
            "id": j.id, "list": lst, "status": a.status if a else "discovered",
            "company": j.client_company or j.company, "via": j.company if j.client_company else "",
            "agency": j.is_agency, "title": j.title, "site": j.site, "location": j.location or "",
            "bucket": j.location_bucket or "", "remote": j.remote_type or "", "salary": salary,
            "inr_max": _annual_inr_max(j), "bonus": j.bonus_text or "", "equity": j.equity_text or "",
            "posted": posted.date().isoformat() if posted else "", "age": (now - posted).days if posted else None,
            "active": j.is_active, "dup": j.duplicate_of, "flags": _flags(j), "filters": reasons,
            "score": s.total if s else None, "eligible": s.eligible if s else None,
            "sub": {k: getattr(s, k) for k in ("seniority", "skills", "compensation", "location", "ai_code",
                                               "company")} if s else {},
            "why": sr.get("why_match", ""), "reasons": {k: v for k, v in sr.items() if k != "why_match"},
            "gaps": json.loads(s.gaps_json) if s else [], "portfolio": json.loads(s.portfolio_json) if s else [],
            "model": s.model if s else "", "apply_url": j.apply_url or "", "source_url": j.source_url,
            "applied_at": a.applied_at.isoformat() if a and a.applied_at else "",
            "notes": a.notes if a and a.notes else "",
            "app": _app_details(a), "form": _form(j, form_url, route),
        })
        jobs[-1]["match"], jobs[-1]["miss"] = matches(jobs[-1], flt)
    events = session.exec(select(EventLog).order_by(EventLog.id.desc()).limit(300)).all()
    job_by_app = {a.id: a.job_id for a in apps.values()}
    app_job = {a.id: a.job_id for a in apps.values()}
    per_job: dict[int, list] = {}
    for e in session.exec(select(EventLog).where(EventLog.application_id.is_not(None))
                          .order_by(EventLog.id.desc())).all():
        jid = app_job.get(e.application_id)
        if jid is not None and len(per_job.setdefault(jid, [])) < 12:
            try:
                d = json.loads(e.detail)
            except ValueError:
                d = {"detail": e.detail}
            per_job[jid].append({"ts": e.ts.strftime("%d %b %H:%M") if e.ts else "", "type": e.type,
                                 "detail": _event_text(e.type, d)})
    for j in jobs:
        j["history"] = per_job.get(j["id"], [])
    titles = {j["id"]: f'{j["company"]} — {j["title"]}' for j in jobs}
    ev = []
    for e in events:
        try:
            d = json.loads(e.detail)
        except ValueError:
            d = {"detail": e.detail}
        jid = job_by_app.get(e.application_id) or (d.get("job_id") if isinstance(d, dict) else None)
        ev.append({"ts": e.ts.isoformat(timespec="minutes") if e.ts else "", "type": e.type,
                   "job": titles.get(jid, ""), "detail": _event_text(e.type, d)})
    status_counts = Counter(j["status"] for j in jobs)
    list_counts = Counter(j["list"] for j in jobs)
    filter_reasons = Counter(r.split(":")[0] for j in jobs if j["list"] == "filtered" for r in j["filters"])
    last_log = _last_run_log()
    comps = cfg.companies.companies
    p = cfg.profile
    pending = []
    if not p.confirmations.email_confirmed:
        pending.append(f"Contact email {p.email} not confirmed")
    if p.availability.notice_period_status != "confirmed":
        pending.append("Notice period pending confirmation")
    if p.availability.earliest_start_date_status != "confirmed":
        pending.append(f"Start date {p.availability.earliest_start_date} is provisional")
    return {
        "generated": dt.datetime.now().strftime("%d %b %Y, %H:%M"), "phase": CURRENT_PHASE,
        "min_score": t.min_fit_score, "jobs": jobs, "events": ev,
        "pipeline": [{"status": s, "n": status_counts.get(s, 0)} for s in PIPELINE],
        "lists": dict(list_counts), "filter_reasons": filter_reasons.most_common(),
        "sites": Counter(j["site"] for j in jobs).most_common(),
        "companies": {"enabled": sum(c.enabled for c in comps), "total": len(comps),
                      "candidates": len(session.exec(select(CompanyCandidate).where(
                          CompanyCandidate.promoted == False)).all())},  # noqa: E712
        "last_run": last_log, "pending": pending,
        "scorer": Counter(j["model"].split("/")[0] for j in jobs if j["model"]).most_common(),
        "filters": flt.model_dump(), "live": live,
        "buckets": sorted({j["bucket"] for j in jobs if j["bucket"]}),
        "cap": t.max_per_site_per_day,
        "questions": bank_view(session) if live else [],
    }


def _form(job, form_url, route) -> dict:
    """ats: how Claude will apply (None = no link); url: why not; test: Playwright test-fill possible."""
    r = route(job)
    kind, _ = form_url(job)
    return {"ats": r["label"] if r["mode"] != "none" else None,
            "url": "No application link for this job: paste one below" if r["mode"] == "none" else r["url"],
            "test": bool(kind)}


def _num(v, inr: bool = False):
    if v is None:
        return "?"
    v = float(v)
    return f"{v / 100000:.0f}L" if inr and v >= 100000 and v % 100000 == 0 else f"{v:,.0f}"


def _event_text(t: str, d) -> str:
    if not isinstance(d, dict):
        return str(d)
    if t == "status_change":
        return f'{d.get("from")} → {d.get("to")}' + (f' · {d["detail"]}' if d.get("detail") else "")
    if t == "discovered":
        return f'from {d.get("site")}'
    return ", ".join(f"{k}: {v}" for k, v in d.items())[:200]


def _last_run_log() -> dict:
    logs = sorted(RUNS_DIR.glob("*/run_log.json"))
    if not logs:
        return {}
    try:
        d = json.loads(logs[-1].read_text(encoding="utf-8"))
    except ValueError:
        return {}
    disc = d.get("discovery", {})
    sc = d.get("scoring", {})
    return {"date": logs[-1].parent.name, "by_source": disc.get("by_source", {}),
            "errors": disc.get("errors", [])[:50], "scored": sc.get("scored"), "filtered": sc.get("filtered"),
            "scorer": sc.get("scorer"), "score_errors": sc.get("score_errors", [])[:20]}


def build(session: Session, cfg: Config, out: Path | None = None) -> Path:
    env = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=select_autoescape(["html", "j2"]))
    data = collect(session, cfg)
    html = env.get_template("dashboard.html.j2").render(
        data_json=json.dumps(data, default=str).replace("</", "<\\/"), d=data)
    out = out or RUNS_DIR / "dashboard.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out
