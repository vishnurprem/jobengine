"""Phase 1 pipeline: discover -> store -> normalize -> dedupe -> filter -> score -> discovery.csv.
Read-only: no forms are opened, nothing is submitted."""

from __future__ import annotations

import csv
import datetime as dt
import json
import logging
from collections import defaultdict
from pathlib import Path

from sqlmodel import Session, select

from .config import RUNS_DIR, Config
from .db import Application, CompanyCandidate, Job, Score, Status, log_event, set_status, utcnow
from .dedupe import dedupe_key, is_same_role, norm_company, pick_canonical
from .discover.aggregators import Himalayas, UXJobs, ats_from_url
from .discover.ats import CompanyBoardsAdapter
from .discover.base import Query, RawJob
from .http import PoliteClient
from .normalize import annual_inr, classify_location, detect_agency, extract_bonus_equity, parse_salary
from .text import title_relevance

log = logging.getLogger("jobengine")


def run_dir(day: dt.date | None = None) -> Path:
    d = RUNS_DIR / (day or dt.date.today()).isoformat()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _aware(d: dt.datetime | None) -> dt.datetime | None:
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.UTC)


# ---------------- discover + store ----------------
def discover(session: Session, cfg: Config, sources: list[str] | None = None) -> dict:
    t = cfg.targeting
    http = PoliteClient(pause_s=tuple(t.pacing.public_api_pause_s))
    q = Query(titles=t.roles_primary + t.roles_secondary, exclude_keywords=t.title_exclude_keywords,
              max_pages=t.pacing.max_result_pages_per_search)
    enabled = {s.name for s in t.sites if s.enabled}
    adapters = []
    if "Company career pages" in enabled and (not sources or "ats" in sources):
        adapters.append(CompanyBoardsAdapter(http, [c for c in cfg.companies.companies if c.enabled]))
    if "Himalayas" in enabled and (not sources or "himalayas" in sources):
        adapters.append(Himalayas(http))
    if "UX Jobs" in enabled and (not sources or "uxjobs" in sources):
        adapters.append(UXJobs(http))
    from .discover.feeds import Arbeitnow, Jobicy, WeWorkRemotely

    for cls, key in ((WeWorkRemotely, "weworkremotely"), (Jobicy, "jobicy"), (Arbeitnow, "arbeitnow")):
        if cls.name in enabled and (not sources or key in sources or "feeds" in sources):
            adapters.append(cls(http))
    if t.boards.public_linkedin.enabled and "LinkedIn Jobs" in enabled and (not sources or "linkedin" in sources):
        from .discover.linkedin import LinkedInPublic

        known = session.exec(select(Job.external_id).where(Job.site == "linkedin")).all()
        adapters.append(LinkedInPublic(t.boards.public_linkedin, known))
    stats: dict = {"by_source": {}, "errors": []}
    try:
        for a in adapters:
            raws = a.discover(q)
            new, seen = store_raw_jobs(session, raws)
            stats["by_source"][a.name] = {"fetched": len(raws), "new": new, "updated": seen}
            stats["errors"] += getattr(a, "errors", [])
            if isinstance(a, CompanyBoardsAdapter):
                _expire_missing(session, raws, a)
            session.commit()
    finally:
        http.close()
    _record_candidates(session, cfg)
    session.commit()
    return stats


def store_raw_jobs(session: Session, raws: list[RawJob]) -> tuple[int, int]:
    new = seen = 0
    now = utcnow()
    for r in raws:
        existing = None
        if r.external_id:
            existing = session.exec(select(Job).where(Job.external_id == r.external_id)).first()
        if existing is None:
            existing = session.exec(select(Job).where(Job.source_url == r.source_url)).first()
        if existing:
            existing.last_seen_at = now
            existing.is_active = True
            if r.description and not existing.description:
                existing.description = r.description
            session.add(existing)
            seen += 1
            continue
        job = Job(site=r.site, source_url=r.source_url, apply_url=r.apply_url, external_id=r.external_id,
                  company=r.company, title=r.title, location=r.location, description=r.description,
                  posted_at=r.posted_at, flags_json="[]")
        session.add(job)
        session.flush()
        session.add(Application(job_id=job.id, status=Status.discovered))
        session.flush()
        log_event(session, "discovered", {"job_id": job.id, "site": r.site, "url": r.source_url})
        # keep structured hints for normalize
        job.flags_json = json.dumps({"_extra": r.extra, "_salary_text": r.salary_text,
                                     "_expires_at": r.expires_at.isoformat() if r.expires_at else None},
                                    default=str)
        new += 1
    return new, seen


