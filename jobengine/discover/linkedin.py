"""LinkedIn public job search, signed out (owner's decision 2026-12-13).

Uses only the pages LinkedIn serves to anyone without an account (jobs-guest). No login, no cookies, so no account
is involved. LinkedIn rate-limits these quickly: requests are spaced 12-25 s apart and the run stops for LinkedIn at
the first 429/403 (PoliteClient.Blocked) — never retried or worked around.

Signed out, LinkedIn hides the employer's own application link; the job keeps its LinkedIn URL and Claude finds the
company form (or Easy Apply) in your Chrome at apply time.
"""

from __future__ import annotations

import datetime as dt
import html as htmlmod
import re
from collections.abc import Iterable

from ..http import Blocked, PoliteClient
from ..text import html_to_text, title_relevance
from .base import Query, RawJob

SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
DETAIL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}"
VIEW = "https://www.linkedin.com/jobs/view/{id}"
# A common desktop browser string (no personal details). The default JobEngine agent is refused outright.
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0 Safari/537.36")


def _clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def parse_search(html: str) -> list[dict]:
    """Job cards from a jobs-guest search page."""
    out = []
    for block in re.split(r"(?=<li[\s>])", html):
        m = re.search(r"urn:li:jobPosting:(\d+)", block)
        if not m:
            continue
        title = re.search(r'base-search-card__title[^>]*>(.*?)</h3>', block, re.S)
        company = re.search(r'base-search-card__subtitle[^>]*>(.*?)</h4>', block, re.S)
        loc = re.search(r'job-search-card__location[^>]*>(.*?)</span>', block, re.S)
        posted = re.search(r'<time[^>]*datetime="([\d-]+)"', block)
        out.append({"id": m.group(1), "title": _clean(title.group(1) if title else ""),
                    "company": _clean(company.group(1) if company else ""),
                    "location": _clean(loc.group(1) if loc else ""),
                    "posted": posted.group(1) if posted else None})
    return out


def parse_detail(html: str) -> dict:
    desc = re.search(r'show-more-less-html__markup[^>]*>(.*?)</div>', html, re.S)
    crit = [_clean(x) for x in re.findall(r'description__job-criteria-text[^>]*>(.*?)</span>', html, re.S)]
    if "apply-link-offsite" in html:
        mode = "company_site"
    elif re.search(r"apply-link-onsite|onsite-apply|easy[- ]?apply", html, re.I):
        mode = "easy_apply"
    else:
        mode = "unknown"
    return {"title": _clean((re.search(r'top-card-layout__title[^>]*>(.*?)<', html, re.S) or [None, ""])[1]),
            "company": _clean((re.search(r'topcard__org-name-link[^>]*>(.*?)<', html, re.S) or [None, ""])[1]),
            "location": _clean((re.search(r'topcard__flavor--bullet[^>]*>(.*?)<', html, re.S) or [None, ""])[1]),
            "description": html_to_text(desc.group(1)) if desc else "",
            "criteria": crit, "apply_mode": mode}


def fetch_one(url: str) -> RawJob | None:
    """One LinkedIn job from its link (public page, signed out). None if it is not a LinkedIn job link."""
    m = re.search(r"linkedin\.com/.*?(?:/jobs/view/(?:[\w-]*-)?(\d+)|currentJobId=(\d+))", url)
    if not m:
        return None
    jid = m.group(1) or m.group(2)
    http = PoliteClient(pause_s=(1, 2), user_agent=BROWSER_UA)
    try:
        r = http.get(DETAIL.format(id=jid))
        r.raise_for_status()
    finally:
        http.close()
    d = parse_detail(r.text)
    if not d["title"]:
        return None
    view = VIEW.format(id=jid)
    return RawJob(site="linkedin", source_url=view, apply_url=view, external_id=f"linkedin:{jid}",
                  company=d["company"] or "(unknown)", title=d["title"], location=d["location"] or None,
                  description=d["description"] or None,
                  extra={"board": "linkedin", "board_apply": d["apply_mode"], "criteria": d["criteria"]})


class LinkedInPublic:
    name = "LinkedIn (public)"
    tier = "account"

    def __init__(self, cfg, known_ids: Iterable[str] = ()):
        self.cfg = cfg                         # config.PublicLinkedIn
        self.known = set(known_ids)            # "linkedin:<id>" already in the database: no detail fetch
        self.http = PoliteClient(pause_s=tuple(cfg.pause_s), user_agent=BROWSER_UA)
        self.errors: list[str] = []

    def discover(self, query: Query) -> list[RawJob]:
        out: list[RawJob] = []
        cards: dict[str, dict] = {}
        try:
            for kw in self.cfg.keywords:
                for loc in self.cfg.locations:
                    params = {"keywords": kw, "f_TPR": f"r{self.cfg.posted_within_days * 86400}", "start": 0}
                    if loc.lower() in ("worldwide", "remote"):
                        params.update(location="Worldwide", f_WT=2)
                    else:
                        params["location"] = loc
                    r = self.http.get(SEARCH, params=params)
                    if r.status_code != 200:
                        self.errors.append(f"linkedin search '{kw}' / {loc}: HTTP {r.status_code}")
                        continue
                    for c in parse_search(r.text):
                        if c["id"] in cards or f"linkedin:{c['id']}" in self.known:
                            continue
                        if not title_relevance(c["title"], query.exclude_keywords)[0]:
                            continue
                        c["remote"] = "f_WT" in params
                        cards[c["id"]] = c
            for c in list(cards.values())[: self.cfg.max_new_jobs_per_run]:
                r = self.http.get(DETAIL.format(id=c["id"]))
                if r.status_code != 200:
                    self.errors.append(f"linkedin job {c['id']}: HTTP {r.status_code}")
                    continue
                d = parse_detail(r.text)
                posted = dt.datetime.fromisoformat(c["posted"]).replace(tzinfo=dt.UTC) if c.get("posted") else None
                url = VIEW.format(id=c["id"])
                out.append(RawJob(
                    site="linkedin", source_url=url, apply_url=url, external_id=f"linkedin:{c['id']}",
                    company=d["company"] or c["company"], title=d["title"] or c["title"],
                    location=d["location"] or c["location"], description=d["description"] or None,
                    posted_at=posted,
                    extra={"remote": True if c.get("remote") else None, "board": "linkedin",
                           "board_apply": d["apply_mode"], "criteria": d["criteria"]}))
        except Blocked as e:
            self.errors.append(f"linkedin stopped for this run: {e}")
        finally:
            self.http.close()
        return out
