"""Small text helpers: HTML to text, title relevance."""

from __future__ import annotations

import html
import re

_TAG = re.compile(r"<[^>]+>")
_BLOCK = re.compile(r"</?(p|div|li|ul|ol|h[1-6]|br|tr)[^>]*>", re.I)


def html_to_text(s: str | None) -> str:
    if not s:
        return ""
    s = html.unescape(s)  # Greenhouse double-escapes
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    s = _BLOCK.sub("\n", s)
    s = _TAG.sub(" ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def norm(s: str | None) -> str:
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9+ ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


# A title is "design-relevant" if it names product/UX design or a design-engineering hybrid.
_DESIGN = re.compile(
    r"\b(product design|product designer|ux|user experience|interaction design|design lead|"
    r"head of design|design director|director of (product )?design|designer|design engineer|"
    r"design technologist|creative technologist|ux engineer|prototyp)",
    re.I,
)
_SENIOR = re.compile(r"\b(senior|sr|lead|staff|principal|head|director|founding|manager|vp)\b", re.I)
_HYBRID = re.compile(
    r"\b(design engineer|ux engineer|design technologist|creative technologist|ai product designer|"
    r"prototyp\w*|agentic|generative ai)", re.I
)


def title_relevance(title: str, exclude_keywords: list[str]) -> tuple[bool, str]:
    """Cheap pre-filter. Returns (keep, reason)."""
    t = title or ""
    low = t.lower()
    for kw in exclude_keywords:
        if re.search(rf"\b{re.escape(kw.lower())}\b", low):
            return False, f"title_excluded:{kw}"
    if not _DESIGN.search(t):
        return False, "title_not_design"
    if re.search(r"\b(software|backend|data|ml|machine learning|qa|test|devops|sre|platform|"
                 r"site reliability)\b.{0,25}\b(engineer|developer)\b|\bdeveloper\b|\bresearcher\b|"
                 r"\bresearch\b|\bwriter\b|\bcopywriter\b|\banalyst\b|\bproduct manager\b|\brecruit", low) \
            and not re.search(r"design engineer|ux engineer|design technologist|creative technologist", low):
        return False, "title_not_design_role"
    if re.search(r"\b(graphic|brand|visual|motion|communication|marketing|interior|fashion|instructional|"
                 r"learning|curriculum|game|level|sound|hardware|industrial|mechanical|electrical|civil|chip|"
                 r"asic|physical|packaging|content|sprinkler|fire|hvac|cad|architectural|landscape|jewel\w*|"
                 r"textile|print|data center|structural|piping|lighting|circuit|pcb|rtl|analog|silicon|"
                 r"verification|solution|solutions|network|database|systems|policy|technical|apparel|"
                 r"footwear|garment|sportswear|knitwear|store|retail|event|exhibition|kitchen|"
                 r"floral)\b.{0,15}design", low) or re.search(r"(sportswear|apparel|footwear|garment)", low):
        return False, "title_other_design_discipline"
    if re.search(r"\b0\s*[-–]\s*[123]\s*years?\b|\bdesigner i\b(?!i)|\bentry[- ]level\b", low):
        return False, "title_junior"
    if _SENIOR.search(t) or _HYBRID.search(t):
        return True, "ok"
    return True, "seniority_unstated"  # e.g. plain "Product Designer": kept, scored on description