def _expire_missing(session: Session, raws: list[RawJob], adapter: CompanyBoardsAdapter) -> None:
    """A job from a board we fetched successfully this run, but which is no longer listed, has closed."""
    failed = {e.split(" (")[0] for e in adapter.errors}
    fetched_boards = {f"{c.ats}:{c.slug}" for c in adapter.companies if c.name not in failed}
    present = {r.external_id for r in raws}
    for job in session.exec(select(Job).where(Job.is_active == True)).all():  # noqa: E712
        if not job.external_id or job.site not in ("greenhouse", "lever", "ashby", "workable", "smartrecruiters"):
            continue
        _, slug, _ = job.external_id.split(":", 2)
        if f"{job.site}:{slug}" in fetched_boards and job.external_id not in present:
            job.is_active = False
            session.add(job)


def _record_candidates(session: Session, cfg: Config) -> None:
    known = {(c.ats, c.slug.lower()) for c in cfg.companies.companies}
    have = {(c.ats, c.slug.lower()) for c in session.exec(select(CompanyCandidate)).all()}
    for job in session.exec(select(Job).where(Job.site.in_(["himalayas", "uxjobs", "import"]))).all():
        found = ats_from_url(job.apply_url)
        if not found:
            continue
        key = (found[0], found[1].lower())
        if key in known or key in have:
            continue
        session.add(CompanyCandidate(name=job.company, ats=found[0], slug=found[1], seen_via=job.site))
        have.add(key)


# ---------------- normalize ----------------
def normalize(session: Session, cfg: Config, *, force: bool = False) -> int:
    """Normalise new jobs (force=True: all jobs, e.g. after a parser fix)."""
    n = 0
    fx = cfg.targeting.compensation.fx_to_inr
    q = select(Job) if force else select(Job).where(Job.dedupe_key == None)  # noqa: E711
    for job in session.exec(q).all():
        meta = _meta(job)
        extra = meta.get("_extra") or {}
        sal = extra.get("salary")
        if sal and (sal.get("min") or sal.get("max")):
            job.salary_min, job.salary_max = sal.get("min"), sal.get("max")
            job.currency, job.period = sal.get("currency"), sal.get("period") or "year"
        else:
            p = parse_salary(meta.get("_salary_text")) if meta.get("_salary_text") else parse_salary(None)
            if not p.known:
                p = parse_salary(job.description)
            job.salary_min, job.salary_max, job.currency, job.period = p.min, p.max, p.currency, p.period
        job.bonus_text, job.equity_text = extract_bonus_equity(job.description)
        if extra.get("equity") and not job.equity_text:
            job.equity_text = "equity listed in compensation"
        li = classify_location(job.location, job.description, remote=extra.get("remote"),
                               workplace=extra.get("workplace"),
                               countries=extra.get("countries") if "countries" in extra else None)
        job.location_bucket = li.bucket
        job.remote_type = li.remote_type
        job.offers_sponsorship = "offers_sponsorship_or_relocation" in li.flags
        job.is_agency, job.client_company = detect_agency(job.company, job.description)
        flags = list(li.flags)
        if not li.primary:
            flags.append("secondary_location")
        lo, hi = annual_inr(_salary_obj(job), fx)
        if hi is None and lo is None:
            flags.append("salary_not_listed")
        exp = meta.get("_expires_at")
        if exp and _aware(dt.datetime.fromisoformat(exp)) < utcnow():
            job.is_active = False
        if not job.description:
            flags.append("description_missing")
        job.flags_json = json.dumps({"flags": flags, "_extra": extra, "annual_inr": [lo, hi]}, default=str)
        job.dedupe_key = dedupe_key(job.client_company or job.company, job.title, job.location_bucket)
        session.add(job)
        n += 1
    session.commit()
    return n


