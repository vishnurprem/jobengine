"""Your saved job filters: set in the dashboard, stored in data/filters.json, read by the dashboard, the CLI
(`jobengine picks`) and Claude Code. One implementation so everyone sees the same list."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from .config import DATA_DIR

PATH = DATA_DIR / "filters.json"


class Filters(BaseModel):
    min_score: int = Field(70, ge=0, le=100)
    buckets: list[str] = Field(default_factory=lambda: ["india", "remote_india", "remote_worldwide", "remote_apac",
                                                        "uae", "remote_unspecified"])
    sites: list[str] = Field(default_factory=list)          # empty = all sources
    min_salary_lpa: int = Field(0, ge=0)                     # only applied when salary is listed
    hide_undisclosed_salary: bool = False
    max_age_days: int = Field(45, ge=1, le=365)
    include_ineligible: bool = False
    query: str = ""                                          # words that must all appear in company/title/location
    exclude_companies: list[str] = Field(default_factory=list)
    # Apply behaviour: by default a form with unanswered optional essay questions waits for you.
    submit_with_blank_essays: bool = False


def load(path: Path = PATH) -> Filters:
    try:
        return Filters.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Filters()


def save(f: Filters, path: Path = PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f.model_dump_json(indent=1), encoding="utf-8")


def matches(j: dict, f: Filters) -> tuple[bool, list[str]]:
    """j is a dashboard job dict (dashboard.collect). Returns (match, reasons it failed)."""
    why = []
    if j["list"] in ("filtered", "duplicate", "unscored"):
        why.append(j["list"])
    if j["score"] is None or j["score"] < f.min_score:
        why.append(f"score < {f.min_score}")
    if not f.include_ineligible and j.get("eligible") is False:
        why.append("ineligible")
    bucket = j.get("bucket") or ""
    if f.buckets and bucket not in f.buckets and not (f.include_ineligible and bucket.startswith("restricted")):
        why.append(f"location {bucket or 'unknown'}")
    if f.sites and j["site"] not in f.sites:
        why.append(f"source {j['site']}")
    inr = j.get("inr_max")
    if inr is None and f.hide_undisclosed_salary:
        why.append("salary not listed")
    if inr is not None and f.min_salary_lpa and inr < f.min_salary_lpa * 100000:
        why.append(f"salary < {f.min_salary_lpa} LPA")
    if j.get("age") is not None and j["age"] > f.max_age_days:
        why.append(f"older than {f.max_age_days}d")
    hay = " ".join([j["company"], j["title"], j.get("location", "")]).lower()
    if f.query and not all(w in hay for w in f.query.lower().split()):
        why.append("search")
    if any(c.lower() == j["company"].lower() for c in f.exclude_companies):
        why.append("excluded company")
    if not j.get("active", True):
        why.append("closed")
    return (not why), why
