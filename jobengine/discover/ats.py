"""Public ATS job boards: Greenhouse, Lever, Ashby, Workable, SmartRecruiters.

All endpoints are the documented, unauthenticated job-board APIs that employers publish for
exactly this purpose. Read-only; one request per company board per run.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable

from ..config import Company
from ..http import PoliteClient
from ..text import html_to_text
from .base import JobDetails, Query, RawJob


def _ts(v) -> dt.datetime | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return dt.datetime.fromtimestamp(v / 1000 if v > 1e11 else v, dt.UTC)
    try:
        d = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def _salary(mn, mx, cur, period) -> dict | None:
    if mn is None and mx is None:
        return None
    period = (period or "year").lower()
    period = {"annual": "year", "yearly": "year", "per-year-salary": "year", "1 year": "year",
              "monthly": "month", "per-month-salary": "month", "1 month": "month",
              "hourly": "hour", "per-hour-wage": "hour", "1 hour": "hour"}.get(period, period)
    return {"min": mn, "max": mx, "currency": (cur or "").upper() or None, "period": period}


# ---------- fetchers: company -> list[RawJob] ----------
def greenhouse(http: PoliteClient, c: Company) -> list[RawJob]:
    data = http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{c.slug}/jobs?content=true")
    out = []
    for j in data.get("jobs", []):
        out.append(RawJob(
            site="greenhouse", source_url=j["absolute_url"], apply_url=j["absolute_url"],
            external_id=f"gh:{c.slug}:{j['id']}", company=c.name, title=j["title"],
            location=(j.get("location") or {}).get("name"), description=html_to_text(j.get("content")),
            posted_at=_ts(j.get("first_published") or j.get("updated_at")),
            extra={"via_company_board": f"greenhouse:{c.slug}"},
        ))
    return out


def lever(http: PoliteClient, c: Company) -> list[RawJob]:
    data = http.get_json(f"https://api.lever.co/v0/postings/{c.slug}?mode=json")
    out = []
    for j in data:
        cat = j.get("categories") or {}
        desc = "\n".join(filter(None, [j.get("descriptionPlain"), *(
            f"{li.get('text', '')}\n{html_to_text(li.get('content'))}" for li in j.get("lists") or []
        ), j.get("additionalPlain")]))
        sr = j.get("salaryRange") or {}
        locs = cat.get("allLocations") or ([cat["location"]] if cat.get("location") else [])
        out.append(RawJob(
            site="lever", source_url=j["hostedUrl"], apply_url=j.get("applyUrl"),
            external_id=f"lever:{c.slug}:{j['id']}", company=c.name, title=j["text"],
            location=" / ".join(locs) or None, description=desc, posted_at=_ts(j.get("createdAt")),
            extra={"via_company_board": f"lever:{c.slug}", "workplace": j.get("workplaceType"),
                   "salary": _salary(sr.get("min"), sr.get("max"), sr.get("currency"), sr.get("interval"))},
        ))
    return out


def ashby(http: PoliteClient, c: Company) -> list[RawJob]:
    data = http.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{c.slug}?includeCompensation=true")
    out = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location")] + [s.get("location") for s in j.get("secondaryLocations") or []]
        sal = None
        for comp in ((j.get("compensation") or {}).get("summaryComponents") or []):
            if comp.get("compensationType") == "Salary":
                sal = _salary(comp.get("minValue"), comp.get("maxValue"), comp.get("currencyCode"),
                              comp.get("interval"))
        equity = any(cmp.get("compensationType") == "EquityPercentage" or cmp.get("compensationType") == "Equity"
                     for cmp in ((j.get("compensation") or {}).get("summaryComponents") or []))
        out.append(RawJob(
            site="ashby", source_url=j.get("jobUrl"), apply_url=j.get("applyUrl"),
            external_id=f"ashby:{c.slug}:{j['id']}", company=c.name, title=j["title"],
            location=" / ".join(filter(None, locs)) or None,
            description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
            salary_text=(j.get("compensation") or {}).get("compensationTierSummary"),
            posted_at=_ts(j.get("publishedAt")),
            extra={"via_company_board": f"ashby:{c.slug}", "remote": j.get("isRemote"),
                   "workplace": j.get("workplaceType"), "salary": sal, "equity": equity},
        ))
    return out


def workable(http: PoliteClient, c: Company) -> list[RawJob]:
    data = http.get_json(f"https://apply.workable.com/api/v1/widget/accounts/{c.slug}?details=true")
    out = []
    for j in data.get("jobs", []):
        loc = ", ".join(filter(None, [j.get("city"), j.get("state"), j.get("country")]))
        out.append(RawJob(
            site="workable", source_url=j.get("url") or j.get("shortlink"), apply_url=j.get("application_url"),
            external_id=f"workable:{c.slug}:{j.get('shortcode')}", company=data.get("name") or c.name,
            title=j["title"], location=loc or None, description=html_to_text(j.get("description")),
            posted_at=_ts(j.get("published_on") or j.get("created_at")),
            extra={"via_company_board": f"workable:{c.slug}", "remote": j.get("telecommuting")},
        ))
    return out


def smartrecruiters(http: PoliteClient, c: Company) -> list[RawJob]:
    data = http.get_json(f"https://api.smartrecruiters.com/v1/companies/{c.slug}/postings?limit=100")
    out = []
    for j in data.get("content", []):
        loc = j.get("location") or {}
        url = f"https://jobs.smartrecruiters.com/{c.slug}/{j['id']}"
        out.append(RawJob(
            site="smartrecruiters", source_url=url, apply_url=url,
            external_id=f"sr:{c.slug}:{j['id']}", company=(j.get("company") or {}).get("name") or c.name,
            title=j["name"], location=loc.get("fullLocation") or ", ".join(
                filter(None, [loc.get("city"), loc.get("country")])),
            posted_at=_ts(j.get("releasedDate")),
            extra={"via_company_board": f"smartrecruiters:{c.slug}", "remote": loc.get("remote"),
                   "detail_api": j.get("ref")},
        ))
    return out


def smartrecruiters_details(http: PoliteClient, job: RawJob) -> RawJob:
    ref = job.extra.get("detail_api")
    if not ref:
        return job
    d = http.get_json(ref)
    secs = ((d.get("jobAd") or {}).get("sections") or {})
    job.description = "\n".join(html_to_text((secs.get(k) or {}).get("text")) for k in
                                ("companyDescription", "jobDescription", "qualifications", "additionalInformation"))
    return job


WORKDAY_SEARCHES = ("design",)          # one broad search; title_relevance keeps only design roles
_WD_LAST = [0.0]


def _wd_wait() -> None:
    """Workday rate-limits across all its customer sites together, so space every Workday request out."""
    import random
    import time

    gap = random.uniform(6, 10) - (time.monotonic() - _WD_LAST[0])
    if gap > 0:
        time.sleep(gap)
    _WD_LAST[0] = time.monotonic()


def workday(http: PoliteClient, c: Company) -> list[RawJob]:
    """Workday career sites (big employers: Walmart, Adobe, NVIDIA, Mastercard, Target…). Uses the public JSON
    endpoint behind each employer's own careers page. companies.yaml: ats workday, slug = tenant,
    host = <tenant>.wdN.myworkdayjobs.com, site = career-site name from the careers URL."""
    from ..text import title_relevance

    if not (c.host and c.site):
        raise ValueError("workday companies need host and site in companies.yaml")
    base = f"https://{c.host}/wday/cxs/{c.slug}/{c.site}"
    out, seen = [], set()
    for q in WORKDAY_SEARCHES:
        _wd_wait()
        r = http.request("POST", f"{base}/jobs",
                         json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": q})
        r.raise_for_status()
        for p in r.json().get("jobPostings") or []:
            path, title = p.get("externalPath"), p.get("title") or ""
            if not path or path in seen or not title_relevance(title, [])[0]:
                continue
            seen.add(path)
            _wd_wait()
            info = (http.get_json(f"{base}{path}") or {}).get("jobPostingInfo") or {}
            url = info.get("externalUrl") or f"https://{c.host}/{c.site}{path}"
            out.append(RawJob(
                site="workday", source_url=url, apply_url=url,
                external_id=f"wd:{c.slug}:{info.get('jobReqId') or path}", company=c.name, title=title,
                location=info.get("location") or p.get("locationsText"),
                description=html_to_text(info.get("jobDescription")),
                posted_at=_ts(info.get("startDate")),
                extra={"via_company_board": f"workday:{c.slug}"},
            ))
    return out


FETCHERS: dict[str, Callable[[PoliteClient, Company], list[RawJob]]] = {
    "greenhouse": greenhouse, "lever": lever, "ashby": ashby,
    "workable": workable, "smartrecruiters": smartrecruiters, "workday": workday,
}

PROBE_URLS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json&limit=1",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
    "workable": "https://apply.workable.com/api/v1/widget/accounts/{slug}",
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=1",
}


def probe(http: PoliteClient, ats: str, slug: str, require_jobs: bool = False) -> bool | None:
    """True if the board exists, False if not, None if we could not check (rate-limited/blocked).

    Lever/SmartRecruiters answer 200 with an empty list for unknown slugs, and Workable has many dormant
    accounts with zero jobs, so for those (and whenever require_jobs) at least one posting is required."""
    from ..http import Blocked

    try:
        r = http.get(PROBE_URLS[ats].format(slug=slug))
    except Blocked:
        return None
    except Exception:
        return False
    if r.status_code != 200:
        return False
    try:
        data = r.json()
    except ValueError:
        return False
    if ats == "lever":
        return isinstance(data, list) and len(data) > 0
    if ats == "smartrecruiters":
        return bool(data.get("content"))
    if ats == "workable":
        return bool(data.get("jobs"))
    if ats in ("ashby", "greenhouse"):
        if require_jobs:
            if ats == "greenhouse":
                jr = http.get(PROBE_URLS[ats].format(slug=slug) + "/jobs")
                return jr.status_code == 200 and bool(jr.json().get("jobs"))
            return bool(data.get("jobs"))
        return "jobs" in data if ats == "ashby" else isinstance(data, dict)
    return isinstance(data, dict)


class CompanyBoardsAdapter:
    """SiteAdapter over every enabled company in config/companies.yaml."""

    name = "Company career pages"
    tier = "ats"

    def __init__(self, http: PoliteClient, companies: list[Company]):
        self.http, self.companies = http, companies
        self.errors: list[str] = []

    def discover(self, query: Query) -> list[RawJob]:
        from ..text import title_relevance

        out: list[RawJob] = []
        for c in self.companies:
            if not c.enabled or c.ats not in FETCHERS:
                continue
            try:
                jobs = FETCHERS[c.ats](self.http, c)
            except Exception as e:  # one bad board must not stop the run
                self.errors.append(f"{c.name} ({c.ats}:{c.slug}): {type(e).__name__}: {e}")
                continue
            for j in jobs:
                if title_relevance(j.title, query.exclude_keywords)[0]:
                    if j.site == "smartrecruiters":
                        try:
                            j = smartrecruiters_details(self.http, j)
                        except Exception as e:
                            self.errors.append(f"{c.name} details: {e}")
                    out.append(j)
        return out

    def fetch_details(self, url: str) -> JobDetails:
        raise NotImplementedError("board fetch already includes details")

    def prefill(self, page, app):
        raise NotImplementedError("Phase 3")

    def submit(self, page, app):
        raise NotImplementedError("Phase 4")
