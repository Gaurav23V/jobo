"""Refuse work-authorisation or location claims the candidate facts do not support.

The apply agent must never claim a work authorisation or a residence the
candidate does not have. The prompt tells it to stop with
``finish(status='not_eligible')`` when a live page or form asks for another
country's authorisation; this is the code-side guard on the values it might
type or set (set_field in module4/agent_driver.py, type_text in
module4/guards/fact_guard.py).

Only high-precision cases are refused:
  * a field label that names another country's work authorisation, sponsorship,
    citizenship or clearance, and a value that claims it ("Yes", "authorized",
    "no sponsorship needed", or "No" to "require sponsorship");
  * a location field whose value names a country or US state the facts do not
    list.
A value that matches the candidate's own country (from candidate.json /
candidate_facts) is never refused.
"""

from __future__ import annotations

import json
import re
from typing import Optional

# Country keys and the words that name them. "us" is matched case-sensitively
# for the short forms so the pronoun "us" in a question is not read as the USA.
_COUNTRIES: dict[str, tuple[str, ...]] = {
    "us": ("united states of america", "united states", "usa", "u.s.a.", "u.s.", "america"),
    "uk": ("united kingdom", "great britain", "britain", "england", "uk", "u.k."),
    "in": ("india", "indian", "bharat"),
    "ca": ("canada", "canadian"),
    "au": ("australia", "australian"),
    "nz": ("new zealand",),
    "sg": ("singapore",),
    "de": ("germany", "german"),
    "ie": ("ireland", "irish"),
    "fr": ("france", "french"),
    "nl": ("netherlands",),
    "eu": ("europe", "european union", "emea", "eu"),
    "gb": ("united kingdom",),
    "pk": ("pakistan",),
    "bd": ("bangladesh",),
    "np": ("nepal",),
    "lk": ("sri lanka",),
    "ae": ("united arab emirates", "uae"),
}

_SHORT_CASE_SENSITIVE = {"us": r"(?-i:\bUSA?\b|(?-i:U\.S\.(?:A\.?)?))", "uk": r"(?-i:\bUK\b|(?-i:U\.K\.))"}

_US_STATES = (
    "AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|"
    "MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY"
)

WORK_AUTH_LABEL = re.compile(
    r"\b(?:authori[sz]ed|authori[sz]ation|right\s+to\s+work|work\s+permit|work\s+eligibility|"
    r"eligible\s+to\s+work|work\s+visa|visa\s+status|visa|sponsor(?:ship)?|citizen(?:ship)?|"
    r"nationality|security\s+clearance|clearance)\b",
    re.I,
)
_SPONSOR_LABEL = re.compile(r"\b(?:sponsor(?:ship)?|visa)\b", re.I)

LOCATION_LABEL = re.compile(
    r"\b(?:current\s+location|location|city|country|residence|residing|resident|"
    r"based\s+in|located\s+in|where\s+are\s+you\s+(?:based|located)|place\s+of\s+residence|"
    r"home\s+address\s+country|do\s+you\s+(?:live|reside)|live\s+in|reside\s+in)\b",
    re.I,
)
_NOT_LOCATION = re.compile(
    r"\b(?:relocat|desired|preferred|willing\s+to|open\s+to|job\s+location|work\s+location|"
    r"time\s*zone|offset|office)\b",
    re.I,
)

_AFFIRM = re.compile(
    r"^\s*(?:yes|y|true|1|i\s+am\s+(?:legally\s+)?(?:authori[sz]ed|eligible|a\s+citizen)|"
    r"authori[sz]ed|eligible|citizen|permanent\s+resident|green\s+card)\b",
    re.I,
)
_NO_WORD = re.compile(r"^\s*(?:no|n|false|0)\b", re.I)
_NO_SPONSOR_NEEDED = re.compile(
    r"\b(?:no\s+sponsorship\s+(?:is\s+)?(?:needed|required)|"
    r"(?:do\s+not|don['’]?t|will\s+not|won['’]?t|does\s+not|doesn['’]?t)\s+(?:require|need)\s+sponsorship|"
    r"no\s+visa\s+sponsorship\s+(?:needed|required)|not\s+require\s+sponsorship)\b",
    re.I,
)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _country_pattern(key: str) -> re.Pattern:
    forms = [re.escape(f) for f in _COUNTRIES[key]]
    short = _SHORT_CASE_SENSITIVE.get(key)
    if short:
        forms.append(short)
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(forms) + r")(?![a-z0-9])", re.I)


