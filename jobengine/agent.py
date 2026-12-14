"""Apply through Claude Code + Claude in Chrome (owner's decision 2026-12-13).

JobEngine keeps discovery, scoring, tailoring and tracking. Applying is done by Claude in the owner's own Chrome,
which can handle any form (custom questions, any ATS, LinkedIn Easy Apply…). Claude talks to JobEngine only through
`jobengine agent …` commands defined here:

  brief  <job>                 everything needed to apply: route, documents, profile facts, known answers, limits
  answer <job> --question …    look a question up (rules over profile/form_answers, then the question bank)
  learn  <job> --question …    record a new question + Claude's answer (sensitive ones wait for the owner)
  result <job> --status …      applied | needs_input | needs_human | failed | skipped
  ingest <file.json>           jobs Claude read from LinkedIn / Indeed / Naukri searches in Chrome

Only jobs the owner approved in the dashboard (status approved) can be applied to (R2).
"""

from __future__ import annotations

import datetime as dt
import json
import random
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from sqlmodel import Session, select

from . import answers as bank
from .config import Config
from .db import Application, EventLog, Job, Status, log_event, set_status, utcnow
from .imports import account_site, site_slug

BOARDS = {"linkedin", "naukri", "indeed"}
AGENT_RESULTS = {"applied", "needs_input", "needs_human", "failed", "skipped"}


# ---------------- where to apply ----------------
def route(job: Job) -> dict:
    """{'mode': employer|board|none, 'url', 'key' (daily-cap bucket), 'label'}"""
    from .apply import form_url

    extra = json.loads(job.flags_json or "{}") if job.flags_json else {}
    extra = extra if isinstance(extra, dict) else {}
    override = extra.get("form_url")
    meta = extra.get("_extra") or {}
    kind, url = form_url(job)
    if kind:   # Claude opens the human-facing posting (embed URLs can redirect to a careers home page)
        return {"mode": "employer", "url": override or job.apply_url or url, "key": kind, "label": f"{kind} form"}
    candidates = [override, job.apply_url, job.source_url]
    boards = ("himalayas.app", "uxjobs.io", "weworkremotely.com", "jobicy.com", "arbeitnow.com")
    employer = next((u for u in candidates if u and u.startswith("http") and not account_site(u)
                     and not any(b in u for b in boards)), None)
    if employer:
        host = urlparse(employer).netloc.lower().removeprefix("www.")
        return {"mode": "employer", "url": employer, "key": host, "label": f"employer site ({host})"}
    board_url = next((u for u in candidates if u and account_site(u)), None)
    if board_url:
        board = site_slug(account_site(board_url))
        how = {"company_site": "company site via " + board, "easy_apply": board + " Easy Apply"}.get(
            meta.get("board_apply"), board + " (company site or Easy Apply)")
        return {"mode": "board", "url": board_url, "key": board, "label": how}
    aggregator = next((u for u in candidates if u and u.startswith("http")), None)
    if aggregator:                                  # Himalayas / UX Jobs page: Claude follows its Apply link
        return {"mode": "employer", "url": aggregator, "key": urlparse(aggregator).netloc.lower(),
                "label": "employer site (via job board link)"}
    return {"mode": "none", "url": None, "key": None, "label": "no link to apply"}


# A job found on LinkedIn/Naukri/Indeed but submitted on the company's own form (Lever, Greenhouse…) is not a
# LinkedIn application: it must not use up the board's daily cap. Older records kept the board as the bucket;
# their confirmation text shows where the form really was.
_OTHER_FORM = re.compile(r"^\s*(lever|greenhouse|ashby|workable|workday|rippling|smartrecruiters|keka|darwinbox|"
                         r"icims|taleo|successfactors)\b", re.I)


