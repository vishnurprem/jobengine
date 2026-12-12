"""Normalise raw jobs: salary (base vs bonus vs equity), location bucket, agency + client."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# ---------------- salary ----------------
_CUR = {
    "₹": "INR", "inr": "INR", "rs": "INR", "rs.": "INR", "$": "USD", "usd": "USD", "us$": "USD",
    "aed": "AED", "dhs": "AED", "€": "EUR", "eur": "EUR", "£": "GBP", "gbp": "GBP", "sgd": "SGD", "s$": "SGD",
}
_NUM = r"(\d{1,3}(?:[,\s]\d{2,3})+|\d+(?:\.\d+)?)\s*(k|K|m|M|l|L|lakh|lakhs|lac|lacs|lpa|LPA|cr|crore|crores)?"


@dataclass
class Salary:
    min: float | None = None
    max: float | None = None
    currency: str | None = None
    period: str | None = None  # year | month | hour

    @property
    def known(self) -> bool:
        return self.min is not None or self.max is not None


def _to_number(num: str, unit: str | None) -> float:
    v = float(re.sub(r"[,\s]", "", num))
    u = (unit or "").lower()
    if u == "k":
        v *= 1_000
    elif u == "m":
        v *= 1_000_000
    elif u in ("l", "lakh", "lakhs", "lac", "lacs", "lpa"):
        v *= 100_000
    elif u in ("cr", "crore", "crores"):
        v *= 10_000_000
    return v


_MAX_ANNUAL = {"INR": 5e7, "USD": 1.2e6, "EUR": 1e6, "GBP": 1e6, "AED": 4e6, "SGD": 1.5e6}


def _plausible(cur: str, value: float) -> bool:
    """Reject numbers no designer salary reaches (funding rounds, revenue)."""
    return value <= _MAX_ANNUAL.get(cur, 5e7)


def parse_salary(text: str | None) -> Salary:
    """Parse the first base-salary range in free text. Bonus/equity lines are ignored here."""
    if not text:
        return Salary()
    t = text.replace("–", "-").replace("—", "-").replace(" ", " ")
    rx = re.compile(
        r"(₹|rs\.?|inr|us\$|\$|usd|aed|dhs|€|eur|£|gbp|sgd|s\$)\s*" + _NUM +
        r"(?:\s*(?:-|to)\s*(?:₹|rs\.?|inr|us\$|\$|usd|aed|dhs|€|eur|£|gbp|sgd|s\$)?\s*" + _NUM + r")?",
        re.I,
    )
    for m in rx.finditer(t):
        ctx = t[max(0, m.start() - 60): m.end() + 60].lower()
        if re.search(r"\b(bonus|equity|stock|rsu|esop|signing|relocation allowance|stipend)\b", ctx) and \
                not re.search(r"\b(salary|base|ctc|compensation|pay)\b", ctx):
            continue
        # Same sentence only: "We raised $35M. Salary: $150k" must still parse the salary.
        before = re.split(r"[.!?]\s|\n", t[max(0, m.start() - 80): m.start()])[-1]
        after = re.split(r"[.!?]\s|\n", t[m.end(): m.end() + 60])[0]
        sentence = (before + m.group(0) + after).lower()
        if re.search(r"\b(raised|raising|funding|funded|series [a-e]|seed|valuation|valued|backed|revenue|arr|"
                     r"investors?|investment|customers|users|market|budget|grant)\b", sentence):
            continue  # company money, not pay
        cur = _CUR.get(m.group(1).lower(), m.group(1).upper())
        lo = _to_number(m.group(2), m.group(3))
        hi = _to_number(m.group(4), m.group(5) or m.group(3)) if m.group(4) else None
        if not _plausible(cur, max(lo, hi or 0)):
            continue
        if (m.group(3) or "").lower() in ("lpa",) or re.search(r"\blpa\b|per annum|lakhs? per", ctx):
            cur = "INR"
        if lo < 100 and not m.group(3):  # e.g. "$40" -> hourly, or junk
            if "hour" not in ctx:
                continue
        period = "year"
        if re.search(r"per\s*month|/\s*mo(nth)?\b|monthly|p\.?m\.?\b|a month", ctx):
            period = "month"
        elif re.search(r"per\s*hour|/\s*h(ou)?r\b|hourly", ctx):
            period = "hour"
        return Salary(lo, hi or lo, cur, period)
    # Indian shorthand without currency symbol: "40-60 LPA", "45 LPA"
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|to)?\s*(\d+(?:\.\d+)?)?\s*(lpa|lakhs? per annum)", t, re.I)
    if m:
        lo = float(m.group(1)) * 100_000
        hi = float(m.group(2)) * 100_000 if m.group(2) else lo
        return Salary(lo, hi, "INR", "year")
    return Salary()


def annual_inr(sal: Salary, fx: dict[str, float]) -> tuple[float | None, float | None]:
    if not sal.known or not sal.currency or sal.currency not in fx:
        return None, None
    mult = {"year": 1, "month": 12, "hour": 2000}.get(sal.period or "year", 1) * fx[sal.currency]
    return (sal.min * mult if sal.min else None, sal.max * mult if sal.max else None)


def extract_bonus_equity(text: str | None) -> tuple[str | None, str | None]:
    if not text:
        return None, None

    def first(rx):
        m = re.search(rx, text, re.I)
        return text[max(0, m.start() - 40): m.end() + 80].strip().replace("\n", " ") if m else None

    return first(r"\b(bonus|incentive|variable pay)\b"), first(r"\b(equity|stock options?|esops?|rsus?)\b")


# ---------------- location ----------------
INDIA = r"india|bengaluru|bangalore|mumbai|delhi|new delhi|ncr|gurgaon|gurugram|noida|hyderabad|pune|chennai|" \
        r"kochi|cochin|trivandrum|thiruvananthapuram|kerala|kolkata|ahmedabad|jaipur|chandigarh|indore|coimbatore"
UAE = r"dubai|abu dhabi|united arab emirates|\buae\b|sharjah"
US = r"united states|\busa?\b|\bu\.s\.|new york|\bnyc\b|san francisco|\bsf\b|seattle|austin|boston|chicago|" \
     r"los angeles|denver|atlanta|miami|washington|palo alto|mountain view|menlo park|california|texas|" \
     r"\b(ca|ny|wa|tx|ma|co|il)\b|north america|americas|canada|toronto|vancouver"
UK = r"united kingdom|\buk\b|london|manchester|edinburgh|england|scotland|ireland|dublin"
EU = r"europe|\beu\b|\bemea\b|germany|berlin|munich|france|paris|netherlands|amsterdam|spain|madrid|barcelona|" \
     r"lisbon|portugal|poland|warsaw|sweden|stockholm|denmark|copenhagen|finland|helsinki|italy|milan|" \
     r"switzerland|zurich|austria|vienna|belgium|brussels|czech|prague|estonia|tallinn|romania|greece"
APAC = r"\bapac\b|asia|asia[- ]pacific"
WORLD = r"worldwide|anywhere|global|work from anywhere|fully remote|flexible location|remote first"

COUNTRY_CODES = {"IN": "india", "AE": "uae", "US": "us", "GB": "uk", "UK": "uk", "CA": "us",
                 **{c: "eu" for c in "DE FR NL ES PT PL SE DK FI IT IE AT BE CZ EE RO GR CH NO LT LV".split()}}


_SUPPORT = re.compile(r"visa sponsorship|sponsor (your |a )?visa|we (will |can )?sponsor|sponsorship|"
                      r"relocation (support|assistance|package|help)|help (you )?relocate", re.I)
_NEG = re.compile(r"\b(no|not|unable|cannot|can't|won't|will not|does not|do not|isn't|is not|without|"
                  r"unavailable)\b", re.I)


def offers_support(desc: str) -> bool:
    """True only if the post offers visa sponsorship or relocation, not if it says it won't."""
    for m in _SUPPORT.finditer(desc or ""):
        before = desc[max(0, m.start() - 45): m.start()]
        after = desc[m.end(): m.end() + 40]
        if _NEG.search(before.split(".")[-1]) or _NEG.search(after.split(".")[0]):
            continue
        return True
    return False


