"""Free, deterministic job matcher (no API). Reads the job description against a skill taxonomy whose
'candidate has it' side is derived from profile.yaml text, so it never credits skills the profile lacks.

Produces the same ScoreResult as the LLM scorer: six rubric parts with one-line reasons, eligibility,
gaps, portfolio picks and a why-match built only from profile proof points."""

from __future__ import annotations

import re

from .config import Config
from .score import ScoreResult

# skill -> regex. "candidate has it" is decided by matching the same regex against profile.yaml.
SKILLS: dict[str, str] = {
    "product strategy": r"product (and ux )?strategy|ux strategy|product vision|design strategy",
    "design systems": r"design systems?|component librar|pattern librar",
    "interaction design": r"interaction (design|patterns)|micro-?interactions",
    "information architecture": r"information architecture|\bIA\b",
    "user research": r"user research|usability (testing|studies)|customer research|research synthesis",
    "accessibility": r"accessib|wcag|a11y|inclusive design",
    "prototyping": r"prototyp",
    "coded prototypes": r"coded prototypes?|prototypes? (in|as|with) (working )?code|working code|"
                        r"front-?end handoff|ship(ping)? code",
    "ai products": r"\bai\b|artificial intelligence|machine learning|\bllms?\b|generative|gen ?ai|agentic|"
                   r"\bagents?\b|copilot",
    "ai-assisted development": r"ai-assisted|ai assisted|cursor|copilot|claude code|v0|lovable|bolt",
    "figma": r"figma",
    "leadership": r"lead(ing)? (a |the )?(design )?team|manag(e|ing) (a team of )?designers|mentor|"
                  r"design leadership|people management|hiring designers|built .{0,30}team",
    "end-to-end ownership": r"end[- ]to[- ]end|0 ?(to|->|→) ?1|zero to one|from concept to launch|own(ing)? the",
    "mobile": r"\bios\b|android|mobile app|native app",
    "web": r"\bweb\b|saas|web app",
    "b2b": r"\bb2b\b|enterprise|saas|admin|dashboards?",
    "consumer": r"\bb2c\b|consumer|social|creator",
    "audio/media": r"audio|podcast|music|media|streaming|video",
    "cross-functional": r"cross-?functional|partner(ing)? with (leadership|product|engineering)|"
                        r"work(ing)? closely with",
    "agile": r"agile|lean ux|scrum",
    "growth": r"growth|acquisition|retention|engagement|conversion|experimentation|a/b",
    # Skills the profile does not mention: matched in jobs to report gaps, never credited.
    "front-end code (React/HTML/CSS)": r"\breact\b|html|css|javascript|typescript|tailwind|swiftui",
    "motion design": r"motion design|animation|after effects|\brive\b|lottie",
    "data visualisation": r"data visuali[sz]ation|dataviz|charts",
    "quantitative analysis": r"\bsql\b|quantitative|analytics tools|amplitude|mixpanel|looker",
    "3D / spatial": r"\b3d\b|spatial|unreal|unity|ar/vr|\bxr\b",
    "Framer / Webflow": r"framer|webflow",
    "content design / UX writing": r"ux writing|content design",
    "service design": r"service design|journey mapping|blueprint",
}
AI_CODE = ["ai products", "ai-assisted development", "coded prototypes", "prototyping",
           "front-end code (React/HTML/CSS)"]
LANG_REQ = re.compile(r"(fluent|fluency|native|proficien\w*|business[- ]level)\s+(in\s+)?(german|french|spanish|"
                      r"portuguese|dutch|arabic|japanese|mandarin|chinese|korean|italian|swedish|polish|hebrew|"
                      r"turkish)|(german|french|spanish|portuguese|dutch|arabic|japanese|mandarin|korean|italian|"
                      r"swedish|polish|hebrew|turkish)\s+(is\s+)?(required|mandatory|essential|speaker)", re.I)
