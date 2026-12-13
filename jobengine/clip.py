"""Send to JobEngine: save the jobs on a page the owner is looking at in their own browser.

The owner browses Naukri, Indeed, LinkedIn, Wellfound… signed in as usual and clicks the "Send to JobEngine"
bookmark. Only that page's content is sent (no robot visits the site, nothing runs in the background):
  - a job page        → the full job (from the page's structured JobPosting data, else its text)
  - a search page     → each job card as a lead (title, company, link); open the job and click again to get
                        its full description, or JobEngine matches it to the same job from a company board.
The text comes from a third-party page: it is stored as job data only and never treated as instructions."""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

from sqlmodel import Session

from .config import Config
from .discover.ats import _ts
from .discover.base import RawJob
from .imports import account_site, clean_url, site_slug
from .text import html_to_text

JOB_LINK = re.compile(
    r"naukri\.com/job-listings-|linkedin\.com/jobs/view/\d+|indeed\.[a-z.]+/(?:viewjob|rc/clk|pagead/clk)|"
    r"indeed\.[a-z.]+/.*[?&]jk=|glassdoor\.[a-z.]+/job-listing/|wellfound\.com/jobs/\d+|foundit\.in/job/|"
    r"iimjobs\.com/j/|instahyre\.com/job-|hirist\.[a-z]+/j/|cutshort\.io/job/", re.I)
MAX_LEADS = 80


def _site(url: str) -> str:
    name = account_site(url)
    if name:
        return site_slug(name)
    host = urlparse(url).netloc.lower().removeprefix("www.")
    return re.sub(r"[^a-z0-9]+", "", host.split(".")[0]) or "clip"


def _jobposting(objs) -> dict | None:
    stack = list(objs) if isinstance(objs, list) else [objs]
    while stack:
        o = stack.pop(0)
        if isinstance(o, list):
            stack.extend(o)
        elif isinstance(o, dict):
            t = o.get("@type")
            if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
                return o
            if "@graph" in o:
                stack.extend(o["@graph"] if isinstance(o["@graph"], list) else [o["@graph"]])
    return None


def _ld_location(ld: dict) -> str | None:
    locs = ld.get("jobLocation")
    locs = locs if isinstance(locs, list) else [locs] if locs else []
    parts = []
    for loc in locs[:3]:
        addr = (loc or {}).get("address") or {} if isinstance(loc, dict) else {}
        if isinstance(addr, dict):
            country = addr.get("addressCountry")
            country = country.get("name") if isinstance(country, dict) else country
            parts.append(", ".join(filter(None, [addr.get("addressLocality"), addr.get("addressRegion"), country])))
    txt = "; ".join(p for p in parts if p)
    if ld.get("jobLocationType") == "TELECOMMUTE":
        txt = f"Remote{' — ' + txt if txt else ''}"
    return txt or None


def _from_ld(page_url: str, ld: dict) -> RawJob | None:
    org = ld.get("hiringOrganization") or {}
    company = (org.get("name") if isinstance(org, dict) else str(org)) or ""
    title = (ld.get("title") or "").strip()
    desc = html_to_text(ld.get("description") or "")
    if not title or not company:
        return None
    url = clean_url(ld.get("url") or page_url) if (ld.get("url") or "").startswith("http") else clean_url(page_url)
    sal = ld.get("baseSalary") or {}
    val = sal.get("value") if isinstance(sal, dict) else None
    salary_text = None
    if isinstance(val, dict) and (val.get("minValue") or val.get("value")):
        top = f"-{val.get('maxValue')}" if val.get("maxValue") else ""
        salary_text = (f"{sal.get('currency', '')} {val.get('minValue') or val.get('value')}{top} "
                       f"per {val.get('unitText', 'YEAR')}")
    return RawJob(site=_site(url), source_url=url, apply_url=url, external_id=f"clip:{url}", company=company.strip(),
                  title=title, location=_ld_location(ld), description=desc, salary_text=salary_text,
                  posted_at=_ts(ld.get("datePosted")), expires_at=_ts(ld.get("validThrough")),
                  extra={"imported_from": account_site(url) or "clip", "clipped": True,
                         "remote": ld.get("jobLocationType") == "TELECOMMUTE"})