@dataclass
class LocationInfo:
    # india | uae | remote_worldwide | remote_india | remote_apac | remote_unspecified | restricted:<x> | unknown
    bucket: str
    remote_type: str                 # remote | hybrid | onsite | unknown
    primary: bool
    flags: list[str] = field(default_factory=list)


def classify_location(location: str | None, description: str | None = None, *, remote: bool | None = None,
                      workplace: str | None = None, countries: list[str] | None = None) -> LocationInfo:
    loc = (location or "").lower()
    desc = (description or "").lower()[:6000]
    wp = (workplace or "").lower()
    is_remote = bool(remote) or "remote" in loc or wp == "remote"
    remote_type = "remote" if is_remote else ("hybrid" if "hybrid" in loc + wp else
                                              ("onsite" if loc or wp else "unknown"))
    flags: list[str] = []
    sponsor = offers_support(desc)
    if sponsor:
        flags.append("offers_sponsorship_or_relocation")

    def has(rx: str, s: str = loc) -> bool:
        return bool(re.search(rx, s))

    # Structured country restrictions (Himalayas / UX Jobs)
    if countries is not None and is_remote:
        names = [c.lower() for c in countries]
        if not names:
            return LocationInfo("remote_worldwide", "remote", True, flags)
        if any(n in ("india", "in") for n in names):
            return LocationInfo("remote_india", "remote", True, flags)
        # A remote role whose country list includes the UAE but not India needs UAE residence: not primary.
        mapped = {_country_bucket(c) for c in countries}
        b = mapped.pop() if len(mapped) == 1 else "other"
        return _restricted(f"{b}_only" if b != "other" else "other_country_only", remote_type, sponsor, flags)

    if has(INDIA):
        return LocationInfo("remote_india" if is_remote else "india", remote_type, True, flags)
    if has(UAE):
        return LocationInfo("uae", remote_type, True, flags)
    if is_remote and has(WORLD):
        return LocationInfo("remote_worldwide", "remote", True, flags)
    if is_remote and has(APAC):
        return LocationInfo("remote_apac", "remote", True, flags)
    if has(US):
        return _restricted("us_only", remote_type, sponsor, flags)
    if has(UK):
        return _restricted("uk_only", remote_type, sponsor, flags)
    if has(EU):
        return _restricted("eu_only", remote_type, sponsor, flags)
    place = re.sub(r"remote|hybrid|on-?site|anywhere|work from home|wfh|full[- ]time|in-office|office|"
                   r"[()\-/,;—–|:.]", " ", loc).strip()
    if len(place) > 1:
        # A named place that is not India/UAE/US/UK/EU (e.g. "AU - Sydney", "Tel Aviv", "Singapore").
        return _restricted("other_country_only", remote_type, sponsor, flags)
    if is_remote:
        # Bare "Remote": look in the description for who can apply (strong phrases only).
        if has(INDIA, desc) and re.search(r"(open to|based in|candidates in|hiring in|located in).{0,40}(india)",
                                          desc):
            return LocationInfo("remote_india", "remote", True, flags)
        if re.search(r"work from anywhere|anywhere in the world|remote[- ]worldwide|fully remote,? (from )?any"
                     r"where|location[- ]independent|any time ?zone", desc):
            return LocationInfo("remote_worldwide", "remote", True, flags + ["remote_region_from_description"])
        if re.search(r"(must be|be based|reside|located) in the (us|united states)|us[- ]based|u\.s\. only", desc):
            return _restricted("us_only", "remote", sponsor, flags)
        return LocationInfo("remote_unspecified", "remote", True, flags + ["remote_region_unclear"])
    if not loc:
        return LocationInfo("unknown", remote_type, True, flags + ["location_unknown"])
    return _restricted("other_country_only", remote_type, sponsor, flags)