WORK_AUTH = re.compile(r"(must|need to|required to) (be|have) (legally )?(authori[sz]ed|eligible|permitted) to work "
                       r"in (the )?(us|u\.s\.|united states|uk|united kingdom|eu|canada|australia)|"
                       r"(unable|not able|cannot|can't|do not|does not|will not|won't) (to )?(offer |provide )?"
                       r"(visa )?sponsor|no (visa )?sponsorship|us citizens? only|security clearance|"
                       r"sponsorship\s*:?\s*(is\s+)?(not available|unavailable|none)|"
                       r"remote (with)?in the (us|u\.s\.|united states)|(us|u\.s\.)[- ]based (only|candidates)|"
                       r"relocation (assistance )?will not be provided|"
                       r"must (currently )?(reside|live|be based|be located) in (the )?(us|u\.s\.|united states|"
                       r"uk|united kingdom|europe|eu|canada|australia|[a-z]+ timezone)", re.I)
DEGREE = re.compile(r"(master'?s|ms|m\.s\.|phd|ph\.d\.?)\s+(degree\s+)?(is\s+)?(required|in (hci|design|human))",
                    re.I)
YEARS = re.compile(r"(\d{1,2})\s*\+?\s*(?:-|to|–)?\s*(\d{1,2})?\s*\+?\s*years", re.I)
MUST_HEAD = re.compile(r"(requirements|qualifications|what you('ll)? (need|bring)|you (have|bring|are)|"
                       r"who you are|must[- ]haves?|about you|what we('re)? look(ing)? for|minimum|basic)", re.I)
NICE_HEAD = re.compile(r"(nice[- ]to[- ]have|bonus|preferred|pluses|plus if|extra credit|ideally)", re.I)
FUNDED = re.compile(r"series [a-e]\b|seed[- ]funded|venture[- ]backed|backed by|raised \$|y ?combinator|\byc\b|"
                    r"unicorn|well[- ]funded|sequoia|a16z|andreessen|accel|index ventures|lightspeed|tiger global",
                    re.I)
SERVICES = re.compile(r"\b(agency|consultancy|consulting firm|digital studio|services company|for our clients|"
                      r"client projects|outsourc\w+|staff augmentation)\b", re.I)


def _profile_text(cfg: Config) -> str:
    p = cfg.profile
    parts = [p.summary, *p.skills, *p.tools, *p.certifications, *p.proof_points]
    for e in p.experience:
        parts += [e.title, *e.bullets]
    return "\n".join(parts)


def _split_sections(desc: str) -> tuple[str, str]:
    """Return (must_have_text, nice_to_have_text). Falls back to the whole description."""
    lines = desc.splitlines()
    must, nice, mode = [], [], None
    for ln in lines:
        s = ln.strip()
        if len(s) < 60 and MUST_HEAD.search(s):
            mode = "must"
            continue
        if len(s) < 60 and NICE_HEAD.search(s):
            mode = "nice"
            continue
        if len(s) < 50 and s.endswith(":") and mode:
            mode = None
        if mode == "must":
            must.append(s)
        elif mode == "nice":
            nice.append(s)
    return ("\n".join(must) or desc), "\n".join(nice)