def _lead(link: dict) -> RawJob | None:
    href = clean_url(link.get("href") or "")
    if not JOB_LINK.search(href):
        return None
    lines = [ln.strip() for ln in (link.get("card") or link.get("text") or "").splitlines() if ln.strip()]
    title = (link.get("text") or "").strip().splitlines()[0] if (link.get("text") or "").strip() else ""
    title = title or (lines[0] if lines else "")
    rest = [ln for ln in lines if title not in ln and 1 < len(ln) < 80]   # skips "<title> with verification"
    company = rest[0] if rest else ""
    if not title or not company:
        return None
    loc = next((ln for ln in rest[1:6] if re.search(
        r"remote|hybrid|india|bengaluru|bangalore|mumbai|pune|delhi|gurgaon|gurugram|noida|hyderabad|chennai|"
        r"kochi|trivandrum|thiruvananthapuram|dubai|abu dhabi|uae|united arab emirates", ln, re.I)), None)
    return RawJob(site=_site(href), source_url=href, apply_url=href, external_id=f"clip:{href}", company=company,
                  title=title[:200], location=loc, description="\n".join(lines)[:1500],
                  extra={"imported_from": account_site(href) or "clip", "clipped": True, "lead": True})


def save_cards(session: Session, cfg: Config, cards_text: str) -> dict:
    """Cards read from a search page in one go (Chrome scan): one card per line,
    `url ;; title ;; card text with lines joined by ' | '`. Saved as leads, then scored."""
    from .pipeline import dedupe, filter_and_score, normalize, store_raw_jobs

    raws, seen = [], set()
    for line in (cards_text or "").splitlines()[:MAX_LEADS]:
        parts = [p.strip() for p in line.split(";;")]
        if len(parts) < 2:
            continue
        card = "\n".join(p.strip() for p in (parts[2] if len(parts) > 2 else "").split(" | "))
        j = _lead({"href": parts[0], "text": parts[1], "card": f"{parts[1]}\n{card}"})
        if j and j.source_url not in seen:
            seen.add(j.source_url)
            raws.append(j)
    new, before = store_raw_jobs(session, raws)
    session.commit()
    normalize(session, cfg)
    dedupe(session)
    filter_and_score(session, cfg)
    return {"cards": len(raws), "new": new, "already_had": before}


def clip(session: Session, cfg: Config, page: dict) -> dict:
    """page = {url, title, ld: [json strings], links: [{href, text, card}], text}. Returns counts."""
    from .pipeline import dedupe, filter_and_score, normalize, store_raw_jobs

    url = str(page.get("url") or "")
    if not url.startswith("http"):
        raise ValueError("no page address received")
    raws: list[RawJob] = []
    for s in (page.get("ld") or [])[:20]:
        try:
            ld = _jobposting(json.loads(s))
        except (ValueError, TypeError):
            continue
        if ld:
            j = _from_ld(url, ld)
            if j:
                raws.append(j)
                break
    kind = "job"
    if not raws:
        leads, seen = [], set()
        for link in (page.get("links") or [])[:400]:
            j = _lead(link) if isinstance(link, dict) else None
            if j and j.source_url not in seen:
                seen.add(j.source_url)
                leads.append(j)
        if len(leads) >= 2:
            raws, kind = leads[:MAX_LEADS], "leads"
    if not raws:
        text = str(page.get("text") or "").strip()
        title = re.split(r"\s[|\-–]\s", str(page.get("title") or ""))[0].strip()
        if len(text) < 400 or not title:
            raise ValueError("no job found on this page: open a job (or a search results page) and click again")
        raise ValueError("couldn't read the company on this page: use 'Add a job' on the dashboard for it")
    new, seen_before = store_raw_jobs(session, raws)
    session.commit()
    normalize(session, cfg)
    dedupe(session)
    filter_and_score(session, cfg)
    return {"kind": kind, "found": len(raws), "new": new, "already_had": seen_before,
            "titles": [f"{r.title} — {r.company}" for r in raws[:5]]}