def _submitted_24h(session: Session, key: str) -> list[dt.datetime]:
    since = utcnow() - dt.timedelta(hours=24)
    out = []
    for e in session.exec(select(EventLog).where(EventLog.type == "submitted", EventLog.ts >= since)).all():
        d = json.loads(e.detail or "{}")
        if d.get("ats") != key or (key in BOARDS and _OTHER_FORM.search(d.get("confirmation") or "")):
            continue
        out.append(e.ts if e.ts.tzinfo else e.ts.replace(tzinfo=dt.UTC))
    return out


def precheck(session: Session, cfg: Config, job_id: int, *, status: bool = True) -> str | None:
    """Checked BEFORE starting Claude, so no tokens are spent on a job that cannot go now. None = go ahead.
    status=False: the owner is approving it right now, so only the route and the daily cap are checked."""
    app, job = _app_job(session, job_id)
    if status and app.status != Status.approved:
        return f"its status is '{app.status}', not approved"
    r = route(job)
    if r["mode"] == "none":
        return "it has no link to apply"
    if r["mode"] == "employer":      # a board route can still go via the company site when Easy Apply is capped
        recent, cap = _submitted_24h(session, r["key"]), cap_for(cfg, r["key"])
        if len(recent) >= cap:
            free = (min(recent) + dt.timedelta(hours=24)).astimezone().strftime("%d %b %H:%M")
            return f"the daily cap for {r['key']} is reached ({cap}/24 h); it can go after {free}"
    return None


def cap_for(cfg: Config, key: str) -> int:
    return cfg.targeting.boards.apply_caps.get(key, cfg.targeting.max_per_site_per_day)


# ---------------- brief ----------------
def _app_job(session: Session, job_id: int) -> tuple[Application, Job]:
    job = session.get(Job, job_id)
    app = session.exec(select(Application).where(Application.job_id == job_id)).first()
    if not job or not app:
        raise ValueError(f"job {job_id} not found")
    return app, job


def _documents(session: Session, cfg: Config, app: Application, job: Job) -> dict:
    if not (app.resume_path and Path(app.resume_path).exists()):
        from .phase2 import rules
        from .pipeline import run_dir

        res = rules(session, cfg, [job.id], run_dir())[0]
        if res["status"] != "tailored":
            raise RuntimeError(f"could not build a tailored resume: {res.get('errors', [])[:3]}")
        session.refresh(app)
    out = Path(app.resume_path).parent
    cover_pdf = Path(app.cover_path) if app.cover_path else next(out.glob("Cover_Letter_*.pdf"), None)
    cover_txt = next(out.glob("Cover_Letter_*.txt"), None)
    return {"resume_pdf": str(Path(app.resume_path).resolve()),
            "cover_letter_pdf": str(cover_pdf.resolve()) if cover_pdf and cover_pdf.exists() else None,
            "cover_letter_text": cover_txt.read_text(encoding="utf-8").strip() if cover_txt else None,
            "folder": str(out.resolve())}


