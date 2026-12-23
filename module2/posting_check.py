"""Read a posting from the employer's own page and decide whether it is closed.

Two callers for the same job: Module 3 (before scoring and again just before a
cover letter) and Module 4 (before applying). One HTTP GET per check, reusing
module 2's existing readers:

  * static HTML + schema.org JobPosting JSON-LD (`module2/page_fetch.py`,
    `module2/jsonld.py`)
  * the public job JSON of common ATS systems (Ashby, Greenhouse, Lever,
    Workday, SmartRecruiters) - job text, fields and, where the API exposes
    them without submitting anything, the application questions
  * LinkedIn's public guest posting fragment (`module2/linkedin_guest.py`)

What counts as closed (recorded as ``posting_closed: <evidence>``):

  * LinkedIn "No longer accepting applications" / "Not currently accepting
    applications"
  * HTTP 404 or 410 from the employer's page (never from LinkedIn: it serves
    those to bots on live postings)
  * a page that says the job/position is no longer available or has been
    filled
  * an expired JSON-LD ``validThrough`` date
  * the job missing from an ATS's public job API (404, or absent from the
    board's own listing response)

What is NEVER closed: 403, 429, 5xx, timeouts, network errors, a JavaScript
shell, a login/captcha wall, or a redirect alone. A redirect to a general
careers page needs a second sign (a closed phrase on the landing page, an
``error=`` flag, or an expired ``validThrough``). ``posting_not_found_404`` is
a separate scrape error (module2/linkedin_fetch.py, module2/page_fetch.py); a
bare 404 from LinkedIn is not treated as closed.

Pure apart from the HTTP GET; the getter is injectable for tests.
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

from module2 import jsonld, linkedin_guest, page_fetch
from module2.jsonld import html_to_text
from policy import location_rules

logger = logging.getLogger(__name__)

USER_AGENT = page_fetch._USER_AGENT
HTTP_TIMEOUT_SEC = 15.0
MAX_DESCRIPTION_CHARS = 25_000
MAX_PAGE_TEXT_CHARS = 15_000
MIN_BODY_CHARS = page_fetch.MIN_BODY_CHARS  # 200: less visible text is a JS shell

# LinkedIn's wording on a closed posting (also used by module4/preflight.py).
LINKEDIN_CLOSED_PHRASES = (
    "no longer accepting applications",
    "not currently accepting applications",
    "this job is no longer available",
    "this job has been closed",
    "applications are no longer being accepted",
)

# Generic closed wording on an employer's page. Most specific first.
CLOSED_PAGE_PHRASES = (
    "no longer accepting applications",
    "not currently accepting applications",
    "no longer being accepted",
    "this job is no longer available",
    "this position is no longer available",
    "this job posting is closed",
    "this job opening has been closed",
    "this job has been closed",
    "this posting has been closed",
    "this job has been removed",
    "this job was removed",
    "this job has expired",
    "this posting has expired",
    "this position has been filled",
    "position has been filled",
    "the position has been filled",
    "job has been filled",
    "this job has been filled",
    "this role has been filled",
    "this role has been closed",
    "this job is closed",
    "position is closed",
    "job no longer available",
    "job is no longer available",
    "position no longer available",
    "applications are closed",
    "vacancy has been closed",
)

_USER_AGENT = USER_AGENT


class FetchError(RuntimeError):
    pass


@dataclass
class ClosedEvidence:
    """Why a posting is provably dead. ``record()`` is what the DB stores."""

    code: str
    detail: str

    def record(self) -> str:
        return f"posting_closed: {self.detail}"


@dataclass
class EmployerPage:
    """What one read of the employer's own page (or public job API) returned.

    ``closed`` is set only on proof. ``error`` names why nothing could be read
    (http_403, http_429, js_shell, fetch_failed, ...); an unreadable page is
    never closed and never location-restricted by itself.
    """

    url: str
    final_url: str = ""
    fetched_at: str = ""
    status: Optional[int] = None
    source: str = ""  # html | jsonld | ashby_api | greenhouse_api | lever_api | workday_api | smartrecruiters_api | linkedin_guest
    api: str = ""
    readable: bool = False
    error: str = ""
    title: str = ""
    company: str = ""
    location: str = ""
    employment_type: str = ""
    remote: str = ""
    description: str = ""
    page_text: str = ""
    applicant_locations: str = ""
    valid_through: str = ""
    questions: list[str] = field(default_factory=list)
    closed: Optional[ClosedEvidence] = None

    @property
    def closed_evidence(self) -> str:
        return self.closed.record() if self.closed else ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EmployerPage":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        clean = {k: v for k, v in (data or {}).items() if k in known}
        c = clean.get("closed")
        if isinstance(c, dict):
            clean["closed"] = ClosedEvidence(
                code=str(c.get("code") or ""), detail=str(c.get("detail") or "")
            )
        elif not isinstance(c, ClosedEvidence):
            clean["closed"] = None
        if not isinstance(clean.get("questions"), list):
            clean["questions"] = [str(q) for q in (clean.get("questions") or []) if q]
        return cls(**clean)


def _clear_content(page: "EmployerPage") -> None:
    """A read error means no text we can trust: drop the fields a wrong page left.

    A redirect to a general careers page can still contain another role's text
    ("Remote - US", a description). That text must never score this job or be
    shown to the model as the employer's posting.
    """
    page.readable = False
    page.source = page.api = ""
    page.title = page.company = page.location = page.employment_type = page.remote = ""
    page.description = page.page_text = page.applicant_locations = page.valid_through = ""
    page.questions = []


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _default_get(url: str, timeout: float = HTTP_TIMEOUT_SEC) -> httpx.Response:
    return httpx.get(
        url,
        headers={"User-Agent": _USER_AGENT},
        timeout=timeout,
        follow_redirects=True,
    )


def _status(resp: Any) -> Optional[int]:
    raw = getattr(resp, "status_code", None)
    if raw is None:
        raw = getattr(resp, "status", None)
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _body_text(resp: Any) -> str:
    text = getattr(resp, "text", None)
    if isinstance(text, str):
        return text
    content = getattr(resp, "content", b"")
    if isinstance(content, bytes):
        return content.decode("utf-8", errors="replace")
    return str(content or "")


def _final_url(resp: Any, requested: str) -> str:
    final = getattr(resp, "url", None)
    if final is None or str(final) == "":
        return requested
    try:
        return page_fetch._final_url(resp, requested)
    except Exception:
        return str(final)


def _strip_markup(raw: str) -> str:
    s = re.sub(r"<script\b.*?</script>", " ", raw or "", flags=re.S | re.I)
    s = re.sub(r"<style\b.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html_lib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def _iso_to_date(value: Optional[str]) -> Optional[date]:
    iso = jsonld._iso_date(value)
    if not iso:
        return None
    try:
        return date.fromisoformat(iso)
    except ValueError:
        return None


def valid_through_expired(valid_through: Optional[str], today: date) -> bool:
    """A JSON-LD ``validThrough`` date earlier than today means the posting is over."""
    d = _iso_to_date(valid_through)
    return bool(d and d < today)


# ---------------------------------------------------------------------------
# Closed-wording detection
# ---------------------------------------------------------------------------


def _first_phrase(text: str, phrases: tuple[str, ...]) -> Optional[str]:
    low = (text or "").lower()
    for phrase in phrases:
        if phrase in low:
            return phrase
    return None


def linkedin_closed_phrase(text: str) -> Optional[str]:
    """The closed phrase LinkedIn's page says, or None (module4/preflight uses this)."""
    return _first_phrase(_strip_markup(text) if "<" in (text or "") else text, LINKEDIN_CLOSED_PHRASES)


