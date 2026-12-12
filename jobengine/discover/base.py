"""Site adapter interface shared by every source (spec §5)."""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from pydantic import BaseModel

if TYPE_CHECKING:  # Playwright is only needed by prefill/submit
    from playwright.sync_api import Page

Tier = Literal["ats", "aggregator", "account"]


class Query(BaseModel):
    titles: list[str]
    locations: list[str] = []
    exclude_keywords: list[str] = []
    max_pages: int = 3


class RawJob(BaseModel):
    site: str
    source_url: str
    apply_url: str | None = None
    external_id: str | None = None
    company: str
    title: str
    location: str | None = None
    description: str | None = None
    salary_text: str | None = None
    posted_at: dt.datetime | None = None
    expires_at: dt.datetime | None = None
    # Structured hints from the source: remote (bool), workplace (str), countries (list[str]),
    # salary (dict: min,max,currency,period), via_company_board (str "ats:slug").
    extra: dict = {}


class JobDetails(RawJob):
    is_active: bool = True


class PrefillResult(BaseModel):
    ok: bool
    screenshot: str | None = None
    flagged_questions: list[str] = []
    status: Literal["ready", "needs_input", "needs_human", "failed"]


class SubmitResult(BaseModel):
    ok: bool
    confirm_screenshot: str | None = None
    detail: str = ""


@runtime_checkable
class SiteAdapter(Protocol):
    name: str
    tier: Tier

    def discover(self, query: Query) -> list[RawJob]: ...
    def fetch_details(self, url: str) -> JobDetails: ...
    def prefill(self, page: Page, app) -> PrefillResult: ...  # never clicks final submit for account tier
    def submit(self, page: Page, app) -> SubmitResult: ...  # ats tier only; asserts status == approved