class RulesScorer:
    model = "rules-v2"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        prof = _profile_text(cfg)
        self.has = {k for k, rx in SKILLS.items() if re.search(rx, prof, re.I)}

    def score(self, job, loc_bucket: str | None, salary_line: str, annual_inr_max: float | None = None,
              primary: bool = True, company_categories: list[str] | None = None) -> ScoreResult:
        w = self.cfg.targeting.rubric
        title = job.title or ""
        desc = job.description or ""
        low = desc.lower()
        must_txt, nice_txt = _split_sections(desc)
        issues: list[str] = []

        # ---- seniority ----
        tl = title.lower()
        years = [int(b or a) for a, b in YEARS.findall(must_txt) if 0 < int(b or a) < 30]
        req_years = max(years) if years else None
        if re.search(r"\b(head|director|vp|principal|staff|lead|founding)\b", tl):
            sen, sr = w.seniority, "lead / staff / principal / head-level title"
        elif re.search(r"\b(senior|sr)\b", tl) or re.search(r"manager", tl):
            sen, sr = round(w.seniority * 0.72), "senior-level title"
        elif re.search(r"design engineer|ux engineer|technologist", tl):
            sen, sr = round(w.seniority * 0.6), "design-engineering hybrid, level not in title"
        elif req_years and req_years >= 7:
            sen, sr = round(w.seniority * 0.6), f"title unlevelled but asks {req_years}+ years"
        else:
            sen, sr = round(w.seniority * 0.25), "seniority not stated; may be mid-level"
        if req_years and req_years > 14:
            sen, sr = max(0, sen - 8), sr + f"; asks {req_years}+ years (profile: 10+)"
        elif req_years:
            sr += f"; asks {req_years}+ years (profile: 10+)"
        if re.search(r"\b(junior|associate|entry)\b", tl):
            sen, sr = 0, "junior/associate level"

        # ---- skills (must-haves first) ----
        wanted = [k for k, rx in SKILLS.items() if re.search(rx, must_txt, re.I)]
        covered = [k for k in wanted if k in self.has]
        missing = [k for k in wanted if k not in self.has]
        if wanted:
            ratio = len(covered) / len(wanted)
            sk = round(w.skills * min(1.0, ratio * 1.1))
            skr = f"covers {len(covered)}/{len(wanted)} requested areas: {', '.join(covered[:6]) or 'none'}"
        else:
            sk, skr = round(w.skills * 0.5), "requirements not stated clearly"
        nice_missing = [k for k, rx in SKILLS.items() if re.search(rx, nice_txt, re.I) and k not in self.has]

        # ---- AI, coding, prototyping ----
        ai_hits = [k for k in AI_CODE if re.search(SKILLS[k], desc, re.I)]
        title_ai = bool(re.search(r"\bai\b|design engineer|ux engineer|technologist|prototyp|generative|agentic",
                                  tl))
        ai = min(w.ai_code, round(w.ai_code * (len(ai_hits) / 3)) + (3 if title_ai else 0))
        air = f"mentions {', '.join(ai_hits)}" if ai_hits else "no AI / code / prototyping emphasis"

        # ---- compensation ----
        comp = self.cfg.targeting.compensation
        cats = set(company_categories or [])
        b = loc_bucket or "unknown"
        if annual_inr_max is not None:
            if annual_inr_max >= comp.international_remote_inr_per_year.min:
                cp, cr = w.compensation, f"listed base ≈ ₹{annual_inr_max / 1e5:.0f}L/yr, above international target"
            elif annual_inr_max >= comp.preferred_inr_per_year:
                cp, cr = round(w.compensation * 0.85), f"listed base ≈ ₹{annual_inr_max / 1e5:.0f}L/yr, meets preferred"
            elif annual_inr_max >= comp.floor_inr_per_year:
                cp, cr = round(w.compensation * 0.6), f"listed base ≈ ₹{annual_inr_max / 1e5:.0f}L/yr, above minimum"
            else:
                cp, cr = 0, f"listed base ≈ ₹{annual_inr_max / 1e5:.0f}L/yr, below minimum"
        else:
            # No number invented: a band from region and company type only.
            if b in ("remote_worldwide", "remote_apac") or b.startswith("restricted"):
                cp, band = round(w.compensation * 0.65), "international remote / overseas pay band likely"
            elif b == "uae":
                cp, band = round(w.compensation * 0.6), "Dubai pay band"
            elif cats & {"ai_native", "established", "fintech"} or FUNDED.search(desc):
                cp, band = round(w.compensation * 0.55), "well-funded / established company in India"
            else:
                cp, band = round(w.compensation * 0.4), "unknown company pay band"
            cr = f"not listed — estimate only from {band}"
        if re.search(r"\b(equity|stock options?|esops?|rsus?)\b", low):
            cr += "; equity mentioned"

        # ---- location / eligibility ----
        from .normalize import offers_support

        auth = WORK_AUTH.search(desc)
        if auth and not offers_support(desc):
            issues.append(f"work authorisation: \"{auth.group(0)[:80]}\"")
        lang = LANG_REQ.search(desc)
        if lang:
            issues.append(f"language: \"{lang.group(0)[:60]}\"")
        deg = DEGREE.search(must_txt)
        if deg:
            issues.append(f"degree: \"{deg.group(0)[:60]}\" (profile: B.Tech)")
        if b in ("india", "uae", "remote_worldwide", "remote_india", "remote_apac"):
            lp, lr = w.location, {"india": "India", "uae": "Dubai / UAE", "remote_worldwide": "remote, worldwide",
                                  "remote_india": "remote, open to India", "remote_apac": "remote, APAC"}[b]
        elif b in ("remote_unspecified", "unknown"):
            lp, lr = round(w.location * 0.5), "remote region not stated — check before applying"
        elif primary:
            lp, lr = round(w.location * 0.5), f"{b.split(':')[-1].replace('_', ' ')} with relocation/sponsorship"
        else:
            lp, lr = 0, f"{b.split(':')[-1].replace('_', ' ')}, no sponsorship mentioned"
        tz = re.search(r"(overlap|available|work) (with|during|in) (pst|est|cet|us|european|eastern|pacific)"
                       r"[a-z ]{0,20}(hours|time ?zones?)", low)
        if tz and lp == w.location:
            lp, lr = lp - 3, lr + f"; needs {tz.group(3).upper()} hours overlap"
        if any(i.startswith("work authorisation") for i in issues):
            lp = 0

        # ---- company ----
        if SERVICES.search(desc[:2500]) and not cats & {"ai_native", "established", "fintech", "saas_b2b"}:
            co, cor = round(w.company * 0.5), "services / agency work"
        elif cats & {"ai_native", "funded_startup", "established", "fintech", "saas_b2b", "consumer"}:
            co, cor = w.company, ", ".join(sorted(cats))
        elif FUNDED.search(desc):
            co, cor = w.company, "funded startup (from the post)"
        else:
            co, cor = round(w.company * 0.6), "company stage unknown"

        eligible = primary and not issues
        total = sen + sk + cp + lp + ai + co
        return ScoreResult(
            total=total, seniority=sen, skills=sk, compensation=cp, location=lp, ai_code=ai, company=co,
            eligible=eligible,
            reasons={"seniority": sr, "skills": skr, "compensation": cr, "location": lr, "ai_code": air,
                     "company": cor, "why_match": self._why(covered, ai_hits, desc, tl),
                     "salary_note": salary_line, **({"eligibility": "; ".join(issues)} if issues else {})},
            gaps=[f"requested: {m}" for m in missing] + [f"nice-to-have: {m}" for m in nice_missing[:4]] +
                 [f"eligibility: {i}" for i in issues],
            portfolio=self._portfolio(desc + " " + title),
            model=self.model)

    def _why(self, covered: list[str], ai_hits: list[str], desc: str, title: str) -> str:
        """Two sentences, assembled only from proof_points in profile.yaml."""
        pp = self.cfg.profile.proof_points
        picks: list[str] = []

        def add(i: int) -> None:
            if pp[i] not in picks:
                picks.append(pp[i])

        low = desc.lower()
        if ai_hits and any(h.startswith("ai") for h in ai_hits):
            add(0)                                # Polaris
        if "coded prototypes" in covered or re.search(r"prototyp|code|front-?end|engineer", low + title):
            add(1)                                # working-code prototypes
        if re.search(r"consumer|social|audio|creator|mobile", low):
            add(4)                                # SpeedRadio end to end
        if "leadership" in covered or re.search(r"\b(lead|head|director|manager)\b", title):
            add(3)                                # built a design team
        if re.search(r"admin|internal tool|b2b|enterprise|dashboard", low):
            add(2)                                # BAM admin panel
        if not picks:
            add(0)
        lead = f"Matches on {', '.join(covered[:4])}." if covered else "Partial match on the stated requirements."
        return f"{lead} Evidence: {' | '.join(picks[:2])}."

    def _portfolio(self, text: str) -> list[str]:
        low = text.lower()
        tag_rx = {"ai": r"\bai\b|machine learning|llm|generative|agentic", "b2b": r"b2b|enterprise|saas",
                  "saas": r"saas", "hiring": r"hiring|recruit|talent|hr\b|hris", "consumer": r"consumer|b2c",
                  "social": r"social|community|creator", "audio": r"audio|podcast|music|voice",
                  "mobile": r"\bios\b|android|mobile", "coded-prototypes": r"prototyp|code|front-?end",
                  "admin": r"admin|internal tool|dashboard|back-?office", "design-system": r"design system",
                  "3d": r"\b3d\b|spatial|unreal|digital twin", "learning": r"learning|education|edtech",
                  "ai-assisted-development": r"ai-assisted|cursor|copilot", "shipped": r"ship"}
        hit = {t for t, rx in tag_rx.items() if re.search(rx, low)}
        ranked = sorted(self.cfg.profile.portfolio_projects, key=lambda p: -len(hit & set(p.tags)))
        return [p.name for p in ranked if hit & set(p.tags)][:3]
