"""The Gmail searches that fetch likely-employer mail, never the whole inbox.

`build_queries(session_or_jobs, since)` returns the exact query strings the
runner sends. The first is the shared one (ATS vendors, LinkedIn application
mail, reply-shaped subjects); the rest each list a batch of applied companies'
brand words in a `from:(...)` filter, so no single query gets too long. The
runner unions the results by message id.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Iterable

from module4 import otp_lookup as otp
from module5.match import job_info

BRAND_BATCH = 25

ATS_SENDERS = (
    "greenhouse.io", "greenhouse-mail.io", "lever.co", "hire.lever.co",
    "ashbyhq.com", "myworkday.com", "myworkdayjobs.com", "workday.com",
    "smartrecruiters.com", "icims.com", "workablemail.com", "workable.com",
    "taleo.net", "successfactors", "jobvite.com", "breezy.hr", "recruitee.com",
    "teamtailor", "personio",
)
REPLY_SUBJECTS = (
    "your application", "thank you for applying", "thanks for applying",
    "application received", "interview", "assessment", "next steps",
    "candidacy", "offer letter",
)
# LinkedIn job-alert digests are never replies.
EXCLUDED_SENDERS = ("jobalerts-noreply", "jobs-listings")


def _quote(term: str) -> str:
    return f'"{term}"' if " " in term else term


def _common() -> str:
    excl = " ".join(f"-from:{s}" for s in EXCLUDED_SENDERS)
    return f"-in:sent -in:chats -in:drafts {excl}"


def base_query(since: datetime) -> str:
    senders = " OR ".join(ATS_SENDERS)
    subjects = " OR ".join(f'"{s}"' if " " in s else s for s in REPLY_SUBJECTS)
    return (
        f"after:{since:%Y/%m/%d} {_common()} "
        f"(from:({senders}) "
        f'OR (from:linkedin.com subject:("your application" OR "your update from")) '
        f"OR subject:({subjects}))"
    )


def _applied_rows(session_or_jobs) -> list:
    if hasattr(session_or_jobs, "query"):
        from db.models import JobModel

        return session_or_jobs.query(JobModel).filter(JobModel.applied == True).all()  # noqa: E712
    return list(session_or_jobs)


def brand_words(rows: Iterable) -> list[str]:
    """Distinct brand phrases and ATS tenants of the applied companies."""
    seen: dict[str, None] = {}
    for row in rows:
        info = job_info(row)
        if info is None:
            continue
        for term in (*info.brands, *info.tenants):
            seen.setdefault(term, None)
    # Mail-provider and job-board names would pull in the whole inbox.
    skip = {d.split(".")[0] for d in otp.JOB_BOARD_DOMAINS}
    return [t for t in seen if t not in skip]


def build_queries(session_or_jobs, since: datetime) -> list[str]:
    rows = _applied_rows(session_or_jobs)
    queries = [base_query(since)]
    words = brand_words(rows)
    for i in range(0, len(words), BRAND_BATCH):
        batch = " OR ".join(_quote(w) for w in words[i : i + BRAND_BATCH])
        queries.append(f"after:{since:%Y/%m/%d} {_common()} from:({batch})")
    return queries


def since_for(now: datetime, days: int) -> datetime:
    return now - timedelta(days=days)
