"""Read employer replies, match them to applied jobs, keep history and outcomes.

`track_replies` is idempotent. Every mail is recorded once in `job_replies`
(keyed by message id, matched or not); known ids are never fetched again. The
per-job outcome columns are then RECOMPUTED from that history, so reruns give
identical results and a later reply simply overrides an earlier outcome.

Outcome of a job = the latest (by received time) of its substantive replies
(rejected, interview, assessment, offer); `received` only when there is no
substantive reply; `other` mail never sets it. An applied job that was sent
more than N weeks ago and still has no outcome or only a confirmation becomes
`no_reply` (a real reply later overrides it).

Times are naive UTC here (mail times); see module5/match.py for the job side.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import Literal

from pydantic import BaseModel
from sqlalchemy.orm import Session

from db.models import JobModel, JobReplyModel
from module5.classify import CATEGORIES, PRECEDENCE, SUBSTANTIVE, Classification, classify
from module5.mail_source import MailSource, ReadOnlyViolation, ReplyMail
from module5.match import JobInfo, job_info, match_mail, submission_time, to_utc_naive
from module5.query import build_queries

logger = logging.getLogger(__name__)

DEFAULT_LLM_MAX = 20
SUBJECT_MAX = 300
# Brand words only for applications this much older than the window start:
# an older application's reply could still land inside the window.
BRAND_LOOKBACK_DAYS = 90


def llm_cap() -> int:
    try:
        return max(0, int(os.environ.get("JOBO_REPLY_LLM_MAX", DEFAULT_LLM_MAX)))
    except ValueError:
        return DEFAULT_LLM_MAX


@dataclass
class TrackSummary:
    fetched: int = 0  # distinct mail ids the searches listed
    new: int = 0  # recorded this run
    skipped_known: int = 0  # listed but already in job_replies
    matched: int = 0  # new mails matched to a job
    unmatched_flagged: int = 0  # new, unmatched, not 'other': needs a look
    per_category: dict[str, int] = field(default_factory=dict)
    llm_used: int = 0
    no_reply_marked: int = 0  # jobs newly marked no_reply
    queries: int = 0
    fetch_errors: int = 0

    def render(self) -> str:
        cats = ", ".join(
            f"{c} {self.per_category[c]}" for c in CATEGORIES if self.per_category.get(c)
        )
        lines = [
            f"replies: {self.queries} search(es), {self.fetched} mail(s) listed, "
            f"{self.new} new, {self.skipped_known} already known",
            f"  new mail: matched to a job {self.matched}, "
            f"unmatched needing a look {self.unmatched_flagged}"
            + (f"; by kind: {cats}" if cats else ""),
        ]
        extra = []
        if self.llm_used:
            extra.append(f"LLM second opinion on {self.llm_used}")
        if self.fetch_errors:
            extra.append(f"{self.fetch_errors} mail(s) could not be read")
        extra.append(f"newly marked no reply: {self.no_reply_marked}")
        lines.append("  " + "; ".join(extra))
        return "\n".join(lines)


# ----------------------------------------------------------------- LLM


class LlmVerdict(BaseModel):
    category: Literal["received", "rejected", "interview", "assessment", "offer", "other"]
    reason: str = ""


_LLM_SYSTEM = (
    "You label one email that an employer or hiring platform sent to a job applicant "
    "after they applied. Reply with the single best category: received (application "
    "confirmation only), rejected, interview (invitation to talk/schedule), assessment "
    "(coding test or take-home task to complete), offer (job offer), or other (anything "
    "else: verification codes, newsletters, job alerts, marketing). A conditional "
    "promise such as 'if shortlisted we will contact you' is only 'received'. "
    "Give a one-sentence reason."
)


def _llm_classify(mail: ReplyMail, company: str, title: str) -> tuple[str, str] | None:
    """(category, reason) from the LLM, or None on any error (keep the rules)."""
    try:
        from module3.llm import generate_structured

        user = (
            f"Job applied for: {title} at {company}\n"
            f"From: {mail.from_hdr}\nSubject: {mail.subject}\n\n{mail.text[:3000]}"
        )
        out = generate_structured(
            system_instruction=_LLM_SYSTEM, user_text=user, response_model=LlmVerdict
        )
        if out.category not in CATEGORIES:
            return None
        return out.category, out.reason
    except Exception as e:  # any LLM failure keeps the rule result
        logger.info("reply LLM fallback failed: %s", e)
        return None


# ------------------------------------------------------------- recording


def _needs_review(job_id, category, class_conf, classifier, match_conf) -> int:
    if category == "other" and class_conf == "high":
        return 0  # recognised noise (codes, digests), nothing to look at
    if job_id is None:
        return int(category != "other")
    if match_conf == "low":
        return 1
    return int(class_conf == "low" and classifier != "llm")


def _record_mail(
    session: Session,
    mail: ReplyMail,
    infos: list[JobInfo],
    by_id: dict[int, JobInfo],
    *,
    now: datetime,
    days: int,
    llm_budget: list[int],
    summary: TrackSummary,
) -> None:
    if mail.is_own_mail:
        cls = Classification("other", "high", "own mail")
        job_id, match_conf, match_reason = None, None, "own mail (sent/draft)"
    else:
        cls = classify(mail.subject, mail.text, mail.from_hdr)
        res = match_mail(mail, infos, now=now, days=days)
        job_id, match_conf, match_reason = res.job_id, res.confidence, res.reason
        if res.job_id is None:
            match_conf = None

    category, classifier = cls.category, "rules"
    if cls.confidence == "low" and job_id is not None and llm_budget[0] > 0:
        llm_budget[0] -= 1
        info = by_id[job_id]
        verdict = _llm_classify(mail, info.company, info.title)
        if verdict is not None:
            category, classifier = verdict[0], "llm"
            summary.llm_used += 1

    session.add(
        JobReplyModel(
            message_id=mail.message_id,
            thread_id=mail.thread_id or None,
            job_id=job_id,
            received_at=to_utc_naive(mail.received_at),
            from_addr=parseaddr(mail.from_hdr)[1].lower() or None,
            subject=(mail.subject or "")[:SUBJECT_MAX],
            category=category,
            classifier=classifier,
            class_confidence=cls.confidence,
            match_confidence=match_conf,
            match_reason=match_reason,
            needs_review=_needs_review(job_id, category, cls.confidence, classifier, match_conf),
            recorded_at=now,
        )
    )
    summary.new += 1
    summary.per_category[category] = summary.per_category.get(category, 0) + 1
    if job_id is not None:
        summary.matched += 1
    elif category != "other":
        summary.unmatched_flagged += 1


# -------------------------------------------------------------- outcomes


def compute_outcome(
    replies: list[tuple[datetime, str, str]],
) -> tuple[str | None, datetime | None, int]:
    """(outcome, outcome_at, reply_count) from [(received_at, category, message_id)].

    Deterministic: ties on time break by precedence, then message id.
    """
    counted = [r for r in replies if r[1] != "other"]
    rank = {c: i for i, c in enumerate(reversed(PRECEDENCE))}
    substantive = [r for r in counted if r[1] in SUBSTANTIVE]
    pool = substantive or [r for r in counted if r[1] == "received"]
    if not pool:
        return None, None, len(counted)
    at, cat, _mid = max(pool, key=lambda r: (r[0], rank[r[1]], r[2]))
    return cat, at, len(counted)


def recompute_outcomes(
    session: Session, rows: list[JobModel], *, no_reply_weeks: int, now: datetime
) -> int:
    """Rewrite every applied job's reply columns from job_replies. Returns the
    number of jobs newly marked no_reply."""
    by_job: dict[int, list[tuple[datetime, str, str]]] = {}
    for jid, at, cat, mid in session.query(
        JobReplyModel.job_id,
        JobReplyModel.received_at,
        JobReplyModel.category,
        JobReplyModel.message_id,
    ).filter(JobReplyModel.job_id.isnot(None)):
        by_job.setdefault(jid, []).append((at, cat, mid))

    cutoff = now - timedelta(weeks=no_reply_weeks)
    marked = 0
    for row in rows:
        outcome, at, count = compute_outcome(by_job.get(row.id, []))
        sub = submission_time(row)
        if outcome in (None, "received") and sub is not None and sub < cutoff:
            outcome, at = "no_reply", sub + timedelta(weeks=no_reply_weeks)
        if outcome == "no_reply" and row.reply_outcome != "no_reply":
            marked += 1
        row.reply_outcome = outcome
        row.reply_outcome_at = at
        row.reply_count = count
        row.reply_last_checked_at = now
    return marked


# ----------------------------------------------------------------- runner


def track_replies(
    session: Session,
    source: MailSource,
    *,
    days: int = 120,
    no_reply_weeks: int = 4,
    llm: bool = False,
    llm_max: int | None = None,
    max_messages: int = 1000,
    now: datetime | None = None,
) -> TrackSummary:
    now_utc = (
        to_utc_naive(now)
        if now is not None
        else datetime.now(timezone.utc).replace(tzinfo=None)
    )
    since = now_utc - timedelta(days=days)
    summary = TrackSummary()

    rows = session.query(JobModel).filter(JobModel.applied == True).all()  # noqa: E712
    infos = [i for r in rows if (i := job_info(r)) is not None]
    by_id = {i.id: i for i in infos}

    if infos:
        recent = [
            r
            for r in rows
            if (sub := submission_time(r)) is not None
            and sub >= since - timedelta(days=BRAND_LOOKBACK_DAYS)
        ]
        queries = build_queries(recent, since)
        summary.queries = len(queries)

        listed: dict[str, None] = {}
        for q in queries:
            for mid in source.list_ids(q, max_messages):
                listed.setdefault(mid, None)
        summary.fetched = len(listed)

        known = {mid for (mid,) in session.query(JobReplyModel.message_id)}
        llm_budget = [(llm_cap() if llm_max is None else llm_max) if llm else 0]
        for mid in listed:
            if mid in known:
                summary.skipped_known += 1
                continue
            if summary.new >= max_messages:
                break
            try:
                mail = source.get(mid)
            except ReadOnlyViolation:
                raise
            except Exception as e:
                logger.warning("reply tracking: could not read %s: %s", mid, e)
                summary.fetch_errors += 1
                continue
            if mail is None:
                summary.fetch_errors += 1
                continue
            _record_mail(
                session, mail, infos, by_id,
                now=now_utc, days=days, llm_budget=llm_budget, summary=summary,
            )
            known.add(mid)
        session.flush()

    summary.no_reply_marked = recompute_outcomes(
        session, rows, no_reply_weeks=no_reply_weeks, now=now_utc
    )
    session.commit()
    return summary
