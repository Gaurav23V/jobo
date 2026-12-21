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

Only CONFIDENT rows change an outcome: a row flagged `needs_review` (low match
confidence, or low class confidence the LLM did not resolve, or unmatched) is
shown in the "needs a look" list but never flips a job's outcome or counts in the
funnel, so one newsletter cannot turn a rejection into an interview.

Saved rows keep no mail text, so two paths re-read mail through the source's
`get()` by saved id: `rebuild=True` (after the rules or matcher changed) redoes
EVERY saved row, and every normal run retries unmatched reply-looking rows that
now match a job on their saved sender and subject (a confirmation saved before
its job counted as applied gets attached later), at most UNMATCHED_RETRY_CAP per
run. Newsletters, codes (`other`) and mail that still matches nothing are never
re-read.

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
from sqlalchemy import and_, or_
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from db.models import JobModel, JobReplyModel
from module5.classify import CATEGORIES, PRECEDENCE, SUBSTANTIVE, Classification, classify
from module5.mail_source import MailSource, ReadOnlyViolation, ReplyMail
from module5.match import JobInfo, job_info, match_mail, submission_time, to_utc_naive
from module5.query import applied_rows, plan_queries

logger = logging.getLogger(__name__)

DEFAULT_LLM_MAX = 20
SUBJECT_MAX = 300
# Unmatched reply-looking rows re-read per normal run (see module docstring).
UNMATCHED_RETRY_CAP = 25
# Listing ids is cheap; `max_messages` caps the (expensive) reads. Listing deeper
# than the read cap lets repeated runs work through a backlog newest-first.
LIST_CAP = 5000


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
    reprocessed: int = 0  # saved rows re-read (rebuild, or unmatched retry)
    rematched: int = 0  # of those, unmatched rows that now match a job
    duplicates: int = 0  # recorded by a concurrent run while this one worked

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
        if self.reprocessed:
            extra.append(
                f"re-read {self.reprocessed} saved mail(s), {self.rematched} newly matched"
            )
        if self.duplicates:
            extra.append(f"{self.duplicates} recorded meanwhile by another run")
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


CANCELLED_INTERVIEW_RULE = "interview cancelled"


def _needs_review(
    job_id, category, class_conf, classifier, match_conf, weak_signal=False, rule=""
) -> int:
    """Flag only what a person could act on: a substantive-looking reply.

    (a) unmatched with a substantive class, at any confidence (except a bare
        "interview"/"assessment" word, which newsletters use);
    (b) matched, substantive, but the classifier is unsure (and no LLM resolved it);
    (c) matched, substantive, but the match is a guess.
    A confirmation (`received`) or `other` is never flagged, however unsure, with
    one exception: a MATCHED mail the rules read as a cancelled interview with no new
    time (not a rejection, not an invitation, but a person should look).
    """
    if category == "other":
        return int(
            job_id is not None
            and class_conf == "low"
            and classifier != "llm"
            and rule.startswith(CANCELLED_INTERVIEW_RULE)
        )
    if category not in SUBSTANTIVE:
        return 0
    if job_id is None:
        return 0 if weak_signal else 1
    if class_conf == "low" and classifier != "llm":
        return 1
    return int(match_conf == "low")


def confident_clause():
    """job_replies rows allowed to set an outcome / count in the funnel: matched,
    not flagged, match not a guess, class sure (or resolved by the LLM)."""
    return and_(
        JobReplyModel.job_id.isnot(None),
        JobReplyModel.needs_review == 0,
        JobReplyModel.match_confidence != "low",
        or_(JobReplyModel.class_confidence == "high", JobReplyModel.classifier == "llm"),
    )


def confirmed_job_ids(session: Session, exclude: set[str] = frozenset()) -> set[int]:
    """Jobs that already have a (confident) confirmation recorded."""
    q = session.query(JobReplyModel.job_id, JobReplyModel.message_id).filter(
        JobReplyModel.category == "received", confident_clause()
    )
    return {jid for jid, mid in q if mid not in exclude}


def _analyse(
    mail: ReplyMail,
    infos: list[JobInfo],
    by_id: dict[int, JobInfo],
    *,
    now: datetime,
    days: int | None,
    llm_budget: list[int],
    summary: TrackSummary,
    confirmed: set[int],
    prior: JobReplyModel | None = None,
) -> dict:
    """Classify + match one mail -> the job_replies column values (no recorded_at)."""
    if mail.is_own_mail:
        cls = Classification("other", "high", "own mail")
        job_id, match_conf, match_reason = None, None, "own mail (sent/draft)"
    else:
        cls = classify(mail.subject, mail.text, mail.from_hdr)
        res = match_mail(
            mail, infos, now=now, days=days,
            is_confirmation=cls.category == "received", confirmed_ids=confirmed,
        )
        job_id, match_conf, match_reason = res.job_id, res.confidence, res.reason
        if res.job_id is None:
            match_conf = None

    category, classifier = cls.category, "rules"
    if cls.confidence == "low" and prior is not None and prior.classifier == "llm":
        # The LLM was asked about exactly this kind of mail before: keep its answer
        # rather than throw it away (and pay again) on a rebuild.
        category, classifier = prior.category, "llm"
    elif cls.confidence == "low" and job_id is not None and llm_budget[0] > 0:
        llm_budget[0] -= 1
        info = by_id[job_id]
        verdict = _llm_classify(mail, info.company, info.title)
        if verdict is not None:
            category, classifier = verdict[0], "llm"
            summary.llm_used += 1

    return {
        "thread_id": mail.thread_id or None,
        "job_id": job_id,
        "received_at": to_utc_naive(mail.received_at),
        "from_addr": parseaddr(mail.from_hdr)[1].lower() or None,
        "subject": (mail.subject or "")[:SUBJECT_MAX],
        "category": category,
        "classifier": classifier,
        "class_confidence": cls.confidence,
        "match_confidence": match_conf,
        "match_reason": match_reason,
        "needs_review": _needs_review(
            job_id, category, cls.confidence, classifier, match_conf, cls.weak_signal, cls.rule
        ),
    }