_PATTERNS = {k: _country_pattern(k) for k in _COUNTRIES}
_US_STATE_RE = re.compile(rf"\b(?:{_US_STATES})\b")


def _countries_in(text: str) -> set[str]:
    t = str(text or "")
    found = {k for k, pat in _PATTERNS.items() if pat.search(t)}
    # "gb" and "uk" are the same place; drop the duplicate key if both fire.
    if "uk" in found and "gb" in found:
        found.discard("gb")
    return found


def _home_country(facts: str) -> Optional[str]:
    """The candidate's own country key, from candidate.json's location or the facts."""
    text = str(facts or "")
    loc = ""
    m = re.search(r'"location"\s*:\s*"([^"]+)"', text)
    if m:
        loc = m.group(1)
    if not loc:
        m = re.search(r"(?im)^\s*[-*]?\s*Location\s*:\s*(.+)$", text)
        if m:
            loc = m.group(1)
    if not loc:
        return None
    found = _countries_in(loc)
    if not found:
        return None
    # Prefer the last named country in the location string ("Bangalore, ..., India").
    best = None
    for key in found:
        mm = list(_PATTERNS[key].finditer(loc))
        if mm:
            pos = mm[-1].start()
            if best is None or pos > best[0]:
                best = (pos, key)
    return best[1] if best else None


def _facts_contain(facts: str, value: str) -> bool:
    v = _norm(value)
    return bool(v) and v in _norm(facts)


def refusal(label: str, value: str, facts: str) -> str:
    """A block message when this value claims an authorisation/location not in the facts."""
    label = str(label or "")
    value = str(value or "").strip()
    if not label or not value:
        return ""
    home = _home_country(facts)
    home_words = " ".join(_COUNTRIES.get(home, ())) if home else "their own country"

    if WORK_AUTH_LABEL.search(label):
        named = _countries_in(label)
        foreign = {c for c in named if c != home}
        if foreign:
            country = ", ".join(sorted(foreign))
            claims = bool(_AFFIRM.search(value)) or bool(_NO_SPONSOR_NEEDED.search(value))
            if _SPONSOR_LABEL.search(label) and _NO_WORD.search(value):
                claims = True
            if claims:
                return (
                    f"the field {label.strip()!r} asks about work authorisation, sponsorship or "
                    f"citizenship in {country}, and {value!r} claims an authorisation, sponsorship "
                    f"status or citizenship the candidate does not have (the candidate facts place "
                    f"them in {home_words}). It was NOT set. Never claim another country's work "
                    "authorisation, sponsorship or citizenship: answer a country-specific question "
                    "honestly from the candidate facts when the form allows a \"No\"; if the form "
                    "or posting requires it, stop with finish(status='not_eligible', "
                    "detail='<the restriction exactly as the page words it>')."
                )
        return ""

    if LOCATION_LABEL.search(label) and not _NOT_LOCATION.search(label):
        named = _countries_in(value)
        foreign = {c for c in named if c != home}
        # "Do you live in the United States?" -> "Yes" claims residence there.
        label_foreign = {c for c in _countries_in(label) if c != home}
        claimed_yes = bool(label_foreign and _AFFIRM.search(value))
        home_mentioned = bool(home and (home in named or _PATTERNS[home].search(value)))
        states = bool(_US_STATE_RE.search(value)) and home != "us" and not home_mentioned
        if (foreign or label_foreign if claimed_yes else foreign or states) and not _facts_contain(facts, value):
            place = ", ".join(sorted(set(foreign) | (label_foreign if claimed_yes else set()))) or "a US state"
            return (
                f"the field {label.strip()!r} is a location/residence field and {value!r} claims "
                f"a location ({place}) the candidate does not have (the candidate facts place "
                f"them in {home_words}). It was NOT set. Never claim a location or residence the "
                "candidate facts do not give; use their real location from the facts."
            )
    return ""
