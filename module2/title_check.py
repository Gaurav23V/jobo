"""Is a stored job title really a job title?

On 2026-12-31 LinkedIn served nine job pages signed out, under a sign-up box
whose heading is "Join LinkedIn". The scraper saved that heading as the job
title, and because the letter check requires the stored title to appear in the
cover letter, three letters applied for "the Join LinkedIn role".

Used where a title is read (module2), before a letter is written (module3) and
before an application starts (module4). Pure text, no network.
"""

from __future__ import annotations

import re
from typing import Optional

# Headings and page titles of sign-in, error and bot-check pages. Whole-string
# matches only: "Login Platform Engineer" is a real job title.
_SITE_TEXT_RE = re.compile(
    r"(?:"
    r"(?:join|sign (?:in|up|into|on)(?: to| for)?|log ?in(?: to)?|welcome(?: back)?(?: to)?)(?: linkedin)?"
    r"(?: now| today| with email)?"
    r"|(?:new to )?linkedin(?: login| jobs)?"
    r"|(?:sign in|join|log ?in) (?:to|now to) .{0,60}"
    r"|welcome to your professional community"
    r"|(?:linkedin )?(?:sign ?in|log ?in|sign ?up)(?: page| \| linkedin)?"
    r"|security (?:verification|check)|let'?s do a quick security check"
    r"|just a moment|attention required|access denied|are you (?:a )?(?:human|robot)"
    r"|(?:404 ?)?(?:page )?not found|error|untitled|unable to load the page"
    r")[\s.!?:,…|-]*",
    re.I,
)
_WORD_RE = re.compile(r"[a-z0-9+#]+")
# Words that do not tell one role from another.
_WEAK_WORDS = {
    "a", "an", "and", "at", "for", "in", "of", "on", "or", "the", "to", "with",
    "remote", "hybrid", "onsite", "site", "india", "usa", "us", "full", "part", "time",
    "contract", "job", "role", "position", "i", "ii", "iii", "iv", "1", "2", "3",
}


def is_site_text(title: Optional[str]) -> bool:
    """True when a "title" is a sign-in, error or bot-check heading, not a job."""
    t = re.sub(r"\s+", " ", str(title or "")).replace("\u2019", "'").strip()
    return bool(t and _SITE_TEXT_RE.fullmatch(t))


def title_from_page_title(page_title: Optional[str]) -> Optional[str]:
    """The role named by a LinkedIn job page's <title>, or None.

    Signed in:  "(3) Web Developer | Fabrikam | LinkedIn"
    Signed out: "Fabrikam hiring Web Developer in Pune, India | LinkedIn"
    """
    t = re.sub(r"\s+", " ", str(page_title or "")).strip()
    t = re.sub(r"^\(\d+\+?\)\s*", "", t)
    m = re.fullmatch(r"(.+?)\s*\|\s*LinkedIn(?: Jobs)?", t)
    if not m:
        return None
    rest = m.group(1)
    hiring = re.fullmatch(r".+? (?:is )?hiring (.+?)(?: in [^|]+)?", rest)
    if hiring:
        role = hiring.group(1)
    elif " | " in rest:
        role = rest.rsplit(" | ", 1)[0]
    else:
        return None
    role = role.strip()
    return role if role and not is_site_text(role) else None


def same_role(a: Optional[str], b: Optional[str]) -> bool:
    """Could two titles name one role? False only when they share no telling word."""
    def words(s):
        w = set(_WORD_RE.findall(str(s or "").lower()))
        return w - _WEAK_WORDS or w

    wa, wb = words(a), words(b)
    if not wa or not wb:
        return True  # nothing to compare: never a mismatch
    return bool(wa & wb)
