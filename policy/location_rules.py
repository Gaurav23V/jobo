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
    r"Japan|Europe|EMEA|APAC|EU)"
)
# Case-sensitive tokens: "US" must be the country, not the pronoun "us".
_US = r"(?:United\s+States(?:\s+of\s+America)?|(?-i:U\.S\.(?:A\.?)?|USA|US))"

_TIMEZONES = (
    r"(?:eastern|central|mountain|pacific|(?-i:EST|EDT|CST|CDT|MST|MDT|PST|PDT|CET|CEST|GMT|UTC|BST)|UK|US|Europe)"
)

_US_STATES = (
    r"(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IA|KS|KY|LA|ME|MD|MA|MI|MN|"
    r"MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|"
    r"WA|WV|WI|WY)"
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
            r"\bremote\b\s*(?:[-–—:/(,]\s*)?(?:(?-i:US|U\.S\.|USA|U\.S\.A\.)\b|united\s+states\b)",
            re.I,
        ),
        example="Fully Remote - US",
        why="'Remote - US', 'Remote (US)', 'Remote US', 'Remote, United States'",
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
            rf"authorised|eligible|legally\s+able|able)\s+to\s+work\s+in\s+(?:the\s+)?{_FOREIGN}\b",
            re.I,
        ),
        example="You must be authorized to work in the United States.",
        why="'must be authorized to work in the US'",
    ),
    Rule(
        name="work_authorization_foreign",
        pattern=re.compile(
            rf"\b(?:authorized|authorised|authorization|authorisation|eligibility|legal\s+right|"
            rf"right)\s+to\s+work\s+in\s+(?:the\s+)?{_FOREIGN}\b|"
            rf"\b{_FOREIGN}\s+work\s+(?:authorization|authorisation|eligibility|permit|visa)\b",
            re.I,
        ),
        example="Are you legally authorized to work in the United States?",
        why="'authorized to work in the US' / 'US work authorization', in a posting or form question",
    ),
    Rule(
        name="no_visa_sponsorship",
        pattern=re.compile(
            r"\b(?:no|without|not\s+able\s+to\s+(?:provide|offer)|unable\s+to\s+(?:provide|offer)|"
            r"cannot|can['’]?t|do\s+not|don['’]?t|will\s+not|won['’]?t)\s+(?:be\s+able\s+to\s+)?"
            r"(?:provide\s+|offer\s+)?(?:visa\s+|employment\s+)?sponsor(?:ship)?\b|"
            r"\bsponsorship\s+(?:is\s+)?not\s+(?:available|provided|offered|supported)\b|"
            r"\bnot\s+(?:eligible|available)\s+for\s+.{0,30}?sponsorship\b",
            re.I,
        ),
        example="Remote roles are not eligible for U.S. visa sponsorship",
        why="'no visa sponsorship', 'not eligible for U.S. visa sponsorship'",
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
            rf"\b(?:must|required\s+to|need\s+to|only)\s+(?:be\s+)?(?:(?:live|reside|be\s+based|work)\s+)?"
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
    r"\b(?:not|never|no\s+longer|without|regardless\s+of|don['’]?t|doesn['’]?t|isn['’]?t|"
    r"need\s+not|anywhere)\b[^.\n]{0,40}$",
    re.I,
)


def find_restriction(text: str) -> Optional[tuple[str, str]]:
    """``(rule_name, matched_text)`` for the first high-precision rule that fires."""
    if not text:
        return None
    for rule in RULES:
        for m in rule.pattern.finditer(text):
            prefix = text[max(0, m.start() - 60): m.start()]
            if _NEGATION_RE.search(prefix):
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


def applicant_locations_restriction(value: Any) -> Optional[str]:
    """JSON-LD ``applicantLocationRequirements``: a named place the applicant must be in.

    Returns evidence text when the field names a place other than India and no
    worldwide/India option, else None (unknown or clearly allows India).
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
    if any(re.search(r"\bindia\b", p, re.I) for p in items):
        return None
    if any(_FOREIGN_RE.search(p) for p in items):
        return f"JSON-LD applicantLocationRequirements: {raw}"
    return None


def cheap_restriction(
    *, text: str = "", applicant_location_requirements: Any = None
) -> Optional[str]:
    """Evidence text when a high-precision rule says the posting is location-restricted.

    ``text`` is the posting/employer text and any application questions, never the
    bare job-board ``location`` column.
    """
    ev = applicant_locations_restriction(applicant_location_requirements)
    if ev:
        return ev
    hit = find_restriction(text or "")
    if hit:
        return f'posting says "{hit[1]}"'
    return None