def _meta(job: Job) -> dict:
    try:
        d = json.loads(job.flags_json or "{}")
        return d if isinstance(d, dict) else {"flags": d}
    except ValueError:
        return {}


def flags_of(job: Job) -> list[str]:
    return list(_meta(job).get("flags", []))


def _salary_obj(job: Job):
    from .normalize import Salary

    return Salary(job.salary_min, job.salary_max, job.currency, job.period)


# ---------------- dedupe ----------------
def dedupe(session: Session) -> int:
    """Recomputed from scratch each time, so rule changes apply to old rows too."""
    jobs = session.exec(select(Job).where(Job.dedupe_key != None)).all()  # noqa: E711
    for j in jobs:
        j.duplicate_of = None
        j.dedupe_key = dedupe_key(j.client_company or j.company, j.title, j.location_bucket)
    session.flush()
    by_company: dict[str, list[Job]] = defaultdict(list)
    for j in jobs:
        by_company[norm_company(j.client_company or j.company)].append(j)
    marked = 0
    for group in by_company.values():
        clusters: list[list[Job]] = []
        for j in group:
            for cl in clusters:
                if any(j.dedupe_key == o.dedupe_key or is_same_role(
                        j.client_company or j.company, j.title, o.client_company or o.company, o.title)
                        for o in cl):
                    cl.append(j)
                    break
            else:
                clusters.append([j])
        for cl in clusters:
            if len(cl) < 2:
                continue
            ordered = pick_canonical(cl)
            keep = ordered[0]
            keep.duplicate_of = None
            session.add(keep)
            for d in ordered[1:]:
                d.duplicate_of = keep.id
                session.add(d)
                marked += 1
    session.commit()
    return marked


# ---------------- filter + score ----------------
def hard_filters(job: Job, cfg: Config, applied_keys: set[str]) -> list[str]:
    t = cfg.targeting
    reasons: list[str] = []
    if job.duplicate_of:
        reasons.append(f"duplicate_of:{job.duplicate_of}")
    if not job.is_active:
        reasons.append("expired_or_closed")
    ok, why = title_relevance(job.title, t.title_exclude_keywords)
    if not ok:
        reasons.append(why)
    company = (job.client_company or job.company or "").lower()
    if any(x.lower() == company or x.lower() in company for x in t.exclude_companies):
        reasons.append("excluded_company")
    if job.is_agency and t.staffing_agencies.allow_only_if_client_named and not job.client_company:
        reasons.append("agency_without_named_client")
    if job.dedupe_key and job.dedupe_key in applied_keys:
        reasons.append("already_applied")
    lo, hi = (_meta(job).get("annual_inr") or [None, None])
    if hi is not None and hi < t.compensation.floor_inr_per_year:
        reasons.append(f"salary_below_floor:{int(hi):,}_inr")
    posted = _aware(job.posted_at)
    if posted and (utcnow() - posted).days > 2 * t.freshness.max_age_days:
        reasons.append(f"stale:{(utcnow() - posted).days}d")
    if not job.description or len(job.description) < 200:
        reasons.append("description_missing")
    return reasons


