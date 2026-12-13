"""Load and validate the YAML config files with pydantic."""

from __future__ import annotations

import datetime as dt
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"
RUNS_DIR = ROOT / "runs"
BROWSER_PROFILE_DIR = ROOT / ".browser-profile"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------- profile.yaml ----------
class Experience(_Strict):
    title: str
    company: str
    start: str
    end: str
    bullets: list[str] = Field(min_length=1)

    @field_validator("start", "end", mode="before")
    @classmethod
    def _as_str(cls, v):  # YAML may parse 2025-10 as str already; keep as text
        return str(v)


class Confirmations(_Strict):
    email_confirmed: bool = False
    notice_period_confirmed: bool = False


class Availability(_Strict):
    earliest_start_date: dt.date | None = None
    earliest_start_date_status: Literal["confirmed", "provisional"] = "provisional"
    notice_period: str | None = None
    notice_period_status: Literal["confirmed", "pending_confirmation"] = "pending_confirmation"


class PortfolioProject(_Strict):
    name: str
    company: str
    tags: list[str] = []


class Profile(_Strict):
    name: str
    email: str
    phone: str
    location: str
    website: HttpUrl
    linkedin: HttpUrl
    confirmations: Confirmations = Confirmations()
    availability: Availability = Availability()
    headline_variants: list[str] = Field(min_length=1)
    summary: str
    experience: list[Experience] = Field(min_length=1)
    earlier_line: str = ""
    skills: list[str]
    tools: list[str]
    certifications: list[str] = []
    education: list[str] = []
    also: list[str] = []
    proof_points: list[str] = Field(min_length=1)
    portfolio_projects: list[PortfolioProject] = []

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        if "@" not in v or "." not in v.split("@")[-1]:
            raise ValueError("email looks invalid")
        return v

    @model_validator(mode="after")
    def _portfolio_companies_exist(self):
        companies = {e.company for e in self.experience}
        for p in self.portfolio_projects:
            if p.company not in companies:
                raise ValueError(f"portfolio project {p.name!r} names unknown company {p.company!r}")
        return self


# ---------- targeting.yaml ----------
class Rubric(_Strict):
    seniority: int
    skills: int
    compensation: int
    location: int
    ai_code: int
    company: int

    @model_validator(mode="after")
    def _sum_100(self):
        total = sum(self.model_dump().values())
        if total != 100:
            raise ValueError(f"rubric weights must sum to 100, got {total}")
        return self


class Range(_Strict):
    min: float
    max: float


class Compensation(_Strict):
    current_inr_per_year: int
    floor_inr_per_year: int
    preferred_inr_per_year: int
    international_remote_inr_per_year: Range
    dubai_aed_per_month: Range
    fx_to_inr: dict[str, float]
    unlisted_salary: Literal["keep_and_flag"] = "keep_and_flag"


class StaffingAgencies(_Strict):
    allow_only_if_client_named: bool = True
    tag: str = "agency"
    block_if_client_already_applied: bool = True


class Locations(_Strict):
    primary: list[str]
    restricted_buckets: list[str]


class Freshness(_Strict):
    max_age_days: int = 30
    prefer_recent_days: int = 7


class Pacing(_Strict):
    account_action_pause_s: tuple[int, int] = (20, 60)
    between_applications_s: tuple[int, int] = (120, 300)
    max_result_pages_per_search: int = Field(3, le=3)  # R5 hard cap
    public_api_pause_s: tuple[float, float] = (1, 3)


Tier = Literal["ats", "aggregator", "account"]
Method = Literal["public_ats_api", "public_api", "public_feed", "public_page", "import"]


class Site(_Strict):
    name: str
    tier: Tier
    method: Method
    url: HttpUrl | None = None
    enabled: bool = True

    @model_validator(mode="after")
    def _account_never_crawled_logged_in(self):
        # Decision 3: account sites are import-only or permitted public pages; never logged-in crawling.
        if self.tier == "account" and self.method not in ("import", "public_page", "public_api"):
            raise ValueError(f"{self.name}: account-tier sites may not use method {self.method}")
        return self


class PublicLinkedIn(_Strict):
    """LinkedIn's public, signed-out job search (no account used). Slow on purpose: LinkedIn rate-limits."""
    enabled: bool = True
    keywords: list[str] = []
    locations: list[str] = ["India"]          # "Worldwide" = remote jobs anywhere
    posted_within_days: int = Field(7, ge=1, le=30)
    max_new_jobs_per_run: int = Field(30, ge=1, le=60)
    pause_s: tuple[float, float] = (12, 25)


class ChromeSearch(_Strict):
    site: Literal["linkedin", "indeed", "naukri"]
    url: HttpUrl


