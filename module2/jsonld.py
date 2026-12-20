"""schema.org JobPosting JSON-LD: find it in a page and map it to job fields.

Many job pages embed the posting as machine-readable JSON-LD (Lever and Ashby
boards, jobfound, most pages that want to show up in Google for Jobs). Reading
that with code is faster than asking the local Ollama model and the values are
exact, so module 2 tries it first and uses Ollama only for pages without it or
for fields it lacks. LinkedIn's guest and logged-out pages carry no JSON-LD
(checked 2026-12), so LinkedIn rows mostly still go through Ollama.

Pure functions, no I/O: ``find_job_posting(html)`` returns the first JobPosting
dict in a page, ``parse_job_posting(dict)`` maps it to a ``StructuredJob`` and
``StructuredJob.to_enrichment()`` turns that into the module 2 output shape
(including the ``_facts`` the prefilter reads, see sources/base.py).
"""

from __future__ import annotations

import html
import json
import math
import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterator, Optional

from module2.enrichment_schema import EnrichmentOutput
from sources.base import FACTS_KEY

# ---------------------------------------------------------------------------
# HTML -> text (shared with sources/jobfound.py)
# ---------------------------------------------------------------------------

_BLOCK_END_RE = re.compile(r"</(?:p|div|ul|ol|h[1-6]|tr|table|section)\s*>|<br\s*/?>", re.I)
_LI_RE = re.compile(r"<li\b[^>]*>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_ESCAPED_TAG_RE = re.compile(r"&lt;/?[a-z][a-z0-9]*(?:\s[^&]*)?/?&gt;", re.I)


def html_to_text(raw: Optional[str]) -> str:
    """Plain text with paragraph and list breaks kept.

    Some boards entity-escape the whole description once (``&lt;p&gt;...``);
    that is unescaped first so the tags are removed instead of shown.
    """
    if not raw:
        return ""
    if "<" not in raw and _ESCAPED_TAG_RE.search(raw):
        raw = html.unescape(raw)
    s = _LI_RE.sub("\n- ", raw)
    s = _BLOCK_END_RE.sub("\n", s)
    s = html.unescape(_TAG_RE.sub("", s))
    lines = [re.sub(r"[ \t\r\f\v ]+", " ", ln).strip() for ln in s.split("\n")]
    out: list[str] = []
    for ln in lines:
        if ln or (out and out[-1]):
            out.append(ln)
    return "\n".join(out).strip()


# ---------------------------------------------------------------------------
# Finding the JobPosting
# ---------------------------------------------------------------------------

_LD_RE = re.compile(
    r"<script\b[^>]*\btype\s*=\s*[\"']?application/ld\+json[\"']?[^>]*>(.*?)</script\s*>",
    re.I | re.S,
)


def _load_block(raw: str) -> Any:
    text = raw.strip()
    for _ in range(2):  # strip <!-- --> / CDATA wrappers some CMSs add
        text = re.sub(r"^(?:<!--|<!\[CDATA\[)\s*", "", text)
        text = re.sub(r"\s*(?:-->|\]\]>)$", "", text).strip()
    if not text:
        return None
    for strict in (True, False):  # False tolerates raw newlines/tabs inside strings
        try:
            return json.loads(text, strict=strict)
        except ValueError:
            continue
    return None


def _is_job_posting(node: Any) -> bool:
    if not isinstance(node, dict):
        return False
    t = node.get("@type")
    types = t if isinstance(t, list) else [t]
    return any(isinstance(x, str) and x.rsplit("/", 1)[-1] == "JobPosting" for x in types)


def _candidates(node: Any) -> Iterator[dict]:
    if isinstance(node, list):
        for item in node:
            yield from _candidates(item)
    elif isinstance(node, dict):
        if _is_job_posting(node):
            yield node
        elif "@graph" in node:
            yield from _candidates(node["@graph"])


def find_job_posting(page_html: Optional[str]) -> Optional[dict]:
    """The first schema.org JobPosting in the page's JSON-LD blocks, or None.

    Looks at every ``<script type="application/ld+json">``; a block holds one
    object, a list, or an ``@graph``. A block that is not valid JSON is skipped.
    """
    for m in _LD_RE.finditer(page_html or ""):
        data = _load_block(m.group(1))
        if data is None:
            continue
        for posting in _candidates(data):
            return posting
    return None


# ---------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------


@dataclass
class StructuredJob:
    title: Optional[str] = None
    company: Optional[str] = None
    location: Optional[str] = None
    date_released: Optional[str] = None  # ISO date
    valid_through: Optional[str] = None
    employment_type: Optional[str] = None  # normalized: "full-time", "internship", ...
    remote: Optional[str] = None  # "remote" only when the posting says TELECOMMUTE
    applicant_locations: Optional[str] = None
    salary: Optional[str] = None  # human text, e.g. "USD 266,000-445,000 per year"
    salary_lpa: Optional[str] = None  # "6-8 LPA", only for INR per year/month
    experience: Optional[str] = None  # raw/derived text, e.g. "3+ years"
    experience_years: Optional[str] = None  # only when it matches the filter's years form
    description: Optional[str] = None  # plain text

    def is_complete(self) -> bool:
        return bool(self.title and self.company and self.description)

    def to_enrichment(self) -> EnrichmentOutput:
        """Module 2 output. ``description_full`` is added by the runner (one 8000-char cap)."""
        types = [t for t in (self.employment_type or "").split(", ") if t]
        # "internship" next to other types is ambiguous: do not let it drop the job.
        job_type = None if ("internship" in types and len(types) > 1) else (self.employment_type or None)
        meta: dict[str, Any] = {}
        for key, value in (
            ("employment_type", self.employment_type),
            ("remote_hybrid_onsite", self.remote),
            ("applicant_location_requirements", self.applicant_locations),
            ("salary", self.salary),
            ("experience", self.experience),
            ("valid_through", self.valid_through),
        ):
            if value:
                meta[key] = value
        facts = {
            "job_type": job_type,
            "categories": [],
            "salary": self.salary_lpa,
            "experience": self.experience_years,
        }
        if job_type or self.salary_lpa or self.experience_years:
            meta[FACTS_KEY] = facts  # no fact value: write none, so an old _facts is not kept alive
        return EnrichmentOutput(
            company_name=self.company,
            job_title=self.title,
            location=self.location,
            date_released=self.date_released,
            job_metadata=meta,
        )


def _str(value: Any) -> Optional[str]:
    if isinstance(value, str):
        v = re.sub(r"\s+", " ", html.unescape(value)).strip()
        return v or None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _name(value: Any) -> Optional[str]:
    """A schema.org Thing given as a dict (``name``) or a plain string."""
    if isinstance(value, dict):
        return _str(value.get("name"))
    return _str(value)


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _place_text(place: Any) -> Optional[str]:
    if isinstance(place, str):
        return _str(place)
    if not isinstance(place, dict):
        return None
    addr = place.get("address")
    if isinstance(addr, str):
        return _str(addr)
    if isinstance(addr, dict):
        parts: list[str] = []
        seen: set[str] = set()
        for key in ("addressLocality", "addressRegion", "addressCountry"):
            p = _name(addr.get(key))
            if p and p.lower() not in seen:
                seen.add(p.lower())
                parts.append(p)
        if parts:
            return ", ".join(parts)
    return _name(place)  # Place.name when there is no usable address


def _location(posting: dict) -> Optional[str]:
    places: list[str] = []
    for p in _as_list(posting.get("jobLocation")):
        t = _place_text(p)
        if t and t not in places:
            places.append(t)
    return "; ".join(places) or None


_EMPLOYMENT = {
    "fulltime": "full-time",
    "parttime": "part-time",
    "contractor": "contract",
    "contract": "contract",
    "temporary": "temporary",
    "temp": "temporary",
    "intern": "internship",
    "internship": "internship",
    "volunteer": "volunteer",
    "perdiem": "per-diem",
    "other": "other",
}


def _employment_type(value: Any) -> Optional[str]:
    out: list[str] = []
    for item in _as_list(value):
        s = _str(item)
        if not s:
            continue
        norm = _EMPLOYMENT.get(re.sub(r"[^a-z]", "", s.lower()), s.lower())
        if norm not in out:
            out.append(norm)
    return ", ".join(out) or None


def _iso_date(value: Any) -> Optional[str]:
    s = _str(value)
    if not s:
        return None
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if not m:
        return None
    try:
        return date(int(m[1]), int(m[2]), int(m[3])).isoformat()
    except ValueError:
        return None


def _num(value: Any) -> Optional[float]:
    """A finite number from a JSON number or numeric string; None for anything else."""
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            n = float(value)  # OverflowError for a 400-digit int
        elif isinstance(value, str):
            n = float(value.replace(",", "").strip())
        else:
            return None
    except (ValueError, OverflowError):
        return None
    return n if math.isfinite(n) else None


MAX_YEARLY_INR = 10_00_00_000.0  # 10 crore: above this a "salary" is not a real pay figure
MAX_EXPERIENCE_MONTHS = 600.0  # 50 years


def _fmt(n: float, places: int = 2, *, group: bool = True) -> str:
    return f"{n:{',' if group else ''}.{places}f}".rstrip("0").rstrip(".")


# Pay periods that convert to a yearly amount (factor to multiply by).
_PER_YEAR = {"YEAR": 1.0, "MONTH": 12.0}


def _salary(posting: dict) -> tuple[Optional[str], Optional[str]]:
    """``(human text, 'N-M LPA' or None)`` from baseSalary."""
    bs = posting.get("baseSalary")
    if isinstance(bs, (str, int, float)) and not isinstance(bs, bool):
        return _str(bs), None
    if not isinstance(bs, dict):
        return None, None
    currency = (_str(bs.get("currency")) or "").upper()
    val = bs.get("value", bs)
    if isinstance(val, dict):
        lo, hi, one = _num(val.get("minValue")), _num(val.get("maxValue")), _num(val.get("value"))
        unit = (_str(val.get("unitText")) or _str(bs.get("unitText")) or "").upper()
    else:
        lo = hi = None
        one = _num(val)
        unit = (_str(bs.get("unitText")) or "").upper()
    if one is not None and lo is None and hi is None:
        lo = hi = one
    if lo is None and hi is None:
        return None, None
    if lo is not None and hi is not None:
        rng = _fmt(lo) if lo == hi else f"{_fmt(lo)}-{_fmt(hi)}"
    elif lo is not None:
        rng = f"{_fmt(lo)}+"
    else:
        rng = f"up to {_fmt(hi)}"
    human = " ".join(p for p in (currency, rng, f"per {unit.lower()}" if unit else "") if p)
    lpa = None
    factor = _PER_YEAR.get(unit)
    # Both ends are needed: a one-sided range does not say what the top is. Yearly amounts
    # under 1 lakh are not rupees ("6"-"8" is more likely lakhs already): no fact then.
    if currency == "INR" and factor and lo is not None and hi is not None:
        try:
            if 100000.0 <= min(lo, hi) * factor and max(lo, hi) * factor <= MAX_YEARLY_INR:
                a, b = lo * factor / 100000.0, hi * factor / 100000.0
                if math.isfinite(a) and math.isfinite(b):
                    lpa = f"{_fmt(a, group=False)} LPA" if round(a, 2) == round(b, 2) else (
                        f"{_fmt(a, group=False)}-{_fmt(b, group=False)} LPA"
                    )
        except (ValueError, OverflowError):
            lpa = None
    return human, lpa


def _years_text(months: float) -> str:
    years = months / 12.0
    return f"{_fmt(years, 1, group=False)}+ years"


def _experience(posting: dict) -> tuple[Optional[str], Optional[str]]:
    """``(raw/derived text, text in the filter's years form or None)``."""
    from policy import job_filters

    for item in _as_list(posting.get("experienceRequirements")):
        if isinstance(item, dict):
            months = _num(item.get("monthsOfExperience"))
            if months is not None and not 0 <= months <= MAX_EXPERIENCE_MONTHS:
                months = None  # implausible: no fact (and not worth keeping as text)
            if months is not None:
                text = _years_text(months)
                return text, text
            raw = _str(item.get("description")) or _str(item.get("name"))
        else:
            raw = _str(item)
        if raw:
            raw = raw[:200]
            return raw, (raw if job_filters.min_years(raw) is not None else None)
    return None, None


def _applicant_locations(posting: dict) -> Optional[str]:
    names = []
    for item in _as_list(posting.get("applicantLocationRequirements")):
        n = _name(item)
        if n and n not in names:
            names.append(n)
    return ", ".join(names) or None


def parse_job_posting(posting: dict) -> StructuredJob:
    """Map a schema.org JobPosting dict to ``StructuredJob`` (missing fields stay None)."""
    remote = "remote" if any(
        str(x).upper() == "TELECOMMUTE" for x in _as_list(posting.get("jobLocationType"))
    ) else None
    applicant = _applicant_locations(posting)
    location = _location(posting)
    if not location and (remote or applicant):
        location = f"Remote ({applicant})" if remote and applicant else (applicant or "Remote")
    salary, lpa = _salary(posting)
    exp, exp_years = _experience(posting)
    desc = posting.get("description")
    return StructuredJob(
        title=_str(posting.get("title")) or _str(posting.get("name")),
        company=_name(posting.get("hiringOrganization")),
        location=location,
        date_released=_iso_date(posting.get("datePosted")),
        valid_through=_iso_date(posting.get("validThrough")),
        employment_type=_employment_type(posting.get("employmentType")),
        remote=remote,
        applicant_locations=applicant,
        salary=salary,
        salary_lpa=lpa,
        experience=exp,
        experience_years=exp_years,
        description=html_to_text(desc) if isinstance(desc, str) else None,
    )


def structured_from_html(page_html: Optional[str]) -> Optional[StructuredJob]:
    """``find_job_posting`` + ``parse_job_posting``; None when the page has no JobPosting."""
    posting = find_job_posting(page_html)
    return parse_job_posting(posting) if posting else None