def filter_and_score(session: Session, cfg: Config, *, limit: int | None = None, rescore: bool = False) -> dict:
    from .match import RulesScorer
    from .score import FALLBACK_MODELS, get_scorer

    scorer = get_scorer(cfg)
    fallback = RulesScorer(cfg)
    is_free = isinstance(scorer, RulesScorer)
    cats = {c.name: c.categories for c in cfg.companies.companies}
    applied_keys = {j.dedupe_key for j, a in session.exec(select(Job, Application).where(
        Application.job_id == Job.id, Application.status.in_(["applied", "response", "interview", "offer"]))).all()}
    stats = {"filtered": 0, "scored": 0, "score_errors": [], "scorer": getattr(scorer, "model", "")}
    rows = session.exec(select(Job, Application).where(Application.job_id == Job.id)).all()
    to_score = []
    for job, app in rows:
        if app.status not in (Status.discovered, Status.scored, Status.filtered_out):
            continue  # never touch jobs further along the pipeline
        reasons = hard_filters(job, cfg, applied_keys)
        job.filter_reasons_json = json.dumps(reasons)
        session.add(job)
        if reasons:
            if app.status != Status.filtered_out:
                set_status(session, app, Status.filtered_out, detail=",".join(reasons))
                stats["filtered"] += 1
            continue
        has_score = session.exec(select(Score).where(Score.job_id == job.id)).first()
        primary_loc = "secondary_location" not in flags_of(job)
        if has_score and has_score.model not in FALLBACK_MODELS and is_free:
            continue  # never replace an LLM / Claude Code session score with a rules score
        stale_model = has_score and has_score.model in FALLBACK_MODELS and has_score.model != fallback.model
        upgrade = has_score and has_score.model in FALLBACK_MODELS and primary_loc and not is_free
        if has_score and not rescore and not upgrade and not stale_model:
            continue
        to_score.append((job, app))
    session.commit()
    # Target-location jobs first (they get the LLM), freshest first; the limit caps only those LLM calls.
    to_score.sort(key=lambda r: _aware(r[0].posted_at) or dt.datetime.min.replace(tzinfo=dt.UTC), reverse=True)
    primary_jobs = [r for r in to_score if "secondary_location" not in flags_of(r[0])]
    restricted_jobs = [r for r in to_score if "secondary_location" in flags_of(r[0])]
    if limit:
        primary_jobs = primary_jobs[:limit]
    to_score = primary_jobs + restricted_jobs
    for job, app in to_score:
        meta = _meta(job)
        lo, hi = meta.get("annual_inr") or [None, None]
        flags = meta.get("flags", [])
        primary = "secondary_location" not in flags
        sal_line = _salary_line(job)
        try:
            # Location-restricted roles (US/UK/EU-only, no sponsorship) are stored and flagged but not sent
            # to the LLM: they are ineligible anyway, so they get the free keyword score.
            if is_free or not primary or stats.get("llm_disabled"):
                res = fallback.score(job, job.location_bucket, sal_line, hi, primary, cats.get(job.company))
            else:
                res = scorer.score(job, job.location_bucket, sal_line)
        except Exception as e:  # keep going; fall back so the run still completes
            stats["score_errors"].append(f"job {job.id}: {type(e).__name__}: {e}")
            # Account problems (no credit, bad key) won't fix themselves mid-run: stop calling the API.
            if type(e).__name__ in ("AuthenticationError", "PermissionDeniedError") or "credit balance" in str(e):
                stats["llm_disabled"] = f"LLM scoring stopped: {type(e).__name__}"
            res = fallback.score(job, job.location_bucket, sal_line, hi, primary, cats.get(job.company))
        # Hard eligibility overrides the number (decision 11).
        if not primary:
            res.eligible = False
        if res.reasons.get("eligibility"):
            res.eligible = False
        for old in session.exec(select(Score).where(Score.job_id == job.id)).all():
            session.delete(old)
        session.add(Score(job_id=job.id, total=res.total, seniority=res.seniority, skills=res.skills,
                          compensation=res.compensation, location=res.location, ai_code=res.ai_code,
                          company=res.company, eligible=res.eligible, reasons_json=json.dumps(res.reasons),
                          gaps_json=json.dumps(res.gaps), portfolio_json=json.dumps(res.portfolio),
                          model=res.model))
        if app.status != Status.scored:
            set_status(session, app, Status.scored, detail=f"{res.total} ({res.model})")
        stats["scored"] += 1
        session.commit()
    return stats