class Boards(_Strict):
    """LinkedIn / Indeed / Naukri. Public pages are read signed-out; chrome_searches are read by Claude in your
    own signed-in Chrome at human pace (owner's choice, 2026-12-13)."""
    public_linkedin: PublicLinkedIn = PublicLinkedIn()
    chrome_searches: list[ChromeSearch] = []
    chrome_pages_per_search: int = Field(2, ge=1, le=3)
    chrome_max_new_jobs_per_run: int = Field(25, ge=1, le=60)
    # Applications submitted inside a board (Easy Apply, Naukri Apply, Indeed Apply) per 24 h.
    apply_caps: dict[str, int] = {"linkedin": 10, "naukri": 10, "indeed": 10}


class Agent(_Strict):
    """Claude Code (your subscription) applies in your Chrome through Claude in Chrome."""
    claude_path: str | None = None            # leave empty to find `claude` automatically
    pause_between_applications_s: tuple[int, int] = (45, 90)
    # A form that needs you (CAPTCHA, sign-in, an answer) stays open in Claude's window; Claude waits this long
    # for you to finish it, then submits or records it as applied. The tab is never closed.
    hold_minutes: int = Field(20, ge=1, le=120)
    # Token budget (owner, 2026-12-13: ≤10% of the old usage). Forms on supported ATS are filled by code; only
    # leftover questions go to Claude as text (answer_model). Other sites: one short Claude-in-Chrome run per job.
    answer_model: str = "haiku"
    apply_model: str = "sonnet"
    max_turns_per_job: int = Field(35, ge=5, le=80)


class Targeting(_Strict):
    model: str = "claude-sonnet-5-5"
    scorer: Literal["rules", "llm"] = "rules"   # rules = free matcher; llm = Anthropic API (needs credit)
    roles_primary: list[str]
    roles_secondary: list[str]
    title_exclude_keywords: list[str] = []
    locations: Locations
    compensation: Compensation
    exclude_companies: list[str] = []
    staffing_agencies: StaffingAgencies = StaffingAgencies()
    services_firms: Literal["allow_if_salary_ok", "exclude"] = "allow_if_salary_ok"
    rubric: Rubric
    min_fit_score: int = Field(70, ge=0, le=100)
    freshness: Freshness = Freshness()
    max_per_site_per_day: int = Field(10, ge=1, le=10)  # R5 hard cap
    pacing: Pacing = Pacing()
    sites: list[Site]
    boards: Boards = Boards()
    agent: Agent = Agent()
    # "Find new jobs" runs by itself at these local times while the dashboard (JobEngine.cmd) is open.
    # Speed matters: most jobs get 100+ applicants within 12 h. Code only — no AI tokens.
    discover_times: list[str] = ["07:00", "13:00", "19:00"]


# ---------- form_answers.yaml ----------
class FormAnswers(BaseModel):
    """Open schema: any key is allowed; None means 'unknown — leave blank and flag' (R6)."""

    model_config = ConfigDict(extra="allow")
    current_location: str
    portfolio_url: HttpUrl
    linkedin_url: HttpUrl
    earliest_start_date: dt.date | None = None
    notice_period: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _no_email_duplicate(cls, data):
        if isinstance(data, dict) and "email" in data:
            raise ValueError("email belongs in profile.yaml only (single source)")
        return data


# ---------- companies.yaml ----------
ATS = Literal["greenhouse", "lever", "ashby", "workable", "smartrecruiters", "workday"]


class Company(_Strict):
    name: str
    ats: ATS
    slug: str
    categories: list[str] = []
    regions: list[str] = []
    enabled: bool = True
    # Workday needs host + site, e.g. host: acme.wd5.myworkdayjobs.com, site: External
    host: str | None = None
    site: str | None = None
    verify_note: str | None = None
    verified_on: dt.date | None = None


class Companies(_Strict):
    companies: list[Company]

    @model_validator(mode="after")
    def _unique(self):
        seen = set()
        for c in self.companies:
            key = (c.ats, c.slug.lower())
            if key in seen:
                raise ValueError(f"duplicate company board {key}")
            seen.add(key)
        return self


class Config(BaseModel):
    profile: Profile
    targeting: Targeting
    form_answers: FormAnswers
    companies: Companies
    voice: str


def _load_yaml(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_config(config_dir: Path = CONFIG_DIR) -> Config:
    return Config(
        profile=Profile.model_validate(_load_yaml(config_dir / "profile.yaml")),
        targeting=Targeting.model_validate(_load_yaml(config_dir / "targeting.yaml")),
        form_answers=FormAnswers.model_validate(_load_yaml(config_dir / "form_answers.yaml")),
        companies=Companies.model_validate(_load_yaml(config_dir / "companies.yaml")),
        voice=(config_dir / "voice.md").read_text(encoding="utf-8"),
    )


@lru_cache(maxsize=1)
def get_config() -> Config:
    return load_config()
