"""Duplicate detection across sites and agencies (spec §6 step 3)."""

from __future__ import annotations

import re

from rapidfuzz import fuzz

from .text import norm

SOURCE_PRIORITY = {"greenhouse": 0, "lever": 0, "ashby": 0, "workable": 0, "smartrecruiters": 0,
                   "import": 1, "linkedin": 1, "naukri": 1, "indeed": 1, "himalayas": 2, "uxjobs": 3}
_COMPANY_SUFFIX = re.compile(r"\b(inc|llc|ltd|limited|pvt|private|gmbh|corp|corporation|co|technologies|"
                             r"technology|labs|ai|hq|group|holdings)\b")
# Strip location/format noise only; team suffixes ("…, Payments") stay, because they are different roles.
_TITLE_NOISE = re.compile(r"\((?:[^)]*\b(?:remote|hybrid|onsite|on-site|m/f/d|f/m/d|w/m/d|india|us|uk|eu|emea|"
                          r"apac|global|worldwide)\b[^)]*)\)|\b(remote|hybrid|onsite|on-site|m/f/d|f/m/d|w/m/d)\b|"
                          r"\s[-–|]\s*(remote|india|bengaluru|bangalore|dubai|uae|us|usa|uk|emea|apac|"
                          r"global|worldwide|anywhere)\b.*$", re.I)


def norm_company(name: str | None) -> str:
    n = norm(name)
    n = _COMPANY_SUFFIX.sub(" ", n)
    return re.sub(r"\s+", "", n)


def norm_title(title: str | None) -> str:
    t = (title or "").lower()
    t = _TITLE_NOISE.sub(" ", t)
    t = re.sub(r"\bsr\b\.?", "senior", t)
    return norm(t)


def location_group(bucket: str | None) -> str:
    b = bucket or "unknown"
    return "remote" if b.startswith("remote") else b


def dedupe_key(company: str, title: str, bucket: str | None) -> str:
    return f"{norm_company(company)}|{norm_title(title)}|{location_group(bucket)}"


_MINOR = {"the", "and", "of", "for", "a", "an", "to", "in", "ii", "iii", "i"}


def is_same_role(a_company: str, a_title: str, b_company: str, b_title: str, threshold: int = 90) -> bool:
    """Same company and title similarity >= 90. A whole extra word on one side ("Staff Product Designer, AI"
    vs "Staff Product Designer") means a different team/role, not a duplicate."""
    if norm_company(a_company) != norm_company(b_company):
        return False
    ta, tb = norm_title(a_title), norm_title(b_title)
    if fuzz.token_sort_ratio(ta, tb) < threshold:
        return False
    extra = (set(ta.split()) ^ set(tb.split())) - _MINOR
    return not any(len(w) >= 2 and not any(fuzz.ratio(w, o) >= 80 for o in (ta + " " + tb).split() if o != w)
                   for w in extra)


def pick_canonical(rows: list) -> list:
    """Order a group of duplicates: employer ATS first, then has description, then earliest seen."""
    return sorted(rows, key=lambda j: (SOURCE_PRIORITY.get(j.site, 5), 0 if j.description else 1,
                                       j.discovered_at, j.id or 0))