def brief(session: Session, cfg: Config, job_id: int, *, wait: bool = True) -> dict:
    app, job = _app_job(session, job_id)
    if app.status != Status.approved:
        return {"ok": False, "stop": f"job {job_id} is '{app.status}', not approved by the owner — skip it"}
    r = route(job)
    if r["mode"] == "none":
        return {"ok": False, "stop": "no link to apply; mark it needs_input"}
    recent = _submitted_24h(session, r["key"])
    cap = cap_for(cfg, r["key"])
    board_capped = r["mode"] == "board" and len(recent) >= cap
    if len(recent) >= cap and not board_capped:
        return {"ok": False, "stop": f"daily cap reached for {r['key']} ({cap}/24 h); leave it approved for later"}
    if board_capped:                 # only Easy Apply is capped: the company's own form is still fine
        recent = []
    waited = 0
    if wait and recent:
        gap = random.uniform(*cfg.targeting.agent.pause_between_applications_s)
        waited = max(0, int(gap - (utcnow() - max(recent)).total_seconds()))
        time.sleep(min(waited, 100))
    docs = _documents(session, cfg, app, job)
    p, fa = cfg.profile, cfg.form_answers.model_dump(mode="json")
    first, *rest = p.name.split()
    log_event(session, "agent_brief", {"route": r}, app.id)
    session.commit()
    return {
        "ok": True, "job_id": job_id, "company": job.client_company or job.company, "title": job.title,
        "location": job.location, "route": r, "applications_left_today": cap - len(recent) - 1,
        "easy_apply_allowed": not board_capped,
        **({"easy_apply_note": f"{r['key']} Easy Apply has reached today's cap: apply ONLY through the company's own "
                               "website. If Easy Apply is the only way, record --status skipped --note "
                               "\"Easy Apply cap\" and stop."} if board_capped else {}),
        "paced_seconds": waited, "documents": docs,
        "job_description": (job.description or "")[:6000],
        "profile": {
            "first_name": first, "last_name": " ".join(rest), "full_name": p.name, "email": p.email, "phone": p.phone,
            "location": fa.get("current_location") or p.location, "linkedin": str(p.linkedin),
            "portfolio": str(p.website), "headline": p.headline_variants[0], "summary": p.summary,
            "current_company": p.experience[0].company, "current_title": p.experience[0].title,
            "experience": [{"title": e.title, "company": e.company, "start": e.start, "end": e.end,
                            "highlights": e.bullets[:3]} for e in p.experience],
            "skills": p.skills, "tools": p.tools, "education": p.education, "certifications": p.certifications,
            "proof_points": p.proof_points,
        },
        "standard_answers": {k: v for k, v in fa.items() if v is not None},
        "learned_answers": bank.approved_facts(session),
        "rules": [
            "Apply only to this job. Only facts from 'profile', 'standard_answers' and 'learned_answers' — "
            "never invent employers, dates, numbers, degrees or skills.",
            "Every question not covered by those: run `agent answer`; if unknown, run `agent learn` with your best "
            "truthful answer. If learn says use_now=false, do NOT submit: finish the rest, then report needs_input.",
            "Essays (why this company, etc.): write 2-5 sentences from job_description + profile; no new facts.",
            "Upload documents.resume_pdf as CV/resume; documents.cover_letter_pdf (or the text) where asked.",
            "Never type passwords, OTPs or card numbers; never solve CAPTCHAs: report needs_human.",
            "Never create an account. If the site needs sign-in or sign-up, report needs_human.",
            "On LinkedIn: prefer 'Apply on company website'; use Easy Apply only when that is the only option.",
            "Submit only when every required field is filled; then wait for the confirmation and report applied.",
        ],
    }


# ---------------- results ----------------
HOLD_OK = {Status.approved, Status.needs_human, Status.needs_input}


def record_result(session: Session, cfg: Config, job_id: int, status: str, *, note: str = "",
                  questions: list[str] | None = None, via: str | None = None, hold: bool = False,
                  url: str | None = None, tab: int | None = None) -> dict:
    if status not in AGENT_RESULTS:
        raise ValueError(f"status must be one of {sorted(AGENT_RESULTS)}")
    app, job = _app_job(session, job_id)
    r = route(job)
    key = via or r["key"] or "unknown"
    if r["mode"] == "board" and not via:          # found on the board, submitted on the company's own form
        host = urlparse(url).netloc.lower().removeprefix("www.") if url and url.startswith("http") else ""
        key = host if host and not account_site(url) else f"company site via {r['key']}"
    if status == "applied":
        # approved, or approved and then held open for the owner (CAPTCHA, sign-in, a question) who finished it
        if app.approved_at is None or app.status not in HOLD_OK:
            raise PermissionError(f"job {job_id} is '{app.status}', not approved by the owner")
        app.applied_at = utcnow()
        app.follow_up_at = utcnow() + dt.timedelta(days=7)
        set_status(session, app, Status.applied, detail=f"applied by Claude in Chrome via {key}. {note}"[:500])
        log_event(session, "submitted", {"ats": key, "form_url": r["url"], "by": "claude-in-chrome",
                                         "confirmation": note[:300]}, app.id)
    elif status == "skipped":
        log_event(session, "agent_skipped", {"note": note[:300]}, app.id)
    else:
        if questions:
            app.flagged_questions_json = json.dumps(questions[:20])
            ask_owner(session, cfg, job, questions[:20])
        target = {"needs_input": Status.needs_input, "needs_human": Status.needs_human,
                  "failed": Status.failed}[status]
        if hold and status in ("needs_input", "needs_human"):
            note = f"waiting for you in Claude's Chrome window — {note}"
        set_status(session, app, target, detail=(note or status)[:500])
        if hold:
            where = {"url": url[:1000]} if url and url.startswith("http") else {}
            log_event(session, "held_open", {"note": note[:300], **where, **({"tab": tab} if tab else {})}, app.id)
    session.commit()
    return {"ok": True, "job_id": job_id, "status": status}


