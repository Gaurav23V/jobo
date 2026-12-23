"""Before scoring a job: is it closed, and what does the employer's own page say?

Sources that rewrite the posting (jobfound) are read from the employer's own
page / public job JSON first (module2/posting_check.py), so the fit call sees
the employer's text next to the board's summary. Every other row gets the
cheap liveness check (module4/preflight.py, which uses posting_check for
non-LinkedIn URLs). A closed posting is returned as evidence and never reaches
a model call. An unreadable employer page is NOT closed and NOT restricted:
the score uses what we have.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from module2 import posting_check
from module2.page_fetch import is_linkedin_url
from module4 import preflight

logger = logging.getLogger(__name__)

CACHE_TTL = timedelta(hours=24)


@dataclass
class PrepResult:
    closed_evidence: str = ""
    employer_page: Optional[dict] = None
    employer_fetched: bool = False


def metadata_dict(job) -> dict:
    try:
        meta = json.loads(getattr(job, "metadata_json", None) or "{}")
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def job_is_rewritten(job) -> bool:
    """True for a source that rewrites the employer's posting (jobfound)."""
    meta = metadata_dict(job)
    return (
        str(getattr(job, "source_platform", "") or "").lower() == "jobfound"
        or isinstance(meta.get("_jobfound"), dict)
    )


def stored_valid_through(job) -> Optional[str]:
    meta = metadata_dict(job)
    vt = meta.get("valid_through")
    if not vt:
        cached = meta.get("_employer_page")
        if isinstance(cached, dict):
            vt = cached.get("valid_through")
    return str(vt).strip() if vt else None


def valid_through_closed_evidence(job, today=None) -> str:
    """``posting_closed: ...`` when a saved JSON-LD validThrough has passed, else ""."""
    vt = stored_valid_through(job)
    if vt and posting_check.valid_through_expired(vt, today or datetime.utcnow().date()):
        return f"posting_closed: JSON-LD validThrough {vt} has passed"
    return ""


def _evidence(text: str) -> str:
    text = (text or "").strip()
    if not text:
        return "posting_closed"
    return text if text.startswith("posting_closed") else f"posting_closed: {text}"


def _cached_page_fresh(page: posting_check.EmployerPage) -> bool:
    """A readable page read in the last 24 hours may be reused for scoring."""
    if not page.readable:
        return False
    try:
        fetched = datetime.fromisoformat(page.fetched_at)
    except (TypeError, ValueError):
        return False
    return datetime.utcnow() - fetched <= CACHE_TTL


def prepare_job(
    job,
    *,
    today=None,
    get: Optional[Callable[[str], Any]] = None,
    guest_fetch: Optional[Callable[[str], Any]] = None,
    liveness=None,
) -> PrepResult:
    """Read the employer's page (rewritten sources) and check the posting is open.

    ``liveness`` overrides the module4.preflight.check_job_open call (tests).
    """
    liveness = liveness or preflight.check_job_open
    url = str(getattr(job, "job_url", "") or "")
    closed = valid_through_closed_evidence(job, today)
    if closed:
        return PrepResult(closed_evidence=closed)
    meta = metadata_dict(job)
    if job_is_rewritten(job):
        cached = meta.get("_employer_page")
        if isinstance(cached, dict):
            page = posting_check.EmployerPage.from_dict(cached)
            if page.closed:
                return PrepResult(closed_evidence=_evidence(page.closed_evidence), employer_page=cached)
            if _cached_page_fresh(page):
                return PrepResult(employer_page=cached)
        page = posting_check.read_employer_page(
            url, get=get, today=today, guest_fetch=guest_fetch
        )
        if page.closed:
            return PrepResult(
                closed_evidence=_evidence(page.closed_evidence),
                employer_page=page.to_dict(),
                employer_fetched=True,
            )
        # A LinkedIn guest fragment that could not be read falls back to the same
        # conservative LinkedIn page check module 4 uses (one more read, only on failure).
        try:
            linkedin = is_linkedin_url(url)
        except ValueError:
            linkedin = False
        if linkedin and (
            page.error == "linkedin_guest_unavailable"
            or str(page.error).startswith("fetch_failed")
        ):
            pf = liveness(url)
            if getattr(pf, "should_skip", False):
                return PrepResult(closed_evidence=_evidence(pf.reason), employer_page=page.to_dict(), employer_fetched=True)
        return PrepResult(employer_page=page.to_dict(), employer_fetched=True)

    pf = liveness(url)
    if getattr(pf, "should_skip", False):
        return PrepResult(closed_evidence=_evidence(pf.reason))
    return PrepResult()


def restriction_text(job, employer_page: Optional[dict] = None) -> str:
    """All posting text the cheap location rules may scan (never the bare location label)."""
    meta = metadata_dict(job)
    parts: list[str] = []
    for key in ("description_full", "description", "title", "job_title", "requirements", "benefits"):
        v = meta.get(key)
        if isinstance(v, str) and v.strip():
            parts.append(v)
    emp = employer_page if isinstance(employer_page, dict) else meta.get("_employer_page")
    if isinstance(emp, dict):
        for key in ("description", "page_text", "title", "applicant_locations"):
            v = emp.get(key)
            if isinstance(v, str) and v.strip():
                parts.append(v)
    # Application questions are shown to the model (in the employer_page bundle)
    # but never fed to the cheap code rules: a global role often asks "Are you
    # authorized to work in the United States?" without requiring it.
    return "\n".join(parts)


def applicant_location_requirements(job, employer_page: Optional[dict] = None) -> Optional[str]:
    meta = metadata_dict(job)
    emp = employer_page if isinstance(employer_page, dict) else meta.get("_employer_page")
    if isinstance(emp, dict):
        v = emp.get("applicant_locations")
        if v:
            return str(v)
    v = meta.get("applicant_location_requirements")
    return str(v) if v else None
