"""Tailored resume + cover letter: data models, the rules tailor, and the traceability guardrail (R1).

Content can come from three places: the deterministic rules tailor (selection + ordering only), a Claude Code
session (tailor import), or the API. Whatever the source, nothing renders unless verify_traceability() and
verify_cover_letter() pass. Failing content gets one more attempt; after that the job goes to needs_input."""

from __future__ import annotations

import re
import unicodedata

from pydantic import BaseModel, Field
from rapidfuzz import fuzz

from .config import Config, Profile

BULLET_MIN_RATIO = 85
BANNED = ["i am writing to express", "passionate", "rockstar", "ninja", "guru", "synergy", "dream job",
          "world-class team", "esteemed", "i believe i would be a great fit", "perfect fit"]


class TailoredRole(BaseModel):
    title: str
    company: str
    start: str
    end: str
    bullets: list[str] = Field(min_length=1, max_length=5)


class TailoredResume(BaseModel):
    headline: str
    summary: str = Field(description="Lead sentence tailored to the job, then profile summary sentences")
    roles: list[TailoredRole]
    skills: list[str]
    tools: list[str]


class CoverLetter(BaseModel):
    paragraphs: list[str] = Field(min_length=3, max_length=3)
    source_snippet: str = Field(description="Exact text from the job post that paragraph 1 cites")


class Tailoring(BaseModel):
    job_id: int
    resume: TailoredResume
    cover_letter: CoverLetter | None = None


# ---------------- normalisation helpers ----------------
def _n(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", s).strip().lower()


def _numbers(s: str) -> set[str]:
    """Numbers as written (5, 30, 10, 2025, 949...). '$5M' -> '5', '30%' -> '30', '10+' -> '10'."""
    return set(re.findall(r"\d+(?:\.\d+)?", s or ""))


def profile_text(p: Profile) -> str:
    parts = [p.name, p.email, p.phone, p.location, str(p.website), str(p.linkedin), p.summary, p.earlier_line,
             *p.headline_variants, *p.skills, *p.tools, *p.certifications, *p.education, *p.also, *p.proof_points]
    for e in p.experience:
        parts += [e.title, e.company, e.start, e.end, *e.bullets]
    return "\n".join(parts)


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]


def best_match(bullet: str, candidates: list[str]) -> tuple[str, float]:
    scored = [(c, fuzz.ratio(_n(bullet), _n(c))) for c in candidates]
    return max(scored, key=lambda x: x[1]) if scored else ("", 0.0)


# ---------------- guardrails ----------------
def verify_traceability(r: TailoredResume, cfg: Config) -> list[str]:
    """Return a list of problems; empty means the resume traces fully to profile.yaml."""
    p = cfg.profile
    errs: list[str] = []
    ptext = profile_text(p)
    pnums = _numbers(ptext)
    if r.headline not in p.headline_variants:
        errs.append(f"headline {r.headline!r} is not one of profile headline_variants")
    allowed_summary = _sentences(p.summary) + p.proof_points + [b for e in p.experience for b in e.bullets]
    for s in _sentences(r.summary):
        m, score = best_match(s, allowed_summary)
        if score < BULLET_MIN_RATIO:
            errs.append(f"summary sentence not traceable ({score:.0f} < {BULLET_MIN_RATIO}): {s!r}")
    by_key = {(e.title, e.company, e.start, e.end): e for e in p.experience}
    seen = set()
    for role in r.roles:
        key = (role.title, role.company, role.start, role.end)
        src = by_key.get(key)
        if src is None:
            errs.append(f"role title/company/dates do not match profile exactly: {key}")
            continue
        seen.add(key)
        for b in role.bullets:
            m, score = best_match(b, src.bullets)
            if score < BULLET_MIN_RATIO:
                errs.append(f"{role.company}: bullet not traceable ({score:.0f} < {BULLET_MIN_RATIO}): {b!r}")
    if not any(k == (p.experience[0].title, p.experience[0].company, p.experience[0].start, p.experience[0].end)
               for k in seen):
        errs.append("current role missing")
    for s in r.skills:
        if s not in p.skills:
            errs.append(f"skill not in profile: {s!r}")
    for t in r.tools:
        if t not in p.tools:
            errs.append(f"tool not in profile: {t!r}")
    out_text = " ".join([r.headline, r.summary, *[b for role in r.roles for b in role.bullets]])
    for num in _numbers(out_text) - pnums:
        errs.append(f"number {num} does not appear in profile.yaml")
    return errs


_SENT_START = re.compile(r"(?:^|[.!?]\s+|\n)([A-Z][\w'’-]*)")
_COMMON = {"I", "I'm", "I've", "I'd", "My", "The", "This", "That", "These", "Your", "You", "We", "It", "In", "At",
           "As", "On", "For", "With", "And", "But", "If", "When", "Most", "Both", "Since", "Dear", "Hiring", "Team",
           "Thank", "Thanks", "Regards", "Best", "Sincerely", "Kind", "Happy", "Would", "Could", "Let", "Here",
           "Across", "Before", "After", "Today", "There", "What", "Which", "Where", "How", "Why", "A", "An"}


