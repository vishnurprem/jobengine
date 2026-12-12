"""Persistent, visible browser profile (R3). You sign in yourself; JobEngine never types or stores
passwords, OTPs or 2FA codes, and uses no stealth/fingerprint tricks (R4)."""

from __future__ import annotations

from .config import BROWSER_PROFILE_DIR

LOGIN_URLS = {
    "linkedin": "https://www.linkedin.com/login", "naukri": "https://www.naukri.com/nlogin/login",
    "instahyre": "https://www.instahyre.com/login/", "bayt": "https://www.bayt.com/en/login/",
    "wellfound": "https://wellfound.com/login", "weekday": "https://www.weekday.works/",
    "wttj": "https://www.welcometothejungle.com/en/signin", "yc": "https://www.workatastartup.com/",
}


def open_for_login(site: str) -> None:
    from playwright.sync_api import sync_playwright

    url = LOGIN_URLS.get(site.lower(), site if site.startswith("http") else None)
    if not url:
        raise ValueError(f"unknown site {site!r}; known: {', '.join(LOGIN_URLS)} or pass a full URL")
    BROWSER_PROFILE_DIR.mkdir(exist_ok=True)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(BROWSER_PROFILE_DIR), headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(url)
        print("Sign in yourself in the browser window, then close the window to finish.")
        try:
            page.wait_for_event("close", timeout=0)
        except Exception:
            pass
        ctx.close()
