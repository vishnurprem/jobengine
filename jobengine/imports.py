"""Manual imports for sites we never crawl (decision 3): job URL, job-alert email, pasted description.

Account-based sites (LinkedIn, Naukri, Instahyre, Bayt, Wellfound, Weekday, Welcome to the Jungle) are
never fetched automatically, not even a single page: their terms restrict automated access. For those,
the job enters with the details you paste."""

from __future__ import annotations

import email
import email.policy
import re
from pathlib import Path
from urllib.parse import urlparse

from sqlmodel import Session

from .discover.aggregators import ats_from_url, json_ld_jobposting
from .discover.ats import _ts
from .discover.base import RawJob
from .http import PoliteClient
from .pipeline import store_raw_jobs
from .text import html_to_text

ACCOUNT_SITES = {
    "linkedin.com": "LinkedIn", "naukri.com": "Naukri", "instahyre.com": "Instahyre", "bayt.com": "Bayt",
    "wellfound.com": "Wellfound", "angel.co": "Wellfound", "weekday.works": "Weekday",
    "welcometothejungle.com": "Welcome to the Jungle", "workatastartup.com": "YC Work at a Startup",
    "indeed.com": "Indeed", "indeed.co.in": "Indeed", "glassdoor.com": "Glassdoor", "glassdoor.co.in": "Glassdoor",
    "foundit.in": "Foundit", "iimjobs.com": "iimjobs", "cutshort.io": "Cutshort", "hirist.tech": "Hirist",
}


def site_slug(name: str | None) -> str:
    """'LinkedIn' -> 'linkedin', used as the job's source so the dashboard can filter by it."""
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower()) or "import"
JOB_LINK = re.compile(
    r"https?://(?:[\w-]+\.)?(?:linkedin\.com/(?:comm/)?jobs/view/\d+|naukri\.com/job-listings-[\w-]+|"
    r"instahyre\.com/job-[\w-]+|bayt\.com/[\w/-]*jobs/[\w-]+|wellfound\.com/jobs/[\w-]+|"
    r"boards\.greenhouse\.io/[\w-]+/jobs/\d+|job-boards\.greenhouse\.io/[\w-]+/jobs/\d+|"
    r"jobs\.lever\.co/[\w.-]+/[\w-]+|jobs\.ashbyhq\.com/[\w.%-]+/[\w-]+)[^\s\"'<>)]*", re.I)


def account_site(url: str) -> str | None:
    host = urlparse(url).netloc.lower()
    return next((name for dom, name in ACCOUNT_SITES.items() if host.endswith(dom)), None)


_ID_PARAMS = ("jk", "gh_jid", "currentJobId", "jobId", "id")   # query params that identify the job itself


def clean_url(url: str) -> str:
    """Drop tracking (?utm…, #…) but keep a parameter that IS the job's id (Indeed's ?jk=…, ?gh_jid=…)."""
    from urllib.parse import parse_qs

    base, _, query = url.split("#")[0].partition("?")
    q = parse_qs(query)
    keep = next((f"{k}={q[k][0]}" for k in _ID_PARAMS if q.get(k)), None)
    return base.rstrip("/") + (f"?{keep}" if keep else "")


def import_url(session: Session, url: str) -> tuple[str, int]:
    """Fetch a public employer/ATS posting. Account sites are refused with instructions."""
    site = account_site(url)
    if site:
        return (f"{site} is import-only (no automated fetching). Save the job description to a text file and "
                f"run:  jobengine import-jd --file jd.txt --url \"{url}\" --company \"...\" --title \"...\""), 0
    http = PoliteClient(pause_s=(1, 2))
    try:
        r = http.get(url)
        if r.status_code in (404, 410):
            return "Posting not found (closed or removed).", 0
        r.raise_for_status()
        ld = json_ld_jobposting(r.text) or {}
        org = ld.get("hiringOrganization") or {}
        loc = ld.get("jobLocation")
        loc_txt = None
        if isinstance(loc, dict):
            addr = loc.get("address") or {}
            loc_txt = ", ".join(filter(None, [addr.get("addressLocality"), addr.get("addressCountry")
                                              if isinstance(addr.get("addressCountry"), str) else None]))
        if ld.get("jobLocationType") == "TELECOMMUTE":
            loc_txt = f"Remote{' — ' + loc_txt if loc_txt else ''}"
        title = ld.get("title") or _html_title(r.text)
        raw = RawJob(site="import", source_url=clean_url(url), apply_url=url,
                     company=(org.get("name") if isinstance(org, dict) else None) or _company_from_url(url),
                     title=title or "(unknown title)", location=loc_txt,
                     description=html_to_text(ld.get("description")) or html_to_text(r.text)[:20000],
                     posted_at=_ts(ld.get("datePosted")), expires_at=_ts(ld.get("validThrough")),
                     extra={"remote": ld.get("jobLocationType") == "TELECOMMUTE"})
    finally:
        http.close()
    new, _ = store_raw_jobs(session, [raw])
    session.commit()
    return f"Imported: {raw.title} — {raw.company}" if new else "Already in the database.", new


def import_jd(session: Session, text: str, *, url: str | None, company: str, title: str,
              location: str | None) -> int:
    platform = account_site(url) if url else None
    raw = RawJob(site=site_slug(platform) if platform else "import",
                 source_url=clean_url(url) if url else f"manual:{company}:{title}",
                 apply_url=url, company=company, title=title, location=location, description=text.strip(),
                 extra={"imported_from": platform or "manual"})
    new, _ = store_raw_jobs(session, [raw])
    session.commit()
    return new


def links_from_email(path: Path) -> list[dict]:
    """Extract job links (+ nearby title text) from a saved alert email (.eml)."""
    msg = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
    parts = []
    for part in msg.walk():
        if part.get_content_type() in ("text/plain", "text/html"):
            try:
                parts.append(part.get_content())
            except Exception:
                continue
    body = "\n".join(parts)
    found: dict[str, dict] = {}
    for m in JOB_LINK.finditer(body):
        u = clean_url(m.group(0).replace("&amp;", "&"))
        if u in found:
            continue
        window = html_to_text(body[max(0, m.start() - 400): m.start()])
        lines = [ln.strip() for ln in window.splitlines() if ln.strip()]
        found[u] = {"url": u, "site": account_site(u) or (ats_from_url(u) or ("web",))[0],
                    "context": " / ".join(lines[-3:])[:200]}
    return list(found.values())


def _html_title(html: str) -> str | None:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    return html_to_text(m.group(1)).strip() if m else None


def _company_from_url(url: str) -> str:
    found = ats_from_url(url)
    if found:
        return found[1].replace("-", " ").title()
    return urlparse(url).netloc.replace("www.", "").split(".")[0].title()
