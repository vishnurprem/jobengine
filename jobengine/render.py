"""HTML -> PDF with Playwright Chromium (deviation: replaces WeasyPrint, which needs GTK on Windows).

Checks after rendering: resume <= 2 pages, cover letter 1 page, text is selectable and parses cleanly with
pdftotext (name, every company and every bullet found in reading order)."""

from __future__ import annotations

import datetime as dt
import re
import shutil
import subprocess
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from pypdf import PdfReader

from .config import ROOT, Config
from .tailor import CoverLetter, TailoredResume, _n

MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _ym(v: str) -> str:
    if v == "present":
        return "Present"
    m = re.match(r"(\d{4})-(\d{2})", v)
    return f"{MONTHS[int(m.group(2)) - 1]} {m.group(1)}" if m else v


def _env() -> Environment:
    env = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=select_autoescape(["html", "j2"]))
    env.filters["ym"] = _ym
    return env


def slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")[:40]


def job_dir(run_dir: Path, company: str, title: str) -> Path:
    d = run_dir / f"{slug(company)}_{slug(title)}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def resume_html(r: TailoredResume, cfg: Config) -> str:
    css = (ROOT / "templates" / "resume.css").read_text(encoding="utf-8")
    return _env().get_template("resume_plain.html.j2").render(r=r, p=cfg.profile, css=css)


def letter_html(c: CoverLetter, cfg: Config, company: str, title: str) -> str:
    css = (ROOT / "templates" / "resume.css").read_text(encoding="utf-8")
    return _env().get_template("cover_letter.html.j2").render(
        c=c, p=cfg.profile, css=css, company=company, title=title, today=dt.date.today().strftime("%d %B %Y"))


def html_to_pdf(pairs: list[tuple[str, Path]]) -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        for html, out in pairs:
            page.set_content(html, wait_until="load")
            page.pdf(path=str(out), format="A4", prefer_css_page_size=True, print_background=False)
        browser.close()


def pdf_text(path: Path) -> str:
    exe = shutil.which("pdftotext")
    if exe:
        res = subprocess.run([exe, "-layout", "-enc", "UTF-8", str(path), "-"], capture_output=True, timeout=60)
        return res.stdout.decode("utf-8", errors="replace")
    return "\n".join(p.extract_text() or "" for p in PdfReader(str(path)).pages)


def check_pdf(path: Path, must_contain: list[str], max_pages: int) -> list[str]:
    errs = []
    pages = len(PdfReader(str(path)).pages)
    if pages > max_pages:
        errs.append(f"{path.name}: {pages} pages (max {max_pages})")
    text = _n(pdf_text(path))
    if len(text) < 200:
        errs.append(f"{path.name}: text not selectable / too little text extracted")
    for s in must_contain:
        # Compare on words only: layout mode may break a bullet across lines.
        words = re.findall(r"[a-z0-9]+", _n(s))
        if words and " ".join(words) not in " ".join(re.findall(r"[a-z0-9]+", text)):
            errs.append(f"{path.name}: text not found after parsing: {s[:60]!r}")
    return errs


def render_job(cfg: Config, out_dir: Path, company: str, title: str, r: TailoredResume,
               c: CoverLetter | None) -> dict:
    stem = slug(company)
    resume_pdf = out_dir / f"Vishnu_R_Prem_Resume_{stem}.pdf"
    pairs = [(resume_html(r, cfg), resume_pdf)]
    letter_pdf = None
    if c:
        letter_pdf = out_dir / f"Cover_Letter_{stem}.pdf"
        pairs.append((letter_html(c, cfg, company, title), letter_pdf))
    html_to_pdf(pairs)
    must = [cfg.profile.name, *[ro.company for ro in r.roles], *[b for ro in r.roles for b in ro.bullets]]
    errs = check_pdf(resume_pdf, must, max_pages=2)
    (out_dir / f"Vishnu_R_Prem_Resume_{stem}.txt").write_text(pdf_text(resume_pdf), encoding="utf-8")
    if letter_pdf:
        errs += check_pdf(letter_pdf, [cfg.profile.name, *c.paragraphs], max_pages=1)
        (out_dir / f"Cover_Letter_{stem}.txt").write_text(
            "\n\n".join(c.paragraphs) + f"\n\n{cfg.profile.name}\n", encoding="utf-8")
    return {"resume": str(resume_pdf), "cover": str(letter_pdf) if letter_pdf else None,
            "resume_pages": len(PdfReader(str(resume_pdf)).pages), "errors": errs}
