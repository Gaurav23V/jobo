"""Personal values the apply agent must never make up: postal codes, street
numbers, a seniority in the current job title.

The prompt has said since GHO-92 to never type personal data the candidate
facts do not give. Larkspur 3015 (Oracle Recruiting CX, 2026-10-30) still asked
to set its required "Pin Code" to a city's generic PIN, then to the first three
digits of it, then to the city name. The facts hold no PIN code. It only failed
because the Oracle dropdown setter was broken at the time.

So this is checked in code, on both ways a value reaches a field:
  * NEED_FIELD, in module4/agent_driver.py (_resolve_field)
  * browser_type, in hermes_plugin/jobo-browser/fact_guard.py

Stdlib only: the Hermes plugin loads this file by path (it cannot import the
jobo package).
"""

from __future__ import annotations

import re

# "Pin Code *", "Pincode", "Postal Code", "Post Code", "ZIP", "Zip/Postal Code".
# Not "Postal Address" (a whole address) and not a bare "PIN", which is also
# what sites call an emailed or texted one-time code.
POSTAL_LABEL = re.compile(
    r"\b(?:pin\s*-?\s*code|pincode|postal(?!\s*address)(?:\s*code)?|post\s*code|postcode|zip(?:\s*code)?)\b",
    re.I,
)
# A facts line that names a postal code at all ("PIN code: ...", "ZIP ...").
_POSTAL_FACT = re.compile(r"\b(?:pin\s*-?\s*code|pincode|postal\s*code|post\s*code|postcode|zip)\b", re.I)
ADDRESS_LABEL = re.compile(r"\b(?:address|street)\b", re.I)
_NOT_STREET = re.compile(r"\b(?:e-?mail|web|website|ip|url|mac|wallet)\s*address\b", re.I)
_URL = re.compile(r"https?://\S+|www\.\S+", re.I)
# "Current Designation", "Current Job Title", "Present Role". Razorpay 3468
# (Greenhouse, 2026-10-31) asked for "Senior" and "Senior Software Engineer"
# on a required Current Designation; the facts give a title with no seniority.
TITLE_LABEL = re.compile(
    r"\bdesignation\b|\b(?:current|present|latest|most\s+recent)\s+(?:job\s+)?(?:title|role|position)\b",
    re.I,
)
_SENIORITY = re.compile(
    r"\b(?:senior|sr|lead|principal|staff|head|chief|manager|director|vp|architect)\b", re.I
)


# The block `jobo needs answer` writes into candidate_facts.md (policy/personal.py ANSWERS_HEADER starts
# with this). Only the person's own answers live there.
ANSWERS_HEADER_PREFIX = "Answers you gave jobo"
MIN_ANSWER_VALUE = 4  # a value shorter than this never matches an answer ("1", "560")
# A postal code as a whole token: 4-10 digits, or a UK/Canada style alphanumeric one.
_POSTAL_SHAPE = re.compile(r"^(?:\d{4,10}|[a-z]\d[a-z] ?\d[a-z]\d|[a-z]{1,2}\d[a-z\d]? ?\d[a-z]{2})$")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower()).strip(" .,;:")


def given_answers(facts: str) -> list[str]:
    """The answers (one string per entry, continuation lines joined with a newline) in the
    "Answers you gave jobo" block: '- <label>: <answer>' lines under that header."""
    out: list[str] = []
    in_block = False
    for line in str(facts or "").splitlines():
        if line.strip().startswith(ANSWERS_HEADER_PREFIX):
            in_block = True
            continue
        if not in_block:
            continue
        if line.startswith("- "):
            out.append(line[2:].partition(":")[2].strip())
        elif line.startswith("  ") and out:
            out[-1] = f"{out[-1]}\n{line.strip()}".strip()
        else:
            in_block = False
    return [a for a in out if a]


def entered_from_answers(value: str, facts: str, *, postal: bool = False) -> bool:
    """True when the WHOLE entered value is something the person gave in an answer.

    The rule (case and spacing ignored, at least MIN_ANSWER_VALUE characters):
      * the value equals a whole answer, or
      * the value equals one whole comma-separated part of an answer
        ("12 Rose Street, Springfield 560001" gives "12 Rose Street" and "Springfield 560001"), or
      * for a POSTAL field only: the value is a postal code (4-10 digits, or a UK/Canada style one)
        and is the last word(s) of such a part ("560001" from "Springfield 560001").
    Never a substring: "560", "Rose" and "560002" do not match. A different code is refused.
    """
    v = _norm(value)
    if len(v) < MIN_ANSWER_VALUE:
        return False
    for answer in given_answers(facts):
        parts = [_norm(answer)] + [_norm(p) for p in re.split(r"[,\n]", answer)]
        if v in {p for p in parts if len(p) >= MIN_ANSWER_VALUE}:
            return True
        if postal and _POSTAL_SHAPE.match(v):
            if any(p.endswith(" " + v) for p in parts if p):
                return True
    return False


def _known(facts: str) -> str:
    return _URL.sub(" ", str(facts or "")).lower()


def _in_facts(token: str, known: str) -> bool:
    token = re.sub(r"\s+", " ", token.strip().lower())
    return bool(token) and re.search(
        r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])", known
    ) is not None


def refusal(label: str, value: str, facts: str) -> str:
    """Why `value` must not go into the field labelled `label`, or "".

    "postal": the field asks for a postal/PIN/ZIP code and `value` is not one
    the facts give (the facts must name a postal code and contain this value).
    "address": an address/street field and `value` carries a number (house,
    street or postal number) that is not in the facts.
    A value the person typed themselves is allowed: `jobo needs answer` saves it under the
    "Answers you gave jobo" header, and the WHOLE value matching a whole answer or a whole
    comma-separated part of one (entered_from_answers) passes in a postal or address field.
    "title": a current title/designation field and `value` claims a seniority
    word (Senior, Lead, Manager, ...) the facts do not give.
    """
    value = str(value or "").strip()
    label = str(label or "")
    if not value or not label:
        return ""
    known = _known(facts)
    if POSTAL_LABEL.search(label):
        if _POSTAL_FACT.search(known) and _in_facts(value, known):
            return ""
        if entered_from_answers(value, facts, postal=True):
            return ""
        return "postal"
    if ADDRESS_LABEL.search(label) and not _NOT_STREET.search(label):
        if any(not _in_facts(n, known) for n in re.findall(r"\d+", value)) and not entered_from_answers(value, facts):
            return "address"
    if TITLE_LABEL.search(label):
        if any(not _in_facts(w, known) for w in _SENIORITY.findall(value)):
            return "title"
    return ""


def agent_message(kind: str, label: str, value: str) -> str:
    """What the agent is told instead of the value being typed."""
    if kind == "title":
        return (
            f"{label.strip()!r} asks for the candidate's CURRENT title, and "
            f"{value.strip()!r} claims a seniority the candidate facts do not give, "
            "so it was NOT set. Use the current title exactly as the candidate "
            "facts state it, not the title of the job being applied for. For a "
            "dropdown, pick the entry from the site's list that is true for that "
            "title."
        )
    what = "a postal/PIN/ZIP code" if kind == "postal" else "a street address with numbers"
    return (
        f"{label.strip()!r} asks for {what}, and {value.strip()!r} is not in the "
        "candidate facts, so it was NOT typed. Never make one up: not a city's "
        "generic code, not part of one, not the city name. Leave this field "
        "empty and carry on with the rest of the form. If the form will not go "
        "on without it, stop and report:\n"
        "    STATUS: stuck\n"
        f"    DETAIL: <site> requires {label.strip()}, which is not in the candidate facts"
    )