def _salary_line(job: Job) -> str:
    if job.salary_min is None and job.salary_max is None:
        s = "not listed"
    else:
        s = f"{job.currency or '?'} {job.salary_min or '?'}–{job.salary_max or '?'} per {job.period or 'year'} (base)"
    if job.bonus_text:
        s += f"; bonus mentioned: {job.bonus_text[:80]}"
    if job.equity_text:
        s += f"; equity mentioned: {job.equity_text[:80]}"
    return s


# ---------------- export ----------------
CSV_FIELDS = ["rank", "job_id", "list", "score", "eligible", "company", "client_company", "is_agency", "title",
              "site", "location", "location_bucket", "remote_type", "salary", "salary_inr_year_max", "bonus",
              "equity", "posted", "age_days", "flags", "filter_reasons", "duplicate_of", "seniority", "skills",
              "compensation", "location_pts", "ai_code", "company_pts", "why_match", "reasons", "gaps",
              "portfolio", "model", "apply_url", "source_url"]


def export_csv(session: Session, cfg: Config, path: Path) -> list[dict]:
    t = cfg.targeting
    rows = []
    scores = {s.job_id: s for s in session.exec(select(Score)).all()}
    for job in session.exec(select(Job)).all():
        s = scores.get(job.id)
        reasons = json.loads(job.filter_reasons_json or "[]")
        flags = flags_of(job)
        posted = _aware(job.posted_at)
        age = (utcnow() - posted).days if posted else None
        if reasons:
            lst = "duplicate" if job.duplicate_of else "filtered_out"
        elif s is None:
            lst = "not_scored"
        elif not s.eligible:
            lst = "secondary_restricted"
        elif s.total >= t.min_fit_score:
            lst = "recommended"
        else:
            lst = "below_threshold"
        if lst == "recommended" and age is not None and age > t.freshness.max_age_days:
            flags.append("stale")
        sr = json.loads(s.reasons_json) if s else {}
        hi = (_meta(job).get("annual_inr") or [None, None])[1]
        rows.append({
            "job_id": job.id, "list": lst, "score": s.total if s else "", "eligible": s.eligible if s else "",
            "company": job.company, "client_company": job.client_company or "", "is_agency": job.is_agency,
            "title": job.title, "site": job.site, "location": job.location, "location_bucket": job.location_bucket,
            "remote_type": job.remote_type, "salary": _salary_line(job).split(";")[0],
            "salary_inr_year_max": int(hi) if hi else "", "bonus": job.bonus_text or "",
            "equity": job.equity_text or "", "posted": posted.date().isoformat() if posted else "",
            "age_days": age if age is not None else "", "flags": ";".join(flags),
            "filter_reasons": ";".join(reasons), "duplicate_of": job.duplicate_of or "",
            "seniority": s.seniority if s else "", "skills": s.skills if s else "",
            "compensation": s.compensation if s else "", "location_pts": s.location if s else "",
            "ai_code": s.ai_code if s else "", "company_pts": s.company if s else "",
            "why_match": sr.get("why_match", ""),
            "reasons": " | ".join(f"{k}: {v}" for k, v in sr.items() if k not in ("why_match",)),
            "gaps": "; ".join(json.loads(s.gaps_json)) if s else "",
            "portfolio": "; ".join(json.loads(s.portfolio_json)) if s else "", "model": s.model if s else "",
            "apply_url": job.apply_url or "", "source_url": job.source_url,
        })
    order = {"recommended": 0, "below_threshold": 1, "secondary_restricted": 2, "not_scored": 3,
             "filtered_out": 4, "duplicate": 5}
    rows.sort(key=lambda r: (order[r["list"]], -(r["score"] or 0) if r["score"] != "" else 0,
                             r["age_days"] if r["age_days"] != "" else 999))
    # Daily per-site cap (R5): beyond 10 recommended per site -> over_cap
    per_site: dict[str, int] = defaultdict(int)
    for r in rows:
        if r["list"] == "recommended":
            per_site[r["site"]] += 1
            if per_site[r["site"]] > t.max_per_site_per_day:
                r["list"] = "recommended_over_daily_cap"
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        w.writeheader()
        w.writerows(rows)
    return rows
