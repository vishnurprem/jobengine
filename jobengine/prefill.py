"""Phase 3: map an application form's questions to answers from profile.yaml / form_answers.yaml only.

The form itself is filled in the owner's own Chrome (Claude in Chrome) or a visible Playwright window; this
module decides WHAT goes in each field. Anything it cannot answer from config is left blank and flagged (R6).
Nothing here submits: the owner reviews, approves (owner-only, interactive) and clicks Submit (R2, R9)."""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from rapidfuzz import fuzz, process
from sqlmodel import Session, select

from .config import Config
from .db import Application, Job, Status, log_event, set_status

# Statuses that count against the per-site daily cap (R5).
_CAP_STATUSES = {Status.ready, Status.approved, Status.applied}


@dataclass
class FormField:
    label: str
    type: str = "text"            # text | textarea | number | select | radio | checkbox | file | date | email | tel
    required: bool = False
    options: list[str] = field(default_factory=list)


@dataclass
class Answer:
    label: str
    type: str
    required: bool
    value: str | None
    source: str                   # e.g. profile.email, form_answers.notice_period, tailored.resume, flagged
    note: str = ""


def _money_inr(v: int) -> str:
    return f"{v // 100000} LPA (INR {v:,})"


def _salary(cfg: Config, job: Job, ftype: str) -> tuple[str | None, str, str]:
    fa = cfg.form_answers.model_dump()
    bucket = job.location_bucket or ""
    if bucket in ("india", "remote_india"):
        v = fa.get("expected_ctc_inr")
        if not fa.get("expected_ctc_confirmed"):
            return None, "flagged", ("expected CTC not confirmed: set expected_ctc_inr and expected_ctc_confirmed: true "
                                     "in form_answers.yaml")
        return (str(v) if ftype == "number" else _money_inr(v)), "form_answers.expected_ctc_inr", ""
    if bucket == "uae":
        v = fa.get("expected_salary_dubai_aed_month")
        text = str(v) if ftype == "number" else f"AED {v:,} per month"
        return text, "form_answers.expected_salary_dubai_aed_month", ""
    v = fa.get("expected_salary_remote_global_usd_year")
    text = str(v) if ftype == "number" else f"USD {v:,} per year"
    return text, "form_answers.expected_salary_remote_global_usd_year", ""


def _in_india(job: Job) -> bool:
    return (job.location_bucket or "") in ("india", "remote_india")


_ABROAD = re.compile(r"\b(u\.s\.a?|usa|us-based|in the us|united states|america|uk|u\.k\.|united kingdom|britain|"
                     r"canada|europe|eu|"
                     r"germany|netherlands|ireland|france|spain|australia|singapore|uae|dubai|united arab emirates|"
                     r"japan|israel|mexico|brazil)\b", re.I)


def _abroad(label: str) -> bool:
    """The question itself asks about working in a country other than India."""
    return bool(_ABROAD.search(label or "")) and not re.search(r"\bindia\b", label or "", re.I)