def ask_owner(session: Session, cfg: Config, job: Job, questions: list[str]) -> None:
    """Every question a form stopped on must be answerable in the dashboard ('Questions from application forms'),
    or the job can never continue: add the ones the bank does not know yet as pending, with no answer."""
    for q in questions:
        q = q.removeprefix("(optional essay) ").strip()
        if q and bank.classify(q) != "essay" and bank.lookup(session, cfg, job, q)["status"] == "unknown":
            bank.learn(session, job, q, None, source="form (needs you)")


def wait_for_owner(session: Session, cfg: Config, job_id: int, seconds: int = 30) -> dict:
    """Pause while a held form waits for the owner, then report what changed:
    - questions the owner has since answered in the dashboard (fill them in, then submit)
    - the job's status: 'applied' (owner marked it in the dashboard → stop waiting, leave the tab)"""
    time.sleep(max(1, min(seconds, 60)))
    app, job = _app_job(session, job_id)
    session.refresh(app)
    asked = json.loads(app.flagged_questions_json or "[]")
    now_known, still_pending = {}, []
    for q in asked:
        r = bank.lookup(session, cfg, job, q)
        (now_known.__setitem__(q, r["answer"]) if r["status"] == "known" else still_pending.append(q))
    return {"job_status": app.status, "answered_now": now_known, "still_waiting_for": still_pending,
            "stop_waiting": app.status not in HOLD_OK}


def last_stop(session: Session, app_id: int) -> dict:
    """Where Claude stopped on this job: its Claude conversation (to resume it, so it knows its tab and what it
    filled) and the form tab/URL it left open. Empty when Claude never ran on it."""
    out: dict = {}
    for ev in session.exec(select(EventLog).where(EventLog.application_id == app_id,
                                                  EventLog.type.in_(["agent_session", "held_open"]))
                           .order_by(EventLog.ts.desc(), EventLog.id.desc())).all():
        d = json.loads(ev.detail or "{}")
        if ev.type == "agent_session" and "session" not in out:
            out["session"] = d.get("session")     # None: that conversation could not be resumed; start afresh
        if ev.type == "held_open" and "url" not in out and d.get("url"):
            out["url"], out["tab"] = d["url"], d.get("tab")
    return {k: v for k, v in out.items() if v}


CUT_OFF = ("Claude was cut off before finishing (usage limit, or JobEngine was closed). The form may still be open "
           "in Claude's Chrome window: finish it there, or click Continue and Claude picks it up where it stopped")


def mark_cut_off(session: Session) -> list[int]:
    """Run when JobEngine starts, when no Claude run can be in progress: a job still 'approved' that Claude had
    already started on (it fetched the brief) was cut off mid-form. Show it under Needs you with Continue,
    instead of leaving it looking queued forever."""
    out = []
    for app in session.exec(select(Application).where(Application.status == Status.approved)).all():
        started = session.exec(select(EventLog.id).where(EventLog.application_id == app.id,
                                                         EventLog.type == "agent_brief")).first()
        if started is not None:
            set_status(session, app, Status.needs_input, detail=CUT_OFF)
            log_event(session, "held_open", {"note": CUT_OFF}, app.id)
            out.append(app.job_id)
    session.commit()
    return out


