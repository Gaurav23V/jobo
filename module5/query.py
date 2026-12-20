"""The Gmail searches that fetch likely-employer mail, never the whole inbox.

`build_queries(session_or_jobs, since)` returns the exact query strings the
runner sends. The first is the shared one (ATS vendors, assessment/scheduling
platforms, LinkedIn application mail, application-shaped subjects); the rest
each list a batch of applied companies' brand words in a `from:(...)` filter,
so no single query gets too long. The runner unions the results by message id.

Like module4/otp_lookup, the searches cover Spam (`in:anywhere -in:trash`):
employer mail from a new ATS domain is often filed there.

`plan_queries(rows, now, days)` is the ONE function that picks the brand words
and builds the queries; both the real run and `jobo replies --print-queries`
call it with the same rows, so what is printed is what is sent.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Iterable

from module4 import otp_lookup as otp
from module5.match import job_info, submission_time

BRAND_BATCH = 25
# Brand words only for applications this much older than the window start:
# an older application's reply could still land inside the window.
BRAND_LOOKBACK_DAYS = 90

ATS_SENDERS = (
    "greenhouse.io", "greenhouse-mail.io", "lever.co", "hire.lever.co",
    "ashbyhq.com", "myworkday.com", "myworkdayjobs.com", "workday.com",
    "smartrecruiters.com", "icims.com", "workablemail.com", "workable.com",
    "taleo.net", "successfactors", "jobvite.com", "breezy.hr", "recruitee.com",
    "teamtailor", "personio",
)
# Coding-test and scheduling platforms employers send invitations through.
PLATFORM_SENDERS = (
    "hackerrank.com", "codility.com", "codesignal.com", "testgorilla.com",
    "hackerearth.com", "mettl.com", "imocha.io", "calendly.com", "goodtime.io",
)
# Application-shaped phrases only: bare words like "interview" or "next steps"
# match newsletters and alerts. Company-specific mail is found by brand queries.
REPLY_SUBJECTS = (
    "your application", "thank you for applying", "thanks for applying",
    "application received", "thank you for your application",
    "application status", "application update", "interview invitation",
    "invitation to interview",
)
# LinkedIn job-alert digests are never replies.
EXCLUDED_SENDERS = ("jobalerts-noreply", "jobs-listings")

# Words that are also ordinary English or giant brands: a bare `from:data` would
# pull in a large part of the inbox. These never become bare `from:` terms;
# such companies are found through the ATS / application-phrase clauses.
COMMON_WORDS = frozenset({
    "one", "data", "meta", "apple", "amazon", "visa", "delta", "target", "square",
    "block", "scale", "notion", "open", "true", "google", "microsoft", "oracle",
    "adobe", "cisco", "intel", "stripe", "slack", "zoom", "uber", "lyft", "shell",
    "point", "base", "core", "link", "flow", "loop", "wave", "spark", "signal",
    "bridge", "atlas", "nova", "pulse", "forge", "cloud", "smart", "prime",
    "first", "next", "alpha", "beta", "omega", "apex", "bank", "pay", "health",
    "labs", "works", "group", "fusion", "vector", "matrix", "summit", "peak",
})
MIN_BRAND_LEN = 4


def _quote(term: str) -> str:
    return f'"{term}"' if " " in term else term


def _common() -> str:
    excl = " ".join(f"-from:{s}" for s in EXCLUDED_SENDERS)
    return f"in:anywhere -in:trash -in:sent -in:chats -in:drafts {excl}"


def base_query(since: datetime) -> str:
    senders = " OR ".join(ATS_SENDERS)
    platforms = " OR ".join(PLATFORM_SENDERS)
    subjects = " OR ".join(f'"{s}"' for s in REPLY_SUBJECTS)
    return (
        f"after:{since:%Y/%m/%d} {_common()} "
        f"(from:({senders}) OR from:({platforms}) "
        f'OR (from:linkedin.com subject:("your application" OR "your update from")) '
        f"OR subject:({subjects}))"
    )


def _generic_words() -> set[str]:
    return (
        set(COMMON_WORDS)
        | set(otp._GENERIC_LABELS)
        | set(otp._NOT_A_BRAND)
        | set(otp._COMPANY_STOPWORDS)
        | {d.split(".")[0] for d in otp.JOB_BOARD_DOMAINS}
    )


def is_safe_brand(term: str) -> bool:
    """May this brand phrase / tenant stand as a `from:` search term?"""
    words = term.split()
    generic = _generic_words()
    if not words:
        return False
    if len(words) == 1:
        return len(term) >= MIN_BRAND_LEN and term not in generic
    # A phrase is specific enough when one of its words is ("open data" is not).
    return any(len(w) >= MIN_BRAND_LEN and w not in generic for w in words)


def brand_words(rows: Iterable) -> list[str]:
    """Distinct, safe-to-search brand phrases and ATS tenants of applied jobs."""
    seen: dict[str, None] = {}
    for row in rows:
        info = job_info(row)
        if info is None:
            continue
        for term in (*info.brands, *info.tenants):
            if is_safe_brand(term):
                seen.setdefault(term, None)
    return list(seen)


# Only these columns are read, so planning works on an old database that has not
# been migrated yet, and never writes.
_PLAN_COLUMNS = (
    "id", "company_name", "job_title", "job_url", "module4_submitted_at", "last_seen_at",
)


def applied_rows(session) -> list:
    """Light rows (id, company, title, url, submitted, last seen) of applied jobs."""
    from db.models import JobModel

    cols = [getattr(JobModel, c) for c in _PLAN_COLUMNS]
    return session.query(*cols).filter(JobModel.applied == True).all()  # noqa: E712


def build_queries(session_or_jobs, since: datetime) -> list[str]:
    rows = (
        applied_rows(session_or_jobs)
        if hasattr(session_or_jobs, "query")
        else list(session_or_jobs)
    )
    queries = [base_query(since)]
    words = brand_words(rows)
    for i in range(0, len(words), BRAND_BATCH):
        batch = " OR ".join(_quote(w) for w in words[i : i + BRAND_BATCH])
        queries.append(f"after:{since:%Y/%m/%d} {_common()} from:({batch})")
    return queries


def plan_queries(rows, now: datetime, days: int) -> list[str]:
    """The searches for these applied jobs (`now` is naive UTC)."""
    since = now - timedelta(days=days)
    recent = [
        r
        for r in rows
        if (sub := submission_time(r)) is not None
        and sub >= since - timedelta(days=BRAND_LOOKBACK_DAYS)
    ]
    return build_queries(recent, since)
