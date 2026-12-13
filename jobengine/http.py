"""Polite HTTP client for public APIs and feeds.

- Generic user agent (no personal details sent to third parties).
- Pause between requests to the same host (R5 pacing).
- Never used for logged-in pages; never tries to get around 401/403/429 or CAPTCHAs.
"""

from __future__ import annotations

import random
import time
from urllib.parse import urlparse

import httpx

USER_AGENT = "JobEngine/0.1 (personal job-search tool; low volume)"


class Blocked(RuntimeError):
    """The site refused us (403/429/CAPTCHA). We stop for that host; we never work around it."""


class PoliteClient:
    def __init__(self, pause_s: tuple[float, float] = (1.0, 3.0), timeout: float = 30.0,
                 user_agent: str = USER_AGENT):
        self.pause_s = pause_s
        self._last: dict[str, float] = {}
        self._blocked: set[str] = set()
        self.client = httpx.Client(
            timeout=timeout, follow_redirects=True,
            headers={"User-Agent": user_agent, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
        )

    def _wait(self, host: str) -> None:
        last = self._last.get(host)
        if last is not None:
            gap = random.uniform(*self.pause_s)
            remaining = gap - (time.monotonic() - last)
            if remaining > 0:
                time.sleep(remaining)
        self._last[host] = time.monotonic()

    def request(self, method: str, url: str, **kw) -> httpx.Response:
        host = urlparse(url).netloc
        if host in self._blocked:
            raise Blocked(f"{host} refused earlier requests in this run; skipping")
        self._wait(host)
        r = self.client.request(method, url, **kw)
        if r.status_code in (403, 429) or _looks_like_challenge(r):
            self._blocked.add(host)
            raise Blocked(f"{host} returned {r.status_code} (access refused / rate limited); not retrying")
        return r

    def get(self, url: str, **kw) -> httpx.Response:
        return self.request("GET", url, **kw)

    def get_json(self, url: str, **kw):
        r = self.get(url, **kw)
        r.raise_for_status()
        return r.json()

    def close(self) -> None:
        self.client.close()


def _looks_like_challenge(r: httpx.Response) -> bool:
    if "html" not in r.headers.get("content-type", ""):
        return False
    head = r.text[:4000].lower()
    return any(s in head for s in ("captcha", "verify you are human", "cf-challenge", "are you a robot"))
