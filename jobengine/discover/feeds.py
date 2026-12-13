"""Free public job feeds (no account, no AI tokens). Each one's robots.txt and API terms were checked on
2026-12-13:
  We Work Remotely  RSS per category, robots allows it.
  Jobicy            public API; asks for credit + apply links to the original job URL (we keep its URL).
  Arbeitnow         public job-board API, robots allows it (mostly Europe; remote roles kept).
Left out on purpose: RemoteOK (robots.txt turns away AI agents acting for users) and Remotive (robots.txt
disallows /api/ for all tools, despite a published API)."""

from __future__ import annotations

import datetime as dt
import html
import re
from email.utils import parsedate_to_datetime

from ..http import PoliteClient
from ..text import html_to_text, title_relevance
from .base import JobDetails, Query, RawJob


def _tag(item: str, name: str) -> str:
    m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", item, re.S)
    if not m:
        return ""
    v = m.group(1).strip()
    v = re.sub(r"^<!\[CDATA\[(.*)\]\]>$", r"\1", v, flags=re.S)
    return html.unescape(v).strip()


def _countries(geo: str) -> list[str]:
    geo = (geo or "").strip()
    if not geo or re.search(r"anywhere|worldwide|global", geo, re.I):
        return []
    return [c.strip() for c in re.split(r",|/|;|\band\b", geo) if c.strip()]


class _Feed:
    tier = "aggregator"

    def __init__(self, http: PoliteClient):
        self.http = http
        self.errors: list[str] = []

    def fetch_details(self, url: str) -> JobDetails:  # listings carry the full description already
        return JobDetails(site=self.site, source_url=url, company="", title="", is_active=True)

    def prefill(self, page, app):
        raise NotImplementedError

    def submit(self, page, app):
        raise NotImplementedError


class WeWorkRemotely(_Feed):
    name = "We Work Remotely"
    site = "weworkremotely"
    FEEDS = ["https://weworkremotely.com/categories/remote-design-jobs.rss",
             "https://weworkremotely.com/categories/remote-product-jobs.rss"]

    def discover(self, query: Query) -> list[RawJob]:
        out, seen = [], set()
        for url in self.FEEDS:
            try:
                r = self.http.get(url)
                r.raise_for_status()
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"weworkremotely {url}: {e}")
                continue
            for item in re.findall(r"<item>(.*?)</item>", r.text, re.S):
                link = _tag(item, "link") or _tag(item, "guid")
                full = _tag(item, "title")                      # "Company: Job title"
                company, _, title = full.partition(": ")
                if not title:
                    company, title = "", full
                if not link or link in seen or not title_relevance(title, query.exclude_keywords)[0]:
                    continue
                seen.add(link)
                region = _tag(item, "region")
                try:
                    posted = parsedate_to_datetime(_tag(item, "pubDate"))
                except (TypeError, ValueError):
                    posted = None
                out.append(RawJob(site=self.site, source_url=link, apply_url=link, external_id=f"wwr:{link}",
                                  company=company.strip(), title=title.strip(),
                                  location=f"Remote — {region or 'Anywhere'}",
                                  description=html_to_text(_tag(item, "description")), posted_at=posted,
                                  extra={"remote": True, "countries": _countries(region), "via": "We Work Remotely"}))
        return out


class Jobicy(_Feed):
    name = "Jobicy"
    site = "jobicy"

    def discover(self, query: Query) -> list[RawJob]:
        out = []
        try:
            data = self.http.get_json("https://jobicy.com/api/v2/remote-jobs",
                                      params={"count": 50, "industry": "design-multimedia"})
        except Exception as e:  # noqa: BLE001
            self.errors.append(f"jobicy: {e}")
            return out
        for j in data.get("jobs") or []:
            title, url = j.get("jobTitle") or "", j.get("url") or ""
            if not url or not title_relevance(title, query.exclude_keywords)[0]:
                continue
            geo = j.get("jobGeo") or ""
            out.append(RawJob(site=self.site, source_url=url, apply_url=url, external_id=f"jobicy:{j.get('id')}",
                              company=html.unescape(j.get("companyName") or ""), title=html.unescape(title),
                              location=f"Remote — {geo or 'Anywhere'}",
                              description=html_to_text(j.get("jobDescription") or j.get("jobExcerpt")),
                              posted_at=_iso(j.get("pubDate")), expires_at=_iso(j.get("expiryDate")),
                              extra={"remote": True, "countries": _countries(geo), "via": "Jobicy",
                                     "seniority": j.get("jobLevel")}))
        return out


class Arbeitnow(_Feed):
    name = "Arbeitnow"
    site = "arbeitnow"

    def discover(self, query: Query) -> list[RawJob]:
        out = []
        for page in range(1, min(query.max_pages, 3) + 1):
            try:
                data = self.http.get_json("https://www.arbeitnow.com/api/job-board-api", params={"page": page})
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"arbeitnow p{page}: {e}")
                break
            for j in data.get("data") or []:
                title, url = j.get("title") or "", j.get("url") or ""
                if not j.get("remote") or not url or not title_relevance(title, query.exclude_keywords)[0]:
                    continue
                ts = j.get("created_at")
                out.append(RawJob(site=self.site, source_url=url, apply_url=url,
                                  external_id=f"arbeitnow:{j.get('slug')}", company=j.get("company_name") or "",
                                  title=title, location=f"Remote — {j.get('location') or 'Europe'}",
                                  description=html_to_text(j.get("description")),
                                  posted_at=dt.datetime.fromtimestamp(ts, dt.UTC) if isinstance(ts, int) else None,
                                  extra={"remote": True, "countries": _countries(j.get("location") or ""),
                                         "via": "Arbeitnow"}))
            if not (data.get("links") or {}).get("next"):
                break
        return out


def _iso(v) -> dt.datetime | None:
    try:
        d = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=dt.UTC)
    except (TypeError, ValueError):
        return None