def page_closed_phrase(text: str) -> Optional[str]:
    return _first_phrase(text, CLOSED_PAGE_PHRASES)


# ---------------------------------------------------------------------------
# URL shapes -> public ATS APIs
# ---------------------------------------------------------------------------


def _segments(url: str) -> list[str]:
    return [unquote(p) for p in urlsplit(url).path.split("/") if p]


_WORKDAY_HOST_RE = re.compile(
    r"^(?P<tenant>[a-z0-9-]+)\.(?:wd\d+\.)?(?:myworkdayjobs\.com|myworkday\.com|workday\.com|myworkdaysite\.com)$",
    re.I,
)


def _ats_target(url: str) -> Optional[dict[str, Any]]:
    """Recognise a common ATS URL shape and build its public job-API request."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    segs = _segments(url)
    qs = parse_qs(parts.query)

    if host == "jobs.ashbyhq.com" and len(segs) >= 2:
        return {"kind": "ashby", "board": segs[0], "job_id": segs[1]}

    if host in {
        "boards.greenhouse.io", "job-boards.greenhouse.io",
        "boards.eu.greenhouse.io", "job-boards.eu.greenhouse.io",
    }:
        if len(segs) >= 3 and segs[1] == "jobs":
            return {"kind": "greenhouse", "board": segs[0], "job_id": segs[2]}
        if "embed" in segs and qs.get("for") and qs.get("token"):
            return {"kind": "greenhouse", "board": qs["for"][0], "job_id": qs["token"][0]}

    if host in {"jobs.lever.co", "jobs.eu.lever.co"} and len(segs) >= 2:
        return {
            "kind": "lever", "company": segs[0], "job_id": segs[1],
            "eu": host.startswith("jobs.eu."),
        }

    m = _WORKDAY_HOST_RE.match(host)
    if m:
        rest = list(segs)
        if rest and re.fullmatch(r"[a-z]{2}(?:-[A-Z]{2})?", rest[0]):
            rest = rest[1:]
        if len(rest) >= 3 and rest[1] == "job":
            # /apply links append a step to the posting path; the job JSON path
            # does not include it (a 404 there would wrongly look closed).
            path = list(rest[2:])
            while path and (
                path[-1].lower() in {"apply", "login", "autofill", "autofillwithresume"}
                or path[-1].lower().startswith("apply-")
            ):
                path.pop()
            return {
                "kind": "workday", "host": host, "tenant": m.group("tenant"),
                "site": rest[0], "job_path": "/".join(path),
            }

    if host == "jobs.smartrecruiters.com" and len(segs) >= 2:
        job_id = segs[1].split("-", 1)[0] if segs[1][:1].isdigit() else segs[1]
        return {"kind": "smartrecruiters", "company": segs[0], "job_id": job_id}

    return None


def _api_url(target: dict[str, Any]) -> str:
    kind = target["kind"]
    if kind == "ashby":
        return f"https://api.ashbyhq.com/posting-api/job-board/{target['board']}?includeCompensation=true"
    if kind == "greenhouse":
        return (
            f"https://boards-api.greenhouse.io/v1/boards/{target['board']}/jobs/"
            f"{target['job_id']}?questions=true"
        )
    if kind == "lever":
        api_host = "api.eu.lever.co" if target.get("eu") else "api.lever.co"
        return f"https://{api_host}/v0/postings/{target['company']}/{target['job_id']}?mode=json"
    if kind == "workday":
        return (
            f"https://{target['host']}/wday/cxs/{target['tenant']}/{target['site']}"
            f"/job/{target['job_path']}"
        )
    if kind == "smartrecruiters":
        return (
            f"https://api.smartrecruiters.com/v1/companies/{target['company']}/postings/"
            f"{target['job_id']}"
        )
    return ""


_API_LABEL = {
    "ashby": "Ashby",
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "workday": "Workday",
    "smartrecruiters": "SmartRecruiters",
}


def _api_json(url: str, get: Callable[[str], Any]) -> tuple[Optional[int], Any]:
    """(status, parsed JSON or None). Network errors give (None, None)."""
    try:
        r = get(url)
    except Exception as e:
        logger.info("posting_check: API fetch failed %s: %s", url[:160], e)
        return None, None
    status = _status(r)
    if status != 200:
        return status, None
    try:
        return 200, json.loads(_body_text(r))
    except (ValueError, TypeError):
        return 200, None


def _question_texts(items: Any) -> list[str]:
    out: list[str] = []
    if not isinstance(items, (list, tuple)):
        return out
    for q in items:
        label = ""
        if isinstance(q, str):
            label = q
        elif isinstance(q, dict):
            for key in ("label", "title", "question", "name", "text"):
                v = q.get(key)
                if isinstance(v, str) and v.strip():
                    label = v.strip()
                    break
        label = re.sub(r"\s+", " ", label).strip()
        if label and label not in out:
            out.append(label[:300])
        if len(out) >= 60:
            break
    return out


def _html_or_text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    return html_to_text(value).strip()


def _normalize_employment(value: Any) -> str:
    return jsonld._employment_type(value) or ""


def _api_filled(kind: str, target: dict[str, Any], status: int, data: Any, page: EmployerPage) -> bool:
    """Fill ``page`` from an API response. True when the API answered about the job."""
    label = _API_LABEL.get(kind, kind)
    if kind == "ashby":
        jobs = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(jobs, list):
            return False
        job = next(
            (j for j in jobs if isinstance(j, dict) and str(j.get("id")) == str(target["job_id"])),
            None,
        )
        if job is None:
            if not jobs:
                return False  # empty board: do not call a job missing on that alone
            page.closed = ClosedEvidence(
                "missing_from_api", f"{label} public job API does not list job {target['job_id']}"
            )
            return True
        page.source = page.api = "ashby_api"
        page.status = status
        page.title = str(job.get("title") or "")
        loc_parts = [str(job.get("location") or "").strip()]
        for sec in job.get("secondaryLocations") or []:
            if isinstance(sec, dict):
                loc_parts.append(str(sec.get("location") or sec.get("name") or "").strip())
            elif isinstance(sec, str):
                loc_parts.append(sec.strip())
        page.location = "; ".join(p for p in loc_parts if p)
        page.employment_type = _normalize_employment(job.get("employmentType"))
        page.remote = "remote" if (job.get("isRemote") or str(job.get("workplaceType") or "").lower() == "remote") else ""
        page.description = (
            str(job.get("descriptionPlain") or "").strip()
            or _html_or_text(job.get("descriptionHtml"))
        )
        page.questions = _question_texts(job.get("customQuestions") or job.get("questions"))
        page.readable = bool(page.description or page.page_text or page.title)
        return True

    if kind == "greenhouse":
        if not isinstance(data, dict) or not (data.get("title") or data.get("content")):
            return False
        page.source = page.api = "greenhouse_api"
        page.status = status
        page.title = str(data.get("title") or "")
        loc = data.get("location")
        page.location = str(loc.get("name") or "") if isinstance(loc, dict) else str(loc or "")
        page.description = _html_or_text(data.get("content"))
        page.questions = _question_texts(data.get("questions"))
        page.readable = bool(page.description or page.title)
        return True

    if kind == "lever":
        if not isinstance(data, dict) or not (data.get("text") or data.get("descriptionPlain")):
            return False
        page.source = page.api = "lever_api"
        page.status = status
        page.title = str(data.get("text") or "")
        cats = data.get("categories") if isinstance(data.get("categories"), dict) else {}
        page.location = str(cats.get("location") or "")
        page.employment_type = _normalize_employment(cats.get("commitment"))
        page.remote = "remote" if str(data.get("workplaceType") or "").lower() == "remote" else ""
        parts = [str(data.get("descriptionPlain") or data.get("description") or "")]
        for item in data.get("lists") or []:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or ""))
                parts.append(_html_or_text(item.get("content")))
        page.description = "\n\n".join(p for p in parts if p and p.strip()).strip()
        page.questions = _question_texts(data.get("questions"))
        page.readable = bool(page.description or page.title)
        return True

    if kind == "workday":
        info = data.get("jobPostingInfo") if isinstance(data, dict) else None
        if not isinstance(info, dict) or not (info.get("title") or info.get("jobDescription")):
            return False
        page.source = page.api = "workday_api"
        page.status = status
        page.title = str(info.get("title") or "")
        locs = [str(info.get("location") or "").strip()]
        for extra in info.get("additionalLocations") or []:
            locs.append(str(extra.get("descriptor") if isinstance(extra, dict) else extra).strip())
        page.location = "; ".join(p for p in locs if p)
        page.employment_type = _normalize_employment(info.get("timeType"))
        page.remote = "remote" if str(info.get("remoteType") or "").lower() == "remote" else ""
        page.description = _html_or_text(info.get("jobDescription"))
        if info.get("canApply") is False:
            page.closed = ClosedEvidence(
                "missing_from_api", "Workday public job API says canApply is false"
            )
        page.readable = bool(page.description or page.title)
        return True

    if kind == "smartrecruiters":
        if not isinstance(data, dict) or not (data.get("name") or data.get("jobAd")):
            return False
        page.source = page.api = "smartrecruiters_api"
        page.status = status
        page.title = str(data.get("name") or "")
        loc = data.get("location") if isinstance(data.get("location"), dict) else {}
        page.location = ", ".join(str(loc.get(k) or "") for k in ("city", "region", "country")).strip(", ")
        page.remote = "remote" if loc.get("remote") else ""
        emp = data.get("typeOfEmployment") if isinstance(data.get("typeOfEmployment"), dict) else {}
        page.employment_type = _normalize_employment(emp.get("label"))
        job_ad = data.get("jobAd") if isinstance(data.get("jobAd"), dict) else {}
        sections = job_ad.get("sections") if isinstance(job_ad.get("sections"), dict) else {}
        parts = []
        if isinstance(sections, dict):
            for sec in sections.values():
                if isinstance(sec, dict):
                    title = str(sec.get("title") or "")
                    body = _html_or_text(sec.get("text"))
                    if body:
                        parts.append(f"{title}\n{body}" if title else body)
        page.description = "\n\n".join(parts).strip()
        if data.get("active") is False:
            page.closed = ClosedEvidence(
                "missing_from_api", "SmartRecruiters public job API says the posting is inactive"
            )
        page.questions = _question_texts(data.get("questions"))
        page.readable = bool(page.description or page.title)
        return True

    return False


def _try_public_api(url: str, get: Callable[[str], Any], page: EmployerPage) -> bool:
    """Use the public job JSON when the URL belongs to a known ATS. True = done."""
    target = _ats_target(url)
    if not target:
        return False
    api_url = _api_url(target)
    if not api_url:
        return False
    status, data = _api_json(api_url, get)
    kind = target["kind"]
    if status == 404:
        page.source = page.api = f"{kind}_api"
        page.status = 404
        page.closed = ClosedEvidence(
            "missing_from_api",
            f"{_API_LABEL.get(kind, kind)} public job API answered HTTP 404 for job "
            f"{target.get('job_id') or target.get('job_path') or ''}",
        )
        return True
    if status != 200 or data is None:
        return False  # API unavailable / blocked / odd shape: fall back to the HTML page
    if _api_filled(kind, target, status, data, page):
        return True
    return False


# ---------------------------------------------------------------------------
# HTML page read
# ---------------------------------------------------------------------------


def _read_html(url: str, get: Callable[[str], Any], today: date, page: EmployerPage) -> EmployerPage:
    try:
        r = get(url)
    except Exception as e:
        page.error = f"fetch_failed: {e}"
        return page
    status = _status(r)
    page.status = status
    if status in (404, 410):
        page.closed = ClosedEvidence(
            f"http_{status}", f"employer page answered HTTP {status}"
        )
        return page
    if status != 200:
        page.error = f"http_{status}"
        return page

    body = _body_text(r)
    final = _final_url(r, url)
    page.final_url = final
    sj = jsonld.structured_from_html(body)
    text, title = page_fetch._page_text_and_title(body)
    text = (text or "").strip()
    if len(text) > MAX_PAGE_TEXT_CHARS:
        text = text[:MAX_PAGE_TEXT_CHARS].rstrip() + " [...]"
    page.page_text = text

    if sj is not None:
        page.source = "jsonld"
        page.title = sj.title or title or ""
        page.company = sj.company or ""
        page.location = sj.location or ""
        page.employment_type = sj.employment_type or ""
        page.remote = "remote" if sj.remote else ""
        page.applicant_locations = sj.applicant_locations or ""
        page.valid_through = sj.valid_through or ""
        page.description = (sj.description or "").strip()
    else:
        page.source = "html"
        page.title = title or ""

    if len(page.description) > MAX_DESCRIPTION_CHARS:
        page.description = page.description[:MAX_DESCRIPTION_CHARS].rstrip() + " [...]"

    try:
        redirected = page_fetch._redirected_away(url, final)
    except Exception:
        redirected = False

    valid_expired = valid_through_expired(page.valid_through, today)
    phrase = page_closed_phrase(text) or (
        page_closed_phrase(page.description) if page.description else None
    )

    if redirected:
        # A redirect to a general careers page is not enough on its own: a second sign
        # (a closed phrase, an introduced error= flag, or an expired validThrough) is required.
        final_error = "error" in parse_qs(urlsplit(final).query, keep_blank_values=True)
        req_error = "error" in parse_qs(urlsplit(url).query, keep_blank_values=True)
        if phrase:
            page.closed = ClosedEvidence(
                "redirect_closed",
                f'redirected to {final} and page says "{phrase}"',
            )
        elif final_error and not req_error:
            page.closed = ClosedEvidence(
                "redirect_error", f"redirected to an error page ({final})"
            )
        elif valid_expired:
            page.closed = ClosedEvidence(
                "valid_through_expired",
                f"JSON-LD validThrough {page.valid_through} has passed (redirected to {final})",
            )
        else:
            page.error = "redirected_away"
        return page

    if valid_expired:
        page.closed = ClosedEvidence(
            "valid_through_expired", f"JSON-LD validThrough {page.valid_through} has passed"
        )
        return page
    if phrase:
        code = "page_filled" if "filled" in phrase else "page_closed"
        page.closed = ClosedEvidence(code, f'employer page says "{phrase}"')
        return page

    if len(page.description) < MIN_BODY_CHARS and len(text) < MIN_BODY_CHARS and not (
        sj is not None and sj.is_complete()
    ):
        page.error = "empty_page"  # JS shell / no readable posting: never closed
        return page
    if not page.description:
        page.description = text[:MAX_DESCRIPTION_CHARS].rstrip()
    page.readable = True
    return page


# ---------------------------------------------------------------------------
# LinkedIn guest read (for a jobfound-rewritten LinkedIn link)
# ---------------------------------------------------------------------------


def _read_linkedin_guest(
    url: str, page: EmployerPage, guest_fetch: Optional[Callable[[str], Any]] = None
) -> EmployerPage:
    fetch = guest_fetch or linkedin_guest.fetch_guest_posting
    try:
        guest = fetch(url)
    except Exception as e:
        page.error = f"fetch_failed: {e}"
        return page
    if guest is None:
        page.error = "linkedin_guest_unavailable"
        return page
    page.source = page.api = "linkedin_guest"
    page.status = 200
    page.title = guest.title or ""
    page.company = guest.company or ""
    page.location = guest.location or ""
    page.employment_type = guest.employment_type or ""
    page.description = (guest.description or "").strip()
    sj = getattr(guest, "structured", None)
    if sj is not None:
        page.applicant_locations = sj.applicant_locations or ""
        page.valid_through = sj.valid_through or ""
        page.remote = "remote" if sj.remote else ""
        if not page.description:
            page.description = (sj.description or "").strip()
    if getattr(guest, "closed", False):
        page.closed = ClosedEvidence(
            "linkedin_closed", 'LinkedIn says "no longer accepting applications"'
        )
        return page
    page.readable = bool(page.description or page.title)
    if not page.readable:
        page.error = "linkedin_guest_empty"
    return page


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def read_employer_page(
    url: str,
    *,
    get: Optional[Callable[[str], Any]] = None,
    today: Optional[date] = None,
    guest_fetch: Optional[Callable[[str], Any]] = None,
) -> EmployerPage:
    """Read the employer's own posting: JSON-LD, page text, public ATS job JSON.

    Reuses module 2's readers. Never raises for a network/parse failure: an
    unreadable page comes back with ``readable=False`` and ``error`` set, and
    ``closed=None`` unless there is proof (404/410, closed wording, expired
    validThrough, missing from the public job API).
    """
    get = get or _default_get
    today = today or date.today()
    page = EmployerPage(url=str(url or ""), fetched_at=datetime.utcnow().isoformat(timespec="seconds"))
    if not str(url or "").strip():
        page.error = "no url"
        return page
    try:
        if page_fetch.is_linkedin_url(url):
            page = _read_linkedin_guest(url, page, guest_fetch=guest_fetch)
            if page.error:
                _clear_content(page)
            return page

        # Public job JSON first when the URL names a known ATS; a 404 / missing job there
        # is proof of closure, while an unavailable/blocked API falls through to HTML.
        if _try_public_api(url, get, page):
            return page
        # Reset any partial API fill before the HTML read (page.source/api only set on success).
        if not page.closed:
            page.source = page.api = ""
        page = _read_html(url, get, today, page)
    except Exception as e:  # a malformed URL or parser failure is never "closed"
        logger.info("posting_check: read failed %s: %s", str(url)[:160], e)
        page.readable = False
        page.error = f"fetch_failed: {e}"
        page.closed = None
        _clear_content(page)
        return page
    if page.error:
        _clear_content(page)
    return page


@dataclass
class PostingCheck:
    """The liveness verdict for one posting URL."""

    closed: bool = False
    evidence: str = ""
    checked: bool = False
    reason: str = ""
    page: Optional[EmployerPage] = None
    code: str = ""

    @property
    def should_skip(self) -> bool:
        return self.closed and self.checked


def check_posting(
    url: str,
    *,
    get: Optional[Callable[[str], Any]] = None,
    today: Optional[date] = None,
    stored_valid_through: Optional[str] = None,
    guest_fetch: Optional[Callable[[str], Any]] = None,
) -> PostingCheck:
    """Is this posting provably closed? Unknown/unreadable is never closed."""
    today = today or date.today()
    get = get or _default_get

    # A JSON-LD validThrough already saved on the row needs no request.
    if stored_valid_through and valid_through_expired(stored_valid_through, today):
        ev = ClosedEvidence(
            "valid_through_expired", f"JSON-LD validThrough {stored_valid_through} has passed"
        )
        return PostingCheck(closed=True, evidence=ev.record(), checked=True, reason=ev.detail, code=ev.code)

    if page_fetch.is_linkedin_url(url):
        try:
            r = get(url)
        except Exception as e:
            return PostingCheck(closed=False, checked=False, reason=f"fetch failed: {e}")
        status = _status(r)
        if status != 200:
            # LinkedIn serves 404/410/999 to bots on live postings: never closed on status alone.
            return PostingCheck(closed=False, checked=False, reason=f"http {status}")
        raw = _body_text(r)
        text = _strip_markup(raw).lower()
        if len(text) < 500 or "linkedin" not in text or "job" not in text:
            return PostingCheck(closed=False, checked=False, reason="page doesn't look like a job posting")
        phrase = _first_phrase(text, LINKEDIN_CLOSED_PHRASES)
        if phrase:
            ev = ClosedEvidence("linkedin_closed", f'LinkedIn page says "{phrase}"')
            return PostingCheck(closed=True, evidence=ev.record(), checked=True, reason=ev.detail, code=ev.code)
        return PostingCheck(closed=False, checked=True, reason="no closed marker found")

    try:
        page = read_employer_page(url, get=get, today=today, guest_fetch=guest_fetch)
    except Exception as e:
        return PostingCheck(closed=False, checked=False, reason=f"fetch failed: {e}")
    if page.closed:
        return PostingCheck(
            closed=True, evidence=page.closed.record(), checked=True,
            reason=page.closed.detail, page=page, code=page.closed.code,
        )
    checked = page.status is not None and page.status < 500
    return PostingCheck(
        closed=False, checked=checked, reason=page.error or "no closed marker found", page=page
    )


def page_restriction_evidence(
    page: Optional[EmployerPage], *, home_country: str = "India"
) -> Optional[str]:
    """High-precision location restriction from a page's own text (never location alone).

    Application questions are deliberately not scanned here; the model sees them
    in the employer_page bundle and judges their wording and context.
    """
    if page is None:
        return None
    text = "\n".join(p for p in (page.description, page.page_text) if p)
    return location_rules.cheap_restriction(
        text=text,
        applicant_location_requirements=page.applicant_locations or None,
        home_country=home_country,
    )