def _rules(cfg: Config, job: Job, out_dir: Path):
    """(regex on label, resolver) — first match wins. Resolver returns (value, source, note)."""
    p = cfg.profile
    fa = cfg.form_answers.model_dump()
    first, *rest = p.name.split()
    last = " ".join(rest)
    current = p.experience[0]
    stem = re.sub(r"[^A-Za-z0-9]+", "_", job.client_company or job.company).strip("_")[:40]
    resume = out_dir / f"Vishnu_R_Prem_Resume_{stem}.pdf"
    cover = out_dir / f"Cover_Letter_{stem}.pdf"
    cover_txt = out_dir / f"Cover_Letter_{stem}.txt"
    sponsor = "No" if _in_india(job) else ("Yes" if fa.get("needs_visa_sponsorship_outside_india") else "No")
    auth = "Yes" if _in_india(job) else "No"
    def opt(key, note=""):
        v = fa.get(key)
        return lambda t, lb="": (str(v) if v is not None else None, f"form_answers.{key}" if v is not None else "flagged",
                          note if v is not None else f"set {key} in form_answers.yaml to answer this every time")

    return [
        (r"portfolio.*password|password.*portfolio", opt("portfolio_password_note")),
        (r"text message|\bsms\b|whatsapp", opt("sms_updates_consent")),
        (r"password|passcode|\botp\b|verification code|security question",
         lambda t, lb="": (None, "flagged", "never typed by JobEngine (R3); answer it yourself")),
        (r"\b(resume|cv|curriculum vitae)\b", lambda t, lb="": (str(resume) if resume.exists() else None, "tailored.resume",
                                        "" if resume.exists() else "run tailor first")),
        (r"cover letter", lambda t, lb="": (
            (cover_txt.read_text(encoding="utf-8").strip() if t == "textarea" else str(cover))
            if cover.exists() else None, "tailored.cover_letter", "" if cover.exists() else "no cover letter")),
        (r"^first name|given name", lambda t, lb="": (first, "profile.name", "")),
        (r"^last name|surname|family name", lambda t, lb="": (last, "profile.name", "")),
        (r"preferred (first )?name", lambda t, lb="": (first, "profile.name", "")),
        (r"^(full )?name\b|^your name", lambda t, lb="": (p.name, "profile.name", "")),
        (r"e-?mail", lambda t, lb="": (p.email, "profile.email", "")),
        (r"phone|mobile", lambda t, lb="": (p.phone, "profile.phone", "")),
        (r"linkedin", lambda t, lb="": (fa["linkedin_url"], "form_answers.linkedin_url", "")),
        (r"portfolio|website|personal (site|url)", lambda t, lb="": (fa["portfolio_url"], "form_answers.portfolio_url", "")),
        (r"github", lambda t, lb="": (None, "flagged", "no GitHub in profile; leave blank unless required")),
        (r"current (company|employer)", lambda t, lb="": (current.company, "profile.experience[0].company", "")),
        (r"current (job )?title|current role", lambda t, lb="": (current.title, "profile.experience[0].title", "")),
        (r"years.*experience|experience.*years", lambda t, lb="": (
            fa["years_of_experience"] if t == "textarea" else "10",
            "form_answers.years_of_experience", "profile: 10+ years")),
        (r"notice period", lambda t, lb="": (
            "0" if re.search(r"\bdays?\b", lb, re.I) and t not in ("select", "radio") and
            str(fa["notice_period"]).lower() == "immediate" else fa["notice_period"],
            "form_answers.notice_period", "Immediate (0 days); dropdown fallback: 15 days or less")),
        (r"start date|when can you start|earliest.*(start|join)|availability", lambda t, lb="": (
            str(fa["earliest_start_date"]), "form_answers.earliest_start_date", "")),
        (r"current (ctc|salary|compensation)", lambda t, lb="": (
            str(fa["current_ctc_inr"]) if t == "number" else _money_inr(fa["current_ctc_inr"]),
            "form_answers.current_ctc_inr", "")),
        (r"expected|desired|salary|compensation|ctc|pay expectation", lambda t, lb="": _salary(cfg, job, t)),
        (r"sponsor", lambda t, lb="": (
            ("Yes" if fa.get("needs_visa_sponsorship_outside_india") else "No") if _abroad(lb) else sponsor,
            "form_answers.needs_visa_sponsorship_outside_india",
            "question names another country" if _abroad(lb) else "role is in India" if _in_india(job) else "")),
        (r"authori[sz]ed to work|work authori[sz]ation|legally (eligible|allowed)|right to work",
         lambda t, lb="": ("No" if _abroad(lb) else auth, "form_answers.work_authorization",
                           fa["work_authorization"])),
        (r"relocat", lambda t, lb="": (None, "flagged", "relocation preference depends on the city; answer yourself")
         if not re.search(r"dubai|uae", job.location or "", re.I)
         else ("Yes" if fa["open_to_relocate_dubai"] else "No", "form_answers.open_to_relocate_dubai", "")),
        (r"(city|location|where.*(based|located)|country of residence|current location)",
         lambda t, lb="": (fa["current_location"], "form_answers.current_location", "")),
        (r"gender", lambda t, lb="": (fa["gender"], "form_answers.gender", "voluntary EEO")),
        (r"disabilit", lambda t, lb="": (fa["disability"], "form_answers.disability", "voluntary EEO")),
        (r"veteran", lambda t, lb="": (fa["veteran"], "form_answers.veteran", "voluntary EEO")),
        (r"how did you (hear|find)|referr(al|ed) source|source", lambda t, lb="": (
            fa["how_did_you_hear"], "form_answers.how_did_you_hear", "closest option, else Job board")),
    ]


def _pick_option(value: str, options: list[str], label: str) -> tuple[str | None, str]:
    if not options:
        return value, ""
    low = value.lower()
    # Yes/No style
    for o in options:
        if o.strip().lower() == low:
            return o, ""
    if re.search(r"notice", label, re.I) and low == "immediate":
        for o in options:
            if re.search(r"immediate|0 ?days|15 days or less|less than|none", o, re.I):
                return o, ""
    if re.search(r"how did you", label, re.I):
        for o in options:
            if re.search(r"google|job board|online|website|search", o, re.I):
                return o, ""
    m = process.extractOne(value, options, scorer=fuzz.WRatio)
    if m and m[1] >= 85:
        return m[0], ""
    return None, f"no option matches {value!r}"


