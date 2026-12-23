"""Cheap, high-precision location-restriction rules for a remote-from-India search.

The fit model judges the wording (see module3/prompts.py: it returns
``location_restricted`` and quotes the evidence). These rules are only a safety
net: each one matches wording that cannot describe a US company, USD pay, US
offices or benefits, overlap hours, or a bare job-board country label ("USA").

A rule is allowed here only when it cannot wrongly drop a good job. Every rule
carries a saved example (``Rule.example``) that the test suite checks, next to
negative examples that must NOT match (scripts/test_india_fit.py).

The bare ``location`` column of a job board ("USA") is never passed in here:
that label means "not stated" (the candidate applies directly).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

# A country or region that is not the candidate's own (India).
_FOREIGN = (
    r"(?:United\s+States(?:\s+of\s+America)?|U\.S\.A?\.?|U\.S\.|USA|"
    r"United\s+Kingdom|U\.K\.|UK|Canada|Australia|New\s+Zealand|Singapore|"
    r"Germany|Ireland|France|Netherlands|Spain|Poland|Sweden|Switzerland|"
    r"Japan|Europe|EMEA|EU)"
)
# Case-sensitive tokens: "US" must be the country, not the pronoun "us".
_US = r"(?:United\s+States(?:\s+of\s+America)?|(?-i:U\.S\.(?:A\.?)?|USA|US))"

_TIMEZONES = (
    r"(?:eastern|central|mountain|pacific|(?-i:EST|EDT|CST|CDT|MST|MDT|PST|PDT|CET|CEST|GMT|UTC|BST)|UK|US|Europe)"
)

# US state codes must be upper-case whole words: lower-case "al" inside
# "Bengaluru" or "id" inside "hyderabad" is not a US state.
_US_STATES = (
    r"(?-i:\b(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IA|KS|KY|LA|ME|MD|MA|MI|MN|"
    r"MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|"
    r"WA|WV|WI|WY)\b)"
)


@dataclass(frozen=True)
class Rule:
    name: str
    pattern: re.Pattern
    example: str  # one posting line this rule exists for
    why: str


RULES: tuple[Rule, ...] = (
    Rule(
        name="remote_us",
        pattern=re.compile(
            r"\bremote\b\s*(?:[-–—:/(,]\s*)?(?:(?-i:US|U\.S\.|USA|U\.S\.A\.)(?![-\s]based)\b|united\s+states\b)"
            r"(?!\s+(?:team|teams|colleagues?|offices?|clients?|customers?|staff|employees?|"
            r"market|markets|time\s*zones?|hours?|counterparts?|partners?))",
            re.I,
        ),
        example="Fully Remote - US",
        why="'Remote - US', 'Remote (US)', 'Remote US', 'Remote, United States' (not 'remote US team')",
    ),
    Rule(
        name="remote_foreign",
        pattern=re.compile(
            rf"\bremote\b\s*[-–—:/(,]\s*{_FOREIGN}\b"
            r"(?!\s+(?:team|teams|colleagues?|offices?|clients?|customers?|staff|employees?|"
            r"time\s*zones?|hours?|counterparts?|partners?))",
            re.I,
        ),
        example="Remote - UK",
        why="'Remote - UK', 'Remote (Europe)', 'Remote - Canada'",
    ),
    Rule(
        name="us_only",
        pattern=re.compile(
            r"\b(?:US|U\.S\.|USA|United\s+States)\s+only\b|"
            r"\bonly\s+(?-i:US|U\.S\.|USA)\b|\b(?-i:US|U\.S\.|USA)\s+residents?\s+only\b",
            re.I,
        ),
        example="US only",
        why="'US only', 'US residents only'",
    ),
    Rule(
        name="remote_within_us",
        pattern=re.compile(
            r"\bremote(?:ly)?\b[^.\n]{0,25}?\b(?:within|across|in|anywhere\s+(?:in|within))\s+"
            rf"(?:the\s+)?{_US}\b",
            re.I,
        ),
        example="This is a remote role, open to candidates remote within the United States.",
        why="'remote within the United States', 'remote anywhere in the US'",
    ),
    Rule(
        name="anywhere_within_us",
        pattern=re.compile(
            rf"\banywhere\s+(?:within|in|across)\s+(?:the\s+)?{_US}\b", re.I
        ),
        example="Fully remote opportunity with the option to work anywhere within the United States",
        why="'option to work anywhere within the United States'",
    ),
    Rule(
        name="must_be_based_in_foreign",
        pattern=re.compile(
            rf"\b(?:must|required\s+to|need\s+to|have\s+to|only)\s+(?:be\s+)?(?:based|located|"
            rf"residing|resident|live|living|reside|work)\s*(?:in|within|from)\s+(?:the\s+)?{_FOREIGN}\b",
            re.I,
        ),
        example="Candidates must be based in the United States.",
        why="'must be based in the US', 'must live in the UK', 'only work from Europe'",
    ),
    Rule(
        name="us_based_requirement",
        pattern=re.compile(
            rf"\b(?:must\s+be|only|required\s+to\s+be|we\s+hire\s+only|we\s+only\s+hire|"
            rf"candidates?\s+(?:must|should)\s+be|applicants?\s+must\s+be|only\s+accept)\s+"
            rf"(?-i:US|U\.S\.|USA)[-\s]based\b|\b(?-i:US|U\.S\.|USA)[-\s]based\s+(?:only|required|candidates?|applicants?)\b",
            re.I,
        ),
        example="This role is US-based only.",
        why="'US-based' as a requirement, never as 'a US-based company'",
    ),
    Rule(
        name="must_be_authorized_foreign",
        pattern=re.compile(
            rf"\b(?:must|required\s+to|need\s+to|have\s+to|only)\s+(?:be\s+)?(?:authorized|"
            rf"authorised|eligible|legally\s+able|able)\s+to\s+work\s+in\s+(?:the\s+)?(?:{_FOREIGN}|{_US})\b",
            re.I,
        ),
        example="You must be authorized to work in the United States.",
        why="'must be authorized to work in the US'",
    ),
    Rule(
        name="work_authorization_foreign",
        pattern=re.compile(
            rf"\b(?:authorized|authorised|authorization|authorisation|eligibility|legal\s+right|"
            rf"right)\s+to\s+work\s+in\s+(?:the\s+)?(?:{_FOREIGN}|{_US})\b|"
            rf"\b(?:{_FOREIGN}|{_US})\s+work\s+(?:authorization|authorisation|eligibility|permit|visa)\b",
            re.I,
        ),
        example="Authorized to work in the United States.",
        why="'authorized to work in the US' / 'US work authorization' as a stated requirement (a bare question alone is left to the model)",
    ),
    Rule(
        name="no_visa_sponsorship",
        pattern=re.compile(
            r"\b(?:no|without)\s+(?:visa\s+|employment\s+|work\s+)?sponsorship\b|"
            r"\b(?:no|without)\s+(?:visa\s+|employment\s+)?sponsor(?:ship)?\s+(?:of\s+|for\s+)?"
            r"(?:work\s+)?visas?\b|"
            r"\b(?:cannot|can['’]?t|do\s+not|don['’]?t|will\s+not|won['’]?t|unable\s+to|"
            r"not\s+able\s+to)\s+(?:be\s+able\s+to\s+)?(?:provide\s+|offer\s+)?"
            r"(?:visa\s+|employment\s+|work\s+)?(?:sponsorship|sponsor\s+(?:work\s+|employment\s+)?"
            r"(?:visas?|authori[sz]ation|permits?|employees?))\b|"
            r"\bsponsorship\s+(?:is\s+)?not\s+(?:available|provided|offered|supported)\b|"
            r"\bnot\s+(?:eligible|available)\s+for\s+.{0,30}?sponsorship\b",
            re.I,
        ),
        example="Remote roles are not eligible for U.S. visa sponsorship",
        why="'no visa sponsorship', 'unable to sponsor visas', 'not eligible for U.S. visa sponsorship' (never 'don't sponsor conferences')",
    ),
    Rule(
        name="citizenship_or_clearance",
        pattern=re.compile(
            r"\b(?:must\s+be\s+(?:a\s+)?|only\s+)(?-i:U\.S\.|US|UK|EU|Canadian|Australian|British)\s+"
            r"(?:citizen|national|resident)s?\b|"
            r"\b(?-i:U\.S\.|US|UK|EU)\s+citizenship\s+(?:is\s+)?(?:required|a\s+requirement|only)\b|"
            r"\b(?:must|required\s+to|need\s+to)\s+(?:hold|have|obtain|possess|maintain)\s+"
            r"(?:an?\s+)?(?:active\s+)?(?:security\s+|secret\s+|top\s+secret\s+)?clearance\b|"
            r"\b(?:active\s+|current\s+)?(?:security|secret|top\s+secret)\s+clearance\b",
            re.I,
        ),
        example="Candidates must hold an active security clearance.",
        why="citizenship or clearance requirements",
    ),
    Rule(
        name="us_state_list",
        pattern=re.compile(
            r"\b(?:must|required\s+to|need\s+to|only|residents?\s+of|residing\s+in|living\s+in|"
            r"live\s+in|based\s+in|located\s+in)\b[^.\n]{0,40}?"
            rf"\b{_US_STATES}\b\s*(?:,|/|\bor\b|\band\b)\s*\b{_US_STATES}\b",
            re.I,
        ),
        example="Candidates must be based in CA, NY, or TX.",
        why="a list of US states as a location requirement",
    ),
    Rule(
        name="timezone_residence",
        pattern=re.compile(
            rf"\b(?:must|required\s+to|need\s+to|only)\s+(?:be\s+)?(?:(?:live|reside|be\s+based|be\s+located)\s+)?"
            rf"(?:in|within)\s+(?:the\s+)?{_TIMEZONES}\s*(?:time(?:\s*zone)?|timezone)\b|"
            rf"\b(?:must|required\s+to|need\s+to)\s+(?:live|reside|be\s+based|be\s+located)\s+in\s+"
            rf"(?:the\s+)?[A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+)?\s+time\s*zone\b|"
            rf"\b(?:must|required\s+to|need\s+to)\s+(?:live|reside|be\s+based)\s+in\s+"
            rf"(?:the\s+)?{_TIMEZONES}\b",
            re.I,
        ),
        example="You must be based in the US Pacific time zone.",
        why="residence in a given time zone",
    ),
    Rule(
        name="based_us_east_or_europe",
        pattern=re.compile(
            r"(?:^[\s\-*•]*|\n[\s\-*•]*)based\s+either\s+in\s+(?:the\s+)?(?:(?-i:US|U\.S\.|USA)|united\s+states)"
            r"(?:\s+(?:east|eastern))?\s+or\s+(?:in\s+)?(?:Europe|EMEA|the\s+UK)\b",
            re.I | re.M,
        ),
        example="Based either in the US east or Europe (preference for NYC or London).",
        why="'US East or Europe' as a must-have (even when a rewrite calls it preferred)",
    ),
    Rule(
        name="remote_eligible_us_based",
        pattern=re.compile(
            rf"\bremote[-\s]eligible\s*\(\s*{_US}[-\s]based\s*\)", re.I
        ),
        example="Location & Work Model: 100% Remote-eligible (US-based).",
        why="'Remote-eligible (US-based)'",
    ),
    Rule(
        name="location_us_remote",
        pattern=re.compile(
            rf"\blocation\s*[:\-]\s*{_US}\s*,\s*remote\b|\blocation\s*[:\-]\s*remote\s*,\s*{_US}\b",
            re.I,
        ),
        example="Location: United States, REMOTE",
        why="a description's 'Location: United States, REMOTE' line (not a bare board label)",
    ),
)

# "Not a restriction" phrases that must never trip a rule. Kept with the rules so
# the tests can assert them all in one place.
NOT_RESTRICTIONS: tuple[str, ...] = (
    "We are a US-based company with offices in New York and London.",
    "Compensation is paid in USD; benefits include US health plans.",
    "You will work with colleagues in our US offices and have some overlap hours with US Pacific time.",
    "We are a global remote-first team hiring from anywhere.",
    "This is a fully remote role. It can be performed effectively from anywhere.",
    "Location: USA",
    "HQ: San Francisco, CA. Our benefits include US 401(k).",
    "We ask for four hours of overlap with the US east coast team.",
    "The team is based either in the US or Europe, and you can join from anywhere.",
)

# Phrases near a match that turn it into a statement of no requirement.
_NEGATION_RE = re.compile(
    r"\b(?:not|never|no\b|no\s+longer|without|regardless\s+of|don['’]?t|doesn['’]?t|isn['’]?t|"
    r"need\s+not|anywhere)\b[^.\n]{0,40}$",
    re.I,
)
_SUFFIX_NEG_RE = re.compile(
    r"^\s*(?:is|are)?\s*(?:not\s+(?:required|needed|necessary)|not\s+necessary|"
    r"isn['’]?t\s+(?:required|needed))\b",
    re.I,
)
_ALLOWS_RE = re.compile(
    r"\b(?:worldwide|world\s+wide|from\s+anywhere|hire\s+globally|hiring\s+globally|"
    r"all\s+countries|globally\s+remote|any\s+country|any\s+location)\b",
    re.I,
)


def _country_forms(country: str) -> Optional[re.Pattern]:
    """Regex matching the candidate's home country (aliases for common answers)."""
    c = str(country or "").strip().lower()
    if not c:
        return None
    if c in ("india", "in", "bharat", "indian"):
        return re.compile(r"(?i)\b(?:india|indian|bharat)\b")
    if c in ("usa", "us", "u.s.", "u.s.a.", "united states", "united states of america"):
        return re.compile(r"(?i)\bunited\s+states(?:\s+of\s+america)?\b|(?-i:\b(?:US|USA|U\.S\.|U\.S\.A\.)\b)")
    if c in ("uk", "u.k.", "united kingdom", "great britain"):
        return re.compile(r"(?i)\bunited\s+kingdom\b|(?-i:\b(?:UK|U\.K\.)\b)")
    return re.compile(r"(?i)(?<![A-Za-z0-9])" + re.escape(str(country).strip()) + r"(?![A-Za-z0-9])")


