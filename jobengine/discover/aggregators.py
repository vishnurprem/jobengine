"""Aggregators: Himalayas (public JSON API) and UX Jobs (public partner JSON feeds).

Aggregator jobs are resolved to the employer's own posting where possible (spec §5), and any
ATS board found in an apply link is recorded as a company candidate.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from urllib.parse import urlparse

from ..http import PoliteClient
from ..text import html_to_text, title_relevance
from .ats import _salary, _ts
from .base import JobDetails, Query, RawJob

ATS_PATTERNS = [
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)")),
    ("lever", re.compile(r"jobs\.(?:eu\.)?lever\.co/([\w.-]+)")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)")),
    ("workable", re.compile(r"apply\.workable\.com/([\w-]+)")),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([\w-]+)")),
]
EMPLOYER_HOST_HINTS = ("greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "smartrecruiters.com",
                       "recruitee.com", "myworkdayjobs.com", "bamboohr.com", "teamtailor.com", "personio",
                       "breezy.hr", "jobvite.com", "icims.com", "rippling.com", "dover.com", "wellfound.com",
                       "linkedin.com/jobs", "keka.com", "zohorecruit", "darwinbox", "freshteam.com")


def ats_from_url(url: str | None) -> tuple[str, str] | None:
    if not url:
        return None
    for ats, rx in ATS_PATTERNS:
        m = rx.search(url)
        if m and m.group(1).lower() not in ("embed", "v1", "jobs"):
            return ats, m.group(1)
    return None


def json_ld_jobposting(html: str) -> dict | None:
    for m in re.findall(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", html, re.S | re.I):
        try:
            d = json.loads(m.strip())
        except ValueError:
            continue
        for item in d if isinstance(d, list) else d.get("@graph", [d]):
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return None


class Himalayas:
    name = "Himalayas"
    tier = "aggregator"
    SEARCHES = ["product designer", "product design lead", "head of design", "design engineer",
                "ux designer", "ux engineer", "design technologist", "ai product designer"]

    def __init__(self, http: PoliteClient):
        self.http = http
        self.errors: list[str] = []

    def discover(self, query: Query) -> list[RawJob]:
        seen: set[str] = set()
        out: list[RawJob] = []
        for q in self.SEARCHES:
            for page in range(1, min(query.max_pages, 3) + 1):   # R5: max 3 result pages per search
                try:
                    data = self.http.get_json("https://himalayas.app/jobs/api/search",
                                              params={"q": q, "sort": "recent", "page": page})
                except Exception as e:
                    self.errors.append(f"himalayas '{q}' p{page}: {e}")
                    break
                jobs = data.get("jobs") or []
                if not jobs:
                    break
                for j in jobs:
                    guid = j.get("guid")
                    if not guid or guid in seen or not title_relevance(j.get("title", ""), query.exclude_keywords)[0]:
                        continue
                    seen.add(guid)
                    restr = j.get("locationRestrictions") or []
                    if not restr:
                        loc = "Remote — Worldwide"
                    elif len(restr) <= 6:
                        loc = "Remote — " + ", ".join(restr)
                    else:
                        loc = f"Remote — {len(restr)} countries" + (" incl. India" if "India" in restr else "") + \
                              (" incl. UAE" if "United Arab Emirates" in restr else "")
                    out.append(RawJob(
                        site="himalayas", source_url=guid, apply_url=j.get("applicationLink"),
                        external_id=f"himalayas:{guid}", company=j.get("companyName") or "",
                        title=j.get("title") or "", location=loc,
                        description=html_to_text(j.get("description")),
                        posted_at=_ts(j.get("pubDate")), expires_at=_ts(j.get("expiryDate")),
                        extra={"remote": True, "countries": restr,
                               "salary": _salary(j.get("minSalary"), j.get("maxSalary"), j.get("currency"),
                                                 j.get("salaryPeriod")),
                               "seniority": j.get("seniority"), "company_slug": j.get("companySlug")},
                    ))
        return out

    def fetch_details(self, url: str) -> JobDetails:
        # Documented status check: /jobs/api/companies/<company>/jobs/<slug> -> 200 open, 410 closed.
        path = urlparse(url).path
        r = self.http.get(f"https://himalayas.app/jobs/api{path}")
        return JobDetails(site="himalayas", source_url=url, company="", title="", is_active=r.status_code == 200)

    def prefill(self, page, app):
        raise NotImplementedError

    def submit(self, page, app):
        raise NotImplementedError


class UXJobs:
    name = "UX Jobs"
    tier = "aggregator"
    FEEDS = ["senior-remote", "remote", "latest"]

    def __init__(self, http: PoliteClient):
        self.http = http
        self.errors: list[str] = []

    def discover(self, query: Query) -> list[RawJob]:
        seen: set[str] = set()
        out: list[RawJob] = []
        for feed in self.FEEDS:
            try:
                data = self.http.get_json(f"https://jobs.uxjobs.io/api/export/partner/{feed}.json")
            except Exception as e:
                self.errors.append(f"uxjobs {feed}: {e}")
                continue
            for j in data.get("jobs", []):
                if j["id"] in seen or not title_relevance(j.get("title", ""), query.exclude_keywords)[0]:
                    continue
                seen.add(j["id"])
                loc = j.get("location") or ""
                if j.get("country_name") and j["country_name"] not in loc:
                    loc = f"{loc} ({j['country_name']})"
                out.append(RawJob(
                    site="uxjobs", source_url=j["url"], external_id=f"uxjobs:{j['id']}",
                    company=j.get("company") or "", title=j.get("title") or "", location=loc,
                    salary_text=j.get("salary") if isinstance(j.get("salary"), str) else None,
                    posted_at=_ts(j.get("posted_at")),
                    extra={"remote": j.get("remote"), "workplace": j.get("workplace"),
                           "countries": [j["country"]] if j.get("country") else []},
                ))
        # The feed has no descriptions: read each kept job's page once for the original apply link.
        for job in out:
            try:
                self._resolve(job)
            except Exception as e:
                self.errors.append(f"uxjobs resolve {job.source_url}: {e}")
        return out

    def _resolve(self, job: RawJob) -> None:
        r = self.http.get(job.source_url)
        if r.status_code != 200:
            return
        ld = json_ld_jobposting(r.text) or {}
        if ld.get("validThrough"):
            job.expires_at = _ts(ld["validThrough"])
        if ld.get("applicantLocationRequirements"):
            req = ld["applicantLocationRequirements"]
            names = [x.get("name") for x in (req if isinstance(req, list) else [req]) if isinstance(x, dict)]
            job.extra["countries"] = [n for n in names if n]
        links = re.findall(r'href="(https?://[^"]+)"', r.text)
        employer = next((u for u in links if any(h in u for h in EMPLOYER_HOST_HINTS)), None)
        job.apply_url = employer
        job.description = html_to_text(ld.get("description"))  # teaser; full text fetched from employer below
        if employer:
            job.extra["employer_url"] = employer
            try:
                er = self.http.get(employer)
                eld = json_ld_jobposting(er.text) if er.status_code == 200 else None
                if eld and eld.get("description"):
                    job.description = html_to_text(eld["description"])
                elif er.status_code == 200:
                    job.description = html_to_text(er.text)[:20000]
                elif er.status_code in (404, 410):
                    job.expires_at = dt.datetime.now(dt.UTC)  # employer page gone -> expired
            except Exception as e:
                self.errors.append(f"employer page {employer}: {e}")

    def fetch_details(self, url: str) -> JobDetails:
        raise NotImplementedError

    def prefill(self, page, app):
        raise NotImplementedError

    def submit(self, page, app):
        raise NotImplementedError