def plan_answers(cfg: Config, job: Job, fields: list[FormField], out_dir: Path) -> list[Answer]:
    import unicodedata

    rules = _rules(cfg, job, out_dir)
    answers = []
    phone_rx = re.compile(r"phone|mobile", re.I)
    has_country_picker = any(f.type in ("combobox", "select") and phone_rx.search(f.label) for f in fields)
    for f in fields:
        label = re.sub(r"\s+", " ", f.label).strip()
        plain = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode()   # Résumé -> Resume
        for rx, fn in rules:
            if re.search(rx, plain, re.I):
                value, source, note = fn(f.type, plain)
                break
        else:
            value, source, note = None, "flagged", "no answer in profile.yaml or form_answers.yaml (R6)"
        # A file upload only ever receives the tailored CV or cover letter; text answers never go into one,
        # and CV/cover-letter files never go into a text box.
        if f.type == "file" and not source.startswith("tailored."):
            value, source, note = None, "flagged", "file upload that is not a CV or cover letter"
        if f.type != "file" and source == "tailored.resume":
            value, source, note = None, "flagged", "asks for a CV as text"
        if source == "profile.phone":
            cc, _, national = cfg.profile.phone.partition(" ")
            if f.type in ("combobox", "select"):                 # the country-code picker next to the number
                value, note = ("India|+91|IN" if cc == "+91" else cc), "country code"
                if f.options:
                    value = next((o for o in f.options if re.search(r"india|\+91\b", o, re.I)), None)
            elif has_country_picker:
                value = re.sub(r"\D", "", national)              # number only; the picker holds +91
        if value is not None:
            value = str(value)
        if value is not None and f.options:
            value, why = _pick_option(str(value), f.options, label)
            if value is None:
                source, note = "flagged", why
        if value is None and source != "flagged":
            source = "flagged"
        answers.append(Answer(label, f.type, f.required, value, source, note))
    return answers


def daily_count(session: Session, site: str) -> int:
    """Applications on this site that reached ready/approved/applied in the last 24 h (R5)."""
    from .db import EventLog

    since = dt.datetime.now(dt.UTC) - dt.timedelta(hours=24)
    rows = session.exec(select(EventLog).where(EventLog.type == "status_change", EventLog.ts >= since)).all()
    apps = set()
    for e in rows:
        if json.loads(e.detail or "{}").get("to") in {s.value for s in _CAP_STATUSES}:
            apps.add(e.application_id)
    n = 0
    for aid in apps:
        app = session.get(Application, aid)
        job = session.get(Job, app.job_id) if app else None
        if job and job.site == site:
            n += 1
    return n


def save_plan(session: Session, cfg: Config, job_id: int, fields: list[FormField], out_dir: Path,
              form_url: str) -> dict:
    job = session.get(Job, job_id)
    app = session.exec(select(Application).where(Application.job_id == job_id)).first()
    if not job or not app:
        raise ValueError(f"job {job_id} not found")
    if app.status not in (Status.tailored, Status.needs_input, Status.ready):
        raise ValueError(f"job {job_id} is '{app.status}'; tailor it first")
    answers = plan_answers(cfg, job, fields, out_dir)
    blocked = [a.label for a in answers if a.required and a.value is None]
    plan = {"job_id": job_id, "company": job.client_company or job.company, "title": job.title,
            "form_url": form_url, "created": dt.datetime.now().isoformat(timespec="seconds"),
            "answers": [asdict(a) for a in answers], "required_unanswered": blocked}
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "fill_plan.json").write_text(json.dumps(plan, indent=1, ensure_ascii=False), encoding="utf-8")
    flagged = [a.label for a in answers if a.source == "flagged"]
    app.flagged_questions_json = json.dumps(flagged)
    log_event(session, "fill_plan", {"form_url": form_url, "fields": len(answers), "flagged": flagged}, app.id)
    if blocked:
        set_status(session, app, Status.needs_input, detail=f"required questions without an answer: {blocked}")
    session.commit()
    return plan


def mark_prefilled(session: Session, cfg: Config, job_id: int, screenshot: str | None) -> Application:
    """Form is filled in the browser (not submitted). Queue it for the owner's review."""
    job = session.get(Job, job_id)
    app = session.exec(select(Application).where(Application.job_id == job_id)).first()
    cap = cfg.targeting.max_per_site_per_day
    if daily_count(session, job.site) >= cap:
        raise ValueError(f"daily cap reached for {job.site} ({cap}/day, R5)")
    flagged_required = json.loads(app.flagged_questions_json or "[]")
    app.prefill_screenshot = screenshot
    status = Status.ready
    plan_file = next(Path(app.resume_path).parent.glob("fill_plan.json"), None) if app.resume_path else None
    if plan_file:
        if json.loads(plan_file.read_text(encoding="utf-8")).get("required_unanswered"):
            status = Status.needs_input
    set_status(session, app, status, detail=f"prefilled in browser; flagged: {flagged_required}")
    session.commit()
    return app