def _note_confirmation(values: dict, confirmed: set[int]) -> None:
    """One confirmation per application: later mails look elsewhere."""
    if (
        values["category"] == "received"
        and values["job_id"] is not None
        and values["needs_review"] == 0
        and values["match_confidence"] != "low"
        and (values["class_confidence"] == "high" or values["classifier"] == "llm")
    ):
        confirmed.add(values["job_id"])


def _insert_reply(session: Session, message_id: str, values: dict, now: datetime) -> bool:
    """INSERT OR IGNORE: False when another run recorded this id first."""
    stmt = (
        sqlite_insert(JobReplyModel.__table__)
        .values(message_id=message_id, recorded_at=now, **values)
        .on_conflict_do_nothing(index_elements=["message_id"])
    )
    return session.execute(stmt).rowcount == 1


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
    confirmed: set[int],
) -> bool:
    values = _analyse(
        mail, infos, by_id, now=now, days=days, llm_budget=llm_budget,
        summary=summary, confirmed=confirmed,
    )
    if not _insert_reply(session, mail.message_id, values, now):
        summary.duplicates += 1
        return False
    _note_confirmation(values, confirmed)
    summary.new += 1
    cat = values["category"]
    summary.per_category[cat] = summary.per_category.get(cat, 0) + 1
    if values["job_id"] is not None:
        summary.matched += 1
    elif values["needs_review"]:
        summary.unmatched_flagged += 1
    return True


def _reprocess(
    session: Session,
    source: MailSource,
    saved: list[JobReplyModel],
    infos: list[JobInfo],
    by_id: dict[int, JobInfo],
    *,
    now: datetime,
    days: int,
    llm_budget: list[int],
    summary: TrackSummary,
    confirmed: set[int],
) -> None:
    """Re-read saved rows by id, re-classify and re-match them, update in place."""
    for row in saved:
        try:
            mail = source.get(row.message_id)
        except ReadOnlyViolation:
            raise
        except Exception as e:
            logger.warning("reply tracking: could not re-read %s: %s", row.message_id, e)
            summary.fetch_errors += 1
            continue
        if mail is None:  # deleted from the mailbox / absent from the dump: keep as is
            continue
        # Saved mail is re-matched without the --days window (a rebuild must not
        # unlink mail older than the window); the after-submission check still applies.
        values = _analyse(
            mail, infos, by_id, now=now, days=None,
            llm_budget=llm_budget, summary=summary, confirmed=confirmed, prior=row,
        )
        was_unmatched = row.job_id is None
        for key, val in values.items():
            setattr(row, key, val)
        _note_confirmation(values, confirmed)
        summary.reprocessed += 1
        if was_unmatched and row.job_id is not None:
            summary.rematched += 1


def _all_saved(session: Session, page: int = 500) -> list[JobReplyModel]:
    rows: list[JobReplyModel] = []
    while True:
        chunk = (
            session.query(JobReplyModel)
            .order_by(JobReplyModel.received_at, JobReplyModel.message_id)
            .offset(len(rows))
            .limit(page)
            .all()
        )
        if not chunk:
            return rows
        rows.extend(chunk)


def _retry_candidates(
    session: Session, infos: list[JobInfo], now: datetime, days: int, since: datetime
) -> list[JobReplyModel]:
    """Saved unmatched reply-looking rows that could match a job NOW.

    Saved rows keep the sender address and subject but no body, so each is first
    tried against the applied jobs on those alone (free, no mailbox read); only a
    row that matches is re-read through the source, newest first, capped.
    """
    unmatched = (
        session.query(JobReplyModel)
        .filter(
            JobReplyModel.job_id.is_(None),
            JobReplyModel.category != "other",
            JobReplyModel.received_at >= since,
        )
        .order_by(JobReplyModel.received_at.desc(), JobReplyModel.message_id)
        .limit(2000)
        .all()
    )
    picked = []
    for row in unmatched:
        stub = ReplyMail(
            message_id=row.message_id, thread_id="", received_at=row.received_at,
            from_hdr=row.from_addr or "", to_hdr="", subject=row.subject or "", text="",
        )
        if match_mail(stub, infos, now=now, days=days).job_id is not None:
            picked.append(row)
            if len(picked) >= UNMATCHED_RETRY_CAP:
                break
    return picked