def _country_bucket(country: str) -> str:
    if country.upper() in COUNTRY_CODES:
        return COUNTRY_CODES[country.upper()]
    n = country.lower()
    for name, rx in (("us", US), ("uk", UK), ("eu", EU)):
        if re.search(rx, n):
            return name
    return "other"


def _restricted(bucket: str, remote_type: str, sponsor: bool, flags: list[str]) -> LocationInfo:
    # Kept and stored, flagged; only counts as primary when sponsorship/relocation is offered.
    return LocationInfo(f"restricted:{bucket}", remote_type, sponsor, flags + [f"restricted_location:{bucket}"])


# ---------------- agencies ----------------
_AGENCY_NAME = re.compile(
    r"\b(recruit\w*|staffing|talent (solutions|partners|acquisition)|search partners|executive search|"
    r"placement|manpower|hr (solutions|services)|consultants?|headhunt\w*|hiring partners?)\b", re.I)
_AGENCY_TEXT = re.compile(r"\b(our client|on behalf of (our|a) client|for (a|our) client|client of ours)\b", re.I)
_CLIENT = re.compile(
    r"(?:our client|on behalf of|hiring for|client),?\s+(?:is\s+)?([A-Z][\w&.\-]+(?:\s+[A-Z][\w&.\-]+){0,3})")


def detect_agency(company: str, description: str | None) -> tuple[bool, str | None]:
    desc = description or ""
    is_agency = bool(_AGENCY_NAME.search(company or "")) or bool(_AGENCY_TEXT.search(desc[:3000]))
    if not is_agency:
        return False, None
    m = _CLIENT.search(desc[:3000])
    client = m.group(1).strip() if m else None
    if client and client.lower() in ("a", "the", "is", "an", "leading", "fast", "well", "series"):
        client = None
    return True, client
