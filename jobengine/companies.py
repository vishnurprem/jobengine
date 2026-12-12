"""Company database tools: verify boards live, list candidates found in job sources, promote them."""

from __future__ import annotations

import datetime as dt
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml
from sqlmodel import Session, select

from .config import CONFIG_DIR, Companies, Company
from .db import CompanyCandidate
from .discover.ats import probe
from .http import PoliteClient

HEADER_END = "companies:"
ATS_ORDER = ["greenhouse", "lever", "ashby", "smartrecruiters", "workable"]


def _slug_variants(c: Company) -> list[str]:
    base = re.sub(r"\(.*?\)", "", c.name).strip().lower()
    v = [c.slug, re.sub(r"[^a-z0-9]", "", base), re.sub(r"[^a-z0-9]+", "-", base).strip("-")]
    return list(dict.fromkeys(x for x in v if x))


def verify(companies: list[Company], fix: bool) -> list[tuple[Company, str]]:
    """Return (company, note). With fix=True, try other ATS platforms / slug variants."""
    http = PoliteClient(pause_s=(0.3, 0.8))

    def check(c: Company) -> tuple[Company, str]:
        if c.ats == "workday":
            return c, "skipped (workday adapter planned)"
        found = probe(http, c.ats, c.slug)
        if found:
            return c.model_copy(update={"enabled": True, "verify_note": None,
                                        "verified_on": dt.date.today()}), "ok"
        if found is None:
            return c.model_copy(update={"verify_note": "unverified: rate-limited"}), "unverified"
        if fix:
            for ats in [c.ats] + [a for a in ATS_ORDER if a != c.ats]:
                for slug in _slug_variants(c):
                    if (ats, slug) == (c.ats, c.slug):
                        continue
                    # An alternative board must have open jobs, so dormant same-name accounts don't match.
                    if probe(http, ats, slug, require_jobs=True):
                        return c.model_copy(update={"ats": ats, "slug": slug, "enabled": True,
                                                    "verify_note": f"fixed from {c.ats}:{c.slug}",
                                                    "verified_on": dt.date.today()}), f"fixed -> {ats}:{slug}"
        return c.model_copy(update={"enabled": False, "verify_note": "board not found",
                                    "verified_on": dt.date.today()}), "not found"

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:   # 4 parallel, each host still paced
            return list(pool.map(check, companies))
    finally:
        http.close()


def write_companies(companies: list[Company], path: Path = CONFIG_DIR / "companies.yaml") -> None:
    text = path.read_text(encoding="utf-8")
    header = text[: text.index(HEADER_END)] if HEADER_END in text else ""
    Companies(companies=companies)  # validate before writing
    lines = [header + HEADER_END]
    for c in companies:
        d = c.model_dump(exclude_none=True)
        if d.get("enabled", True):
            d.pop("enabled", None)
        if "verified_on" in d:
            d["verified_on"] = d["verified_on"].isoformat()
        lines.append("  - " + yaml.safe_dump(d, default_flow_style=True, sort_keys=False, width=1000,
                                             allow_unicode=True).strip())
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def candidates(session: Session) -> list[CompanyCandidate]:
    return session.exec(select(CompanyCandidate).where(CompanyCandidate.promoted == False)).all()  # noqa: E712


def promote(session: Session, ids: list[int], companies: list[Company]) -> list[str]:
    added = []
    for cid in ids:
        cand = session.get(CompanyCandidate, cid)
        if not cand or cand.promoted:
            continue
        if any(c.ats == cand.ats and c.slug.lower() == cand.slug.lower() for c in companies):
            cand.promoted = True
            continue
        companies.append(Company(name=cand.name, ats=cand.ats, slug=cand.slug, categories=[], regions=[]))
        cand.promoted = True
        session.add(cand)
        added.append(f"{cand.name} ({cand.ats}:{cand.slug})")
    write_companies(companies)
    session.commit()
    return added
