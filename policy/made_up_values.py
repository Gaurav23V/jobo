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
MIN_ANSWER_VALUE = 4  # a street value shorter than this never matches an answer ("1", "12")
MIN_POSTCODE = 3  # a postal value is 3-10 characters, see _looks_like_postcode
# Only an answer saved under a label like this can feed a postal or street field. An answer to
# "Expected CTC", "Phone" or "Graduation year" never does, whatever its value looks like.
_ADDRESS_ANSWER_LABEL = re.compile(
    r"\b(?:address|postal|post\s*code|postcode|pin(?:\s*-?\s*code)?|pincode|zip)\b", re.I
)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower()).strip(" .,;:")


def _looks_like_postcode(v: str) -> bool:
    """3-10 characters of letters, digits, space or hyphen with at least one digit, and no word of
    letters only longer than 2 ("560001", "SW1A 1AA", "K1A 0B1", "1234 AB", "12345-6789", but not
    "12 Rose Street" or "Bangalore")."""
    if not 3 <= len(v) <= 10 or not re.fullmatch(r"[a-z0-9][a-z0-9 \-]*[a-z0-9]", v) or not re.search(r"\d", v):
        return False
    return all(re.search(r"\d", tok) or len(tok) <= 2 for tok in re.split(r"[ \-]+", v))


def split_answers(facts: str) -> tuple[str, list[tuple[str, str]]]:
    """(the facts without the answers block, [(label, answer), ...] from it).

    The block is the "Answers you gave jobo" header followed by '- <label>: <answer>' lines
    (continuation lines indented, joined with a newline). Everything else is returned as it was."""
    plain: list[str] = []
    entries: list[list[str]] = []
    in_block = False
    for line in str(facts or "").splitlines():
        if line.strip().startswith(ANSWERS_HEADER_PREFIX):
            in_block = True
            continue
        if in_block:
            if line.startswith("- "):
                label, _, answer = line[2:].partition(":")
                entries.append([label.strip(), answer.strip()])
                continue
            if line.startswith("  ") and entries:
                entries[-1][1] = f"{entries[-1][1]}\n{line.strip()}".strip()
                continue
            in_block = False
        plain.append(line)
    return "\n".join(plain), [(label, answer) for label, answer in entries if answer]


def given_answers(facts: str) -> list[str]:
    """Every answer in the "Answers you gave jobo" block (one string per entry)."""
    return [answer for _label, answer in split_answers(facts)[1]]


def entered_from_answers(value: str, facts: str, *, postal: bool = False) -> bool:
    """True when the WHOLE entered value is something the person gave as their ADDRESS.

    Only answers saved under an address-like label count (address, postal, post code, PIN, ZIP);
    an answer to "Expected CTC", "Phone" or "Graduation year" never does. Case and spacing are
    ignored. A value matches when it equals a whole such answer or one whole comma- (or line-)
    separated part of it ("12 Rose Street, Springfield 560001" gives "12 Rose Street" and
    "Springfield 560001"). Street fields need at least MIN_ANSWER_VALUE characters. A POSTAL field
    additionally needs a value that looks like a postcode (_looks_like_postcode, 3-10 characters,
    a digit in it) and also accepts the trailing postcode of a part ("560001" from "Springfield
    560001"). Never a substring: "560", "Rose" and "560002" do not match.
    """
    v = _norm(value)
    if postal:
        if not _looks_like_postcode(v):
            return False
    elif len(v) < MIN_ANSWER_VALUE:
        return False
    for label, answer in split_answers(facts)[1]:
        if not _ADDRESS_ANSWER_LABEL.search(label):
            continue
        parts = {p for p in [_norm(answer)] + [_norm(x) for x in re.split(r"[,\n]", answer)] if p}
        if v in parts:
            return True
        if postal and any(p.endswith(" " + v) for p in parts):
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
    "Answers you gave jobo" header, and the WHOLE value matching a whole address-labelled answer or
    a whole comma-separated part of one (entered_from_answers; a postal field also needs a
    postcode-shaped value) passes in a postal or address field.
    "title": a current title/designation field and `value` claims a seniority
    word (Senior, Lead, Manager, ...) the facts do not give.
    """
    value = str(value or "").strip()
    label = str(label or "")
    if not value or not label:
        return ""
    known = _known(facts)
    # The person's saved answers are not "the facts" for a postal or street value: only an
    # address-labelled answer counts, and only whole (entered_from_answers). Otherwise an answer
    # about pay or a phone number would make its digits look like a known code.
    plain_known = _known(split_answers(facts)[0])
    if POSTAL_LABEL.search(label):
        if _POSTAL_FACT.search(plain_known) and _in_facts(value, plain_known):
            return ""
        if entered_from_answers(value, facts, postal=True):
            return ""
        return "postal"
    if ADDRESS_LABEL.search(label) and not _NOT_STREET.search(label):
        if any(not _in_facts(n, plain_known) for n in re.findall(r"\d+", value)) and not entered_from_answers(value, facts):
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