def _sentence_around(text: str, start: int, end: int) -> str:
    left = 0
    for i in range(start - 1, -1, -1):
        if text[i] in "\n.!?":
            left = i + 1
            break
    right = len(text)
    for i in range(end, len(text)):
        if text[i] in "\n.!?":
            right = i + 1
            break
    return text[left:right]


def _home_allowed_sentence(sentence: str, home_country: str) -> bool:
    """The sentence names the candidate's own country or says worldwide/anywhere."""
    home = _country_forms(home_country)
    if home and home.search(sentence):
        return True
    return bool(_ALLOWS_RE.search(sentence))


def find_restriction(
    text: str, *, home_country: str = "India"
) -> Optional[tuple[str, str]]:
    """``(rule_name, matched_text)`` for the first high-precision rule that fires.

    A match is skipped when its sentence asks a question, negates the requirement
    (before or after the match), names the candidate's own country or says
    worldwide/anywhere, or (for the time-zone rule) talks about overlap hours.
    """
    if not text:
        return None
    for rule in RULES:
        for m in rule.pattern.finditer(text):
            sentence = _sentence_around(text, m.start(), m.end())
            if "?" in sentence:
                continue  # a form question alone is not a stated requirement
            if _home_allowed_sentence(sentence, home_country):
                continue
            prefix = text[max(0, m.start() - 60): m.start()]
            if _NEGATION_RE.search(prefix):
                continue
            suffix = text[m.end(): m.end() + 50]
            if _SUFFIX_NEG_RE.search(suffix):
                continue
            if rule.name == "timezone_residence" and "overlap" in sentence.lower():
                continue
            return rule.name, m.group(0).strip()
    return None