def ready_to_resume(session: Session, cfg: Config) -> list[int]:
    """Jobs the owner approved that stopped only for questions (needs_input), where every one of those
    questions now has an answer (the owner saved it in the dashboard). They can go back in the queue."""
    out = []
    for app in session.exec(select(Application).where(Application.status == Status.needs_input)).all():
        asked = [q for q in json.loads(app.flagged_questions_json or "[]") if isinstance(q, str) and q.strip()]
        if app.approved_at is None or not asked:
            continue
        job = session.get(Job, app.job_id)
        if job and all(bank.lookup(session, cfg, job, q.removeprefix("(optional essay) "))["status"] == "known"
                       for q in asked):
            out.append(app.job_id)
    return out


# ---------------- jobs read from boards in Chrome ----------------
def ingest(session: Session, cfg: Config, items: list[dict]) -> dict:
    from .discover.base import RawJob
    from .pipeline import dedupe, filter_and_score, normalize, store_raw_jobs

    raws, bad = [], []
    for it in items:
        url = (it.get("url") or "").strip()
        site = (it.get("site") or site_slug(account_site(url) or "") or "import").lower()
        if not url.startswith("http") or not it.get("title") or not it.get("company"):
            bad.append(url or it.get("title") or "?")
            continue
        m = re.search(r"/jobs/view/(\d+)|currentJobId=(\d+)", url)
        ext = f"linkedin:{m.group(1) or m.group(2)}" if site == "linkedin" and m else f"{site}:{url.split('?')[0]}"
        if m and site == "linkedin":
            url = f"https://www.linkedin.com/jobs/view/{m.group(1) or m.group(2)}"
        employer = (it.get("employer_url") or "").strip() or None
        raws.append(RawJob(
            site=site, source_url=url.split("?")[0] if site != "indeed" else url, apply_url=employer or url,
            external_id=ext, company=it["company"].strip(), title=it["title"].strip(),
            location=(it.get("location") or "").strip() or None,
            description=(it.get("description") or "").strip() or None,
            salary_text=it.get("salary") or None,
            posted_at=_posted(it.get("posted")),
            extra={"board": site, "via": "claude-in-chrome",
                   "board_apply": "easy_apply" if it.get("easy_apply") else "company_site" if employer else "unknown",
                   **({"remote": True} if re.search(r"remote", it.get("location") or "", re.I) else {})}))
    new, seen = store_raw_jobs(session, raws)
    session.commit()
    normalize(session, cfg)
    dedupe(session)
    st = filter_and_score(session, cfg)
    return {"received": len(items), "new": new, "already_known": seen, "rejected": bad, "scored": st.get("scored", 0)}


def _posted(v) -> dt.datetime | None:
    """'2026-12-10', '3 days ago', 'Just posted', '30+ days ago' -> datetime."""
    if not v:
        return None
    s = str(v).strip().lower()
    try:
        return dt.datetime.fromisoformat(s[:10]).replace(tzinfo=dt.UTC)
    except ValueError:
        pass
    now = utcnow()
    if re.search(r"just|today|hour|minute|few", s):
        return now
    m = re.search(r"(\d+)\+?\s*(day|week|month)", s)
    if m:
        n = int(m.group(1)) * {"day": 1, "week": 7, "month": 30}[m.group(2)]
        return now - dt.timedelta(days=n)
    return None


def known_urls(session: Session, urls: list[str]) -> list[str]:
    out = []
    for u in urls:
        m = re.search(r"/jobs/view/(\d+)|currentJobId=(\d+)", u)
        if m and session.exec(select(Job.id).where(Job.external_id == f"linkedin:{m.group(1) or m.group(2)}")).first():
            out.append(u)
        elif session.exec(select(Job.id).where(Job.source_url == u.split("?")[0])).first():
            out.append(u)
    return out