def proper_nouns(text: str) -> set[str]:
    """Capitalised words that are not sentence-initial (approximates names, products, companies)."""
    starts = {m.group(1) for m in _SENT_START.finditer(text)}
    words = re.findall(r"\b[A-Z][A-Za-z0-9&.'’-]*[A-Za-z0-9]|\b[A-Z]\b", text)
    # A capitalised sentence opener that reads as an ordinary English word (Setting, Earlier, Recently) is not a
    # name; names at a sentence start (Google, Polaris) are still checked.
    return {w.rstrip(".") for w in words
            if w not in _COMMON and not (w in starts and re.fullmatch(r"[A-Z][a-z]+(ing|ed|ly|er|ure)", w))}


def verify_cover_letter(c: CoverLetter, cfg: Config, job_description: str, company: str, title: str) -> list[str]:
    errs: list[str] = []
    p = cfg.profile
    body = "\n\n".join(c.paragraphs)
    words = len(re.findall(r"\b[\w'’$%+.-]+\b", body))
    if not 150 <= words <= 220:
        errs.append(f"length {words} words (voice.md: 150-220)")
    low = _n(body)
    for b in BANNED:
        if b in low:
            errs.append(f"banned phrase: {b!r}")
    if not c.source_snippet or _n(c.source_snippet) not in _n(job_description):
        errs.append("source_snippet is not a verbatim quote from the job post")
    if "vishnurprem.com" not in low:
        errs.append("paragraph 3 must link vishnurprem.com")
    if not any(_n(pp)[:25] in low or best_match(s, p.proof_points)[1] >= 60
               for pp in p.proof_points for s in _sentences(c.paragraphs[1])):
        errs.append("paragraph 2 does not use a proof point")
    allowed = profile_text(p) + "\n" + (job_description or "") + "\n" + company + "\n" + title
    allowed_n = _n(allowed)
    for num in _numbers(body) - _numbers(allowed):
        errs.append(f"number {num} not in profile.yaml or the job post")
    for noun in proper_nouns(body):
        if _n(noun) not in allowed_n:
            errs.append(f"proper noun {noun!r} not in profile.yaml or the job post")
    av = p.availability
    if av.notice_period_status != "confirmed" and re.search(r"notice|immediately|available from", low):
        errs.append("mentions availability that is not confirmed")
    return errs


# ---------------- rules tailor (no model) ----------------
_TAGS = {
    "ai": r"\bai\b|llm|machine learning|generative|agent", "code": r"code|front-?end|engineer|prototyp",
    "system": r"design system|component|pattern", "lead": r"lead|mentor|manage|team|hire",
    "strategy": r"strategy|vision|roadmap", "b2b": r"b2b|enterprise|admin|saas|workflow",
    "consumer": r"consumer|b2c|social|mobile|app", "research": r"research|usability|user",
    "growth": r"growth|acquisition|retention|engagement", "handoff": r"handoff|engineering|ship",
}


def _rel(text: str, job: str) -> int:
    return sum(2 if re.search(rx, job, re.I) else 0 for rx in _TAGS.values() if re.search(rx, text, re.I))


def rules_tailor(job_id: int, job_title: str, job_desc: str, cfg: Config) -> Tailoring:
    """Deterministic: chooses headline, reorders and selects existing bullets/skills verbatim. Always traceable."""
    p = cfg.profile
    jt = (job_title or "").lower()
    job = f"{job_title}\n{job_desc}"
    if re.search(r"\bai\b", jt):
        headline = "AI Product Designer"
    elif re.search(r"lead|head|principal|staff|director|founding", jt):
        headline = "Lead Product Designer"
    else:
        headline = "Senior Product Designer"
    headline = headline if headline in p.headline_variants else p.headline_variants[0]
    sents = _sentences(p.summary)
    lead = max(sents[1:], key=lambda s: _rel(s, job)) if len(sents) > 1 else sents[0]
    summary = " ".join([sents[0], lead] + [s for s in sents[1:] if s != lead])
    roles = []
    for i, e in enumerate(p.experience):
        n = 5 if i < 2 else 3
        ranked = sorted(e.bullets, key=lambda b: -_rel(b, job))
        roles.append(TailoredRole(title=e.title, company=e.company, start=e.start, end=e.end, bullets=ranked[:n]))
    skills = sorted(p.skills, key=lambda s: -_rel(s, job))
    tools = sorted(p.tools, key=lambda s: -_rel(s, job))
    return Tailoring(job_id=job_id, resume=TailoredResume(headline=headline, summary=summary, roles=roles,
                                                          skills=skills, tools=tools))