_WORLDWIDE_RE = re.compile(
    r"\b(?:anywhere|worldwide|world\s+wide|global|globally|all\s+countries|international|remote|"
    r"everywhere|any\s+location|any\s+country)\b",
    re.I,
)
_INDIA_RE = re.compile(r"\b(?:india|indian|bharat|in)\b", re.I)
_FOREIGN_RE = re.compile(
    rf"{_FOREIGN}|{_US_STATES}|\b(?:Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|"
    r"Delaware|Florida|Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|"
    r"Maryland|Massachusetts|Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|"
    r"New\s+Hampshire|New\s+Jersey|New\s+Mexico|New\s+York|North\s+Carolina|North\s+Dakota|Ohio|"
    r"Oklahoma|Oregon|Pennsylvania|Rhode\s+Island|South\s+Carolina|South\s+Dakota|Tennessee|Texas|"
    r"Utah|Vermont|Virginia|Washington|West\s+Virginia|Wisconsin|Wyoming)\b",
    re.I,
)


def applicant_locations_restriction(
    value: Any, *, home_country: str = "India"
) -> Optional[str]:
    """JSON-LD ``applicantLocationRequirements``: a named place the applicant must be in.

    Returns evidence text only when the field names a known foreign country or US
    state and offers no home-country or worldwide option. An unknown place name
    (a city, a region like APAC or Asia) is left to the model, never a code drop.
    """
    if value is None:
        return None
    if isinstance(value, (list, tuple, set)):
        raw = ", ".join(str(v) for v in value if v)
    else:
        raw = str(value)
    raw = raw.strip()
    if not raw:
        return None
    items = [p.strip() for p in re.split(r"[;,|]", raw) if p.strip()]
    if any(_WORLDWIDE_RE.search(p) for p in items):
        return None
    home = _country_forms(home_country)
    if home and any(home.search(p) for p in items):
        return None
    foreign_here = bool(_FOREIGN_RE.search(raw))
    home_is_other = not (
        not str(home_country or "").strip()
        or str(home_country).strip().lower() in ("india", "in", "bharat", "indian")
    )
    if foreign_here or (home_is_other and _INDIA_RE.search(raw)):
        return f"JSON-LD applicantLocationRequirements: {raw}"
    return None


def cheap_restriction(
    *,
    text: str = "",
    applicant_location_requirements: Any = None,
    home_country: str = "India",
) -> Optional[str]:
    """Evidence text when a high-precision rule says the posting is location-restricted.

    ``text`` is the posting/employer text (never the bare job-board ``location``
    column, and not application questions alone). ``home_country`` comes from the
    candidate settings; rules compare against it so a US-based candidate is not
    rejected from a "Remote - US" role.
    """
    ev = applicant_locations_restriction(applicant_location_requirements, home_country=home_country)
    if ev:
        return ev
    hit = find_restriction(text or "", home_country=home_country)
    if hit:
        return f'posting says "{hit[1]}"'
    return None