# -------------------------------------------------------------- outcomes


def compute_outcome(
    replies: list[tuple[datetime, str, str]],
) -> tuple[str | None, datetime | None, int]:
    """(outcome, outcome_at, reply_count) from [(received_at, category, message_id)].

    Deterministic: ties on time break by precedence, then message id. Callers pass
    only confident rows (see recompute_outcomes).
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
    session: Session,
    rows: list[JobModel],
    *,
    no_reply_weeks: int,
    now: datetime,
    since: datetime | None = None,
) -> int:
    """Rewrite every applied job's reply columns from job_replies. Returns the
    number of jobs newly marked no_reply.

    Only rows that are not flagged `needs_review` count. A job submitted before
    `since` (the search window) is never marked no_reply: its mail was never
    searched, so silence proves nothing; it keeps what it had.
    """
    by_job: dict[int, list[tuple[datetime, str, str]]] = {}
    for jid, at, cat, mid in session.query(
        JobReplyModel.job_id,
        JobReplyModel.received_at,
        JobReplyModel.category,
        JobReplyModel.message_id,
    ).filter(confident_clause()):
        by_job.setdefault(jid, []).append((at, cat, mid))

    cutoff = now - timedelta(weeks=no_reply_weeks)
    marked = 0
    for row in rows:
        outcome, at, count = compute_outcome(by_job.get(row.id, []))
        sub = submission_time(row)
        if outcome in (None, "received") and sub is not None and sub < cutoff:
            if since is not None and sub < since:
                # Outside the window: leave an earlier no_reply as it was.
                if row.reply_outcome == "no_reply":
                    outcome, at = "no_reply", row.reply_outcome_at
            else:
                outcome, at = "no_reply", sub + timedelta(weeks=no_reply_weeks)
        if outcome == "no_reply" and row.reply_outcome != "no_reply":
            marked += 1
        row.reply_outcome = outcome
        row.reply_outcome_at = at
        row.reply_count = count
        row.reply_last_checked_at = now
    return marked


# ----------------------------------------------------------------- runner


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def run_queries(session: Session, now: datetime, days: int) -> list[str]:
    """The searches a run sends (and `--print-queries` prints): one code path."""
    return plan_queries(applied_rows(session), now, days)


def track_replies(
    session: Session,
    source: MailSource,
    *,
    days: int = 120,
    no_reply_weeks: int = 4,
    llm: bool = False,
    llm_max: int | None = None,
    max_messages: int = 1000,
    rebuild: bool = False,
    now: datetime | None = None,
) -> TrackSummary:
    now_utc = to_utc_naive(now) if now is not None else utc_now()
    since = now_utc - timedelta(days=days)
    summary = TrackSummary()

    rows = session.query(JobModel).filter(JobModel.applied == True).all()  # noqa: E712
    infos = [i for r in rows if (i := job_info(r)) is not None]
    by_id = {i.id: i for i in infos}

    if infos:
        queries = run_queries(session, now_utc, days)
        summary.queries = len(queries)
        llm_budget = [(llm_cap() if llm_max is None else llm_max) if llm else 0]
        common = {"now": now_utc, "days": days, "llm_budget": llm_budget, "summary": summary}

        # Saved rows first: all of them on a rebuild, else the newest few
        # unmatched reply-looking ones.
        if rebuild:
            # Oldest first, so "one confirmation per application" is assigned in
            # the order the mails arrived.
            # ALL saved rows (paged), however many: --max-messages caps mailbox
            # reads of new mail, not a rebuild of what is already saved.
            saved = _all_saved(session)
        else:
            saved = _retry_candidates(session, infos, now_utc, days, since)
        confirmed = confirmed_job_ids(session, exclude={r.message_id for r in saved})
        _reprocess(session, source, saved, infos, by_id, confirmed=confirmed, **common)
        session.flush()
        confirmed = confirmed_job_ids(session)

        listed: dict[str, None] = {}
        for q in queries:
            for mid in source.list_ids(q, max(max_messages, LIST_CAP)):
                listed.setdefault(mid, None)
        summary.fetched = len(listed)

        known = {mid for (mid,) in session.query(JobReplyModel.message_id)}
        fetched_mail: list[ReplyMail] = []
        for mid in listed:
            if mid in known:
                summary.skipped_known += 1
                continue
            if len(fetched_mail) >= max_messages:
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
            fetched_mail.append(mail)
        # Newest-first reading (so a cap keeps the newest), oldest-first recording.
        fetched_mail.sort(key=lambda m: (to_utc_naive(m.received_at), m.message_id))
        for mail in fetched_mail:
            _record_mail(session, mail, infos, by_id, confirmed=confirmed, **common)
        session.flush()

    summary.no_reply_marked = recompute_outcomes(
        session, rows, no_reply_weeks=no_reply_weeks, now=now_utc, since=since
    )
    session.commit()
    return summary
