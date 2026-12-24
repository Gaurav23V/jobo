"""Code checks on a cover letter before it can become a PDF.

These catch what a regex can check reliably: greeting, exact company and role
title, a plain statement that the candidate is based in their country and works
remotely, banned flattery/automation phrases, pay/currency/visa/nationality
preferences, placeholders, and duration/frequency claims that are not in the
candidate sources. The model fact-check (module3/prompts.py LETTER_CHECK_SYSTEM)
is the second check for everything code cannot judge: whether each claim is
true for the right employer and dates. A letter must pass BOTH before it is
written to PDF; anything else is retried with the problems named, and if it
still fails no letter is produced (the job stays queued for the next run).
"""

from __future__ import annotations

import json
import re
from typing import Any

# Bump when the checks change so old letters without this version are re-written
# instead of being uploaded without passing the current checks.
LETTER_CHECK_VERSION = 1


def is_checked_metadata(metadata_json: Any) -> bool:
    """True when this row's cover letter was written by the checked path.

    Rows with no metadata at all (bare test fixtures / legacy rows that were
    never enriched) are treated as checked; an enriched row without the current
    version is not, so triage regenerates the letter before apply can use it.
    """
    try:
        meta = json.loads(metadata_json or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(meta, dict) or not meta:
        return True
    return meta.get("_letter_checked_version") == LETTER_CHECK_VERSION

# Phrases that mark boilerplate or invented tone (lower-cased; matched on text
# with curly apostrophes normalised to straight ones and spaces collapsed).
BANNED_PHRASES: dict[str, str] = {
    "i'll be upfront": "the repeated 'I'll be upfront' opener",
    "i'd be upfront": "the repeated 'I'd be upfront' opener",
    "i am excited": "excited boilerplate",
    "i'm excited": "excited boilerplate",
    "excited to apply": "excited boilerplate",
    "thrilled": "excited boilerplate",
    "passionate about": "flattery boilerplate",
    "great fit": "flattery boilerplate",
    "perfect fit": "flattery boilerplate",
    "leverage": "résumé-speak ('leverage')",
    "leveraging": "résumé-speak ('leveraging')",
    "spearheaded": "résumé-speak ('spearheaded')",
    "dream company": "flattery boilerplate",
    "long-time fan": "flattery boilerplate",
    "huge fan": "flattery boilerplate",
    "i have always admired": "flattery boilerplate",
    "i would be honored": "flattery boilerplate",
    "i'd be honored": "flattery boilerplate",
}

GREETING_RE = re.compile(r"^(?:\*\*|__|#+\s*)?\s*(?:Dear|Hi|Hello)\b", re.I)
REMOTE_RE = re.compile(r"\bremote(?:ly)?\b|\bwork(?:ing)?\s+from\s+home\b", re.I)
BASE_WORD_RE = re.compile(r"\b(?:based|located|live|living|reside|residing|resident)\b", re.I)

CURRENCY_RE = re.compile(
    r"\b(?:usd|us\s*dollars?|dollars?|inr|rupees?|euros?|eur|gbp|pounds?|lpa|lakh|crore|"
    r"ctc|salary|compensation|stipend|pay|paid|currency)\b|₹|\$",
    re.I,
)
NATIONALITY_PREF_RE = re.compile(
    r"\b(?:us|usa|u\.s\.|uk|indian|american|british|canadian|european|foreign|"
    r"india-based|us-based)\s*[- ]?(?:companies|company|organi[sz]ations?|firms?|"
    r"employers?|startups?|businesses?)\b",
    re.I,
)
AUTOMATION_RE = re.compile(
    r"(?:\b(?:this\s+)?(?:letter|application|cover\s+letter)\s+(?:was\s+|is\s+)?"
    r"(?:generated|written|prepared|submitted|automated)\s+(?:by\s+|with\s+|using\s+|automatically))|"
    r"\b(?:ai[- ]generated|generated\s+by\s+ai|"
    # Naming the jobo project as work done is fine (the résumé does); saying it
    # wrote or sent this letter is not.
    r"(?:applied|applying|submitted|sent|written)\s+(?:\w+\s+){0,3}?(?:through|with|by|using|via)\s+jobo|"
    r"jobo\s+(?:wrote|sent|submitted|generated|prepared|filled)|"
    r"auto[- ]applied|applied\s+automatically|written\s+by\s+(?:an?\s+)?(?:bot|model|script|tool|ai)|"
    r"generated\s+automatically)\b",
    re.I,
)
PLACEHOLDER_RE = re.compile(
    r"\[(?:company|role|title|position|employer|name|hiring\s+manager|team|location|date)"
    r"[^\]\n]{0,30}\]|\{\{?[^{}\n]{1,40}\}?\}|\b(?:TBD|TODO|XXX|YOUR\s+NAME|COMPANY\s+NAME|"
    r"ROLE\s+TITLE)\b",
    re.I,
)
FREQUENCY_RE = re.compile(
    r"\b(?:daily|every\s+day|each\s+day|every\s+single\s+day|weekly|monthly|last\s+year|"
    r"past\s+year|for\s+years|for\s+(?:over\s+)?(?:\w+|\d+)\+?\s+years?|since\s+\d{4}|"
    r"over\s+the\s+(?:last|past)\s+(?:\w+|\d+)\s+(?:years?|months?))\b",
    re.I,
)

_COMPANY_SUFFIX_RE = re.compile(
    r"\s+(?:inc|inc\.|llc|l\.l\.c\.|ltd|ltd\.|limited|corp|corp\.|corporation|co|co\.|"
    r"pvt|pvt\.|private|gmbh|plc|llp)$",
    re.I,
)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _compact(text: str) -> str:
    """Lower-case alphanumerics only, for punctuated names ("Acme, Inc." == "acme inc")."""
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _place_patterns(country: str) -> list[re.Pattern]:
    """Regexes that match the candidate's country in a letter."""
    c = str(country or "").strip()
    if not c:
        return []
    low = c.lower()
    long_forms: list[str] = []
    short_forms: list[str] = []
    if low in ("usa", "us", "u.s.", "united states", "united states of america"):
        long_forms = ["united states of america", "united states"]
        short_forms = ["USA", "U.S.A.", "U.S.", "US"]
    elif low in ("uk", "u.k.", "united kingdom", "united kingdom of great britain"):
        long_forms = ["united kingdom", "great britain"]
        short_forms = ["UK", "U.K."]
    else:
        long_forms = [c]
    patterns: list[re.Pattern] = []
    for form in long_forms:
        patterns.append(re.compile(r"(?i)(?<![A-Za-z0-9])" + re.escape(form) + r"(?![A-Za-z0-9])"))
    for form in short_forms:
        patterns.append(re.compile(r"(?<![A-Za-z0-9])" + re.escape(form) + r"(?![A-Za-z0-9])"))
    return patterns


def _mentions_country(text: str, country: str) -> bool:
    return any(p.search(text) for p in _place_patterns(country))


def _country_near_base(text: str, country: str) -> bool:
    """True when a sentence names the country together with a 'based/living' word."""
    for sentence in re.split(r"(?<=[.!?\n])\s+", text):
        if BASE_WORD_RE.search(sentence) and _mentions_country(sentence, country):
            return True
    return False


def _company_present(text: str, company: str) -> bool:
    if not _compact(company):
        return True
    compact_text = _compact(text)
    full = _compact(company)
    if full in compact_text:
        return True
    core = _COMPANY_SUFFIX_RE.sub("", str(company).strip())
    core_c = _compact(core)
    return bool(core_c and core_c != full and core_c in compact_text)


_GENERIC_TITLE_PARTS = {"remote", "hybrid", "onsite", "on site", "full time", "part time", "contract"}


def _title_present(text: str, title: str) -> bool:
    if not _compact(title):
        return True
    compact_text = _compact(text)
    full = _compact(title)
    if full in compact_text:
        return True
    # A long posting title often has a location/remote or team suffix after a comma,
    # dash, slash or parenthesis. Only the first part (the role itself) may stand in;
    # a generic suffix like "Remote" must never satisfy this check.
    first = re.split(r"\s*[,;/|()–—-]\s*", str(title))[0]
    first_c = _compact(first)
    if len(first_c) >= 4 and first.lower() not in _GENERIC_TITLE_PARTS:
        return first_c in compact_text
    return False


def source_text(*, resume_latex: str = "", intro_markdown: str = "", project_excerpts: str = "") -> str:
    """The text the fact-check may treat as the candidate's own facts."""
    return "\n\n".join(
        part.strip() for part in (resume_latex, intro_markdown, project_excerpts) if str(part).strip()
    )


def code_problems(
    text: str,
    *,
    company: str,
    title: str,
    country: str,
    sources: str,
) -> list[str]:
    """Problems code can prove about this letter; an empty list means code-passed."""
    letter = str(text or "").strip()
    problems: list[str] = []
    if len(letter) < 80:
        return ["the cover letter is empty or too short"]
    if not GREETING_RE.match(letter):
        problems.append('missing greeting: the letter must start with a greeting line ("Dear ...")')
    if not _company_present(letter, company):
        problems.append(f"the company name {company.strip()!r} is not named in the letter")
    if not _title_present(letter, title):
        problems.append(f"the role title {title.strip()!r} is not named in the letter")
    if country:
        if not _mentions_country(letter, country):
            problems.append(
                f"the letter does not say plainly that the candidate is based in {country} "
                "and works remotely from there (the country is not mentioned)"
            )
        elif not _country_near_base(letter, country):
            problems.append(
                f"the letter mentions {country} but does not plainly say the candidate is "
                f"based/living in {country}"
            )
    else:
        problems.append("the candidate's country is not configured, so the based-in statement cannot be checked")
    if not REMOTE_RE.search(letter):
        problems.append("the letter does not say the candidate works remotely")

    # The company name and role title must appear (checked above) but may contain
    # words like "Pay" or "Compensation Platform" or "LLM Engineer": scrub those
    # exact strings before the banned/currency/nationality/automation/placeholder
    # checks so naming the employer or role can never trip them.
    scrubbed = letter
    for token in (company.strip(), title.strip()):
        if token:
            scrubbed = re.sub(re.escape(token), " ", scrubbed, flags=re.I)
            first = re.split(r"\s*[,;/|()–—-]\s*", token)[0].strip()
            if len(_compact(first)) >= 4 and first.lower() != token.lower():
                scrubbed = re.sub(re.escape(first), " ", scrubbed, flags=re.I)

    normalised = _norm(scrubbed).replace("’", "'")
    for phrase, why in BANNED_PHRASES.items():
        if phrase in normalised:
            problems.append(f"banned phrase {phrase!r}: {why}")

    currency_hits = sorted({m.group(0) for m in CURRENCY_RE.finditer(scrubbed)}, key=str.lower)
    if currency_hits:
        problems.append(
            "mentions pay/currency/salary (" + ", ".join(repr(h) for h in currency_hits[:4]) + "); "
            "letters must carry no pay, currency or salary preference"
        )
    nat = NATIONALITY_PREF_RE.search(scrubbed)
    if nat:
        problems.append(
            f"mentions a company nationality/country preference ({nat.group(0)!r}); "
            "letters must carry none and must not claim the employer's nationality"
        )
    auto = AUTOMATION_RE.search(scrubbed)
    if auto:
        problems.append(
            f"mentions that the letter/application is automated or generated ({auto.group(0)!r})"
        )
    placeholder = PLACEHOLDER_RE.search(scrubbed)
    if placeholder:
        problems.append(f"contains a placeholder ({placeholder.group(0)!r})")

    sources_low = _norm(sources)
    seen: set[str] = set()
    for m in FREQUENCY_RE.finditer(scrubbed):
        phrase = _norm(m.group(0))
        if phrase in seen:
            continue
        seen.add(phrase)
        if phrase not in sources_low:
            problems.append(
                f"duration/frequency claim {m.group(0)!r} is not stated in the candidate sources"
            )
    return problems
