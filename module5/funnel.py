"""The after-apply funnel: applied -> heard back -> assessment/interview/offer.

"Ever" counts come from the job_replies history, so a job rejected after an
interview still counts as interviewed. `rejected` and `no_reply` are the
latest outcome of the job.

`safe_reply_funnel` returns None when the reply columns or table do not exist
yet (an old database nobody has run `jobo replies` against), so callers like
`jobo funnel` and the run report never fail because of this section.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy import func, inspect
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from db.models import JobModel, JobReplyModel
from module5.classify import SUBSTANTIVE


def default_no_reply_weeks() -> int:
    try:
        return max(1, int(os.environ.get("JOBO_REPLY_NO_REPLY_WEEKS", "4")))
    except ValueError:
        return 4


@dataclass
class ReplyFunnel:
    applied: int = 0
    confirmed: int = 0  # ever received a confirmation
    heard_back: int = 0  # any substantive reply (rejection, interview, assessment, offer)
    assessment: int = 0
    interview: int = 0
    offer: int = 0
    rejected: int = 0  # latest outcome
    no_reply: int = 0  # latest outcome
    needs_look: int = 0  # flagged job_replies rows
    no_reply_weeks: int = 4
    checked: bool = True  # False: `jobo replies` has never run on this database

    def render(self) -> str:
        if not self.checked:
            return (
                f"replies: applied {self.applied} (not checked yet: run `jobo replies`)"
            )
        return (
            f"replies: applied {self.applied} -> heard back {self.heard_back} "
            f"-> interviews {self.interview} -> offers {self.offer} "
            f"(confirmed {self.confirmed}, rejected {self.rejected}, "
            f"assessments {self.assessment}, "
            f"no reply {self.no_reply_weeks}+ wks {self.no_reply}, "
            f"needs a look {self.needs_look})"
        )

    def to_json(self) -> dict:
        return asdict(self)


def reply_funnel(
    session: Session, since: datetime | None = None, *, no_reply_weeks: int | None = None
) -> ReplyFunnel:
    """Count applied jobs (submitted since `since`, local time) through the funnel."""
    q = session.query(JobModel).filter(JobModel.applied == True)  # noqa: E712
    if since is not None:
        q = q.filter(
            func.coalesce(JobModel.module4_submitted_at, JobModel.last_seen_at) >= since
        )
    rows = q.all()
    ids = {r.id for r in rows}

    ever: dict[int, set[str]] = {}
    # Confident rows only, the same ones that decide a job's outcome.
    from module5.tracker import confident_clause

    for jid, cat in session.query(JobReplyModel.job_id, JobReplyModel.category).filter(
        confident_clause()
    ):
        if jid in ids:
            ever.setdefault(jid, set()).add(cat)

    flagged = session.query(JobReplyModel).filter(JobReplyModel.needs_review == 1).count()
    checked = (
        session.query(JobReplyModel).first() is not None
        or any(r.reply_last_checked_at is not None for r in rows)
    )
    return ReplyFunnel(
        applied=len(rows),
        confirmed=sum(1 for c in ever.values() if "received" in c),
        heard_back=sum(1 for c in ever.values() if c & set(SUBSTANTIVE)),
        assessment=sum(1 for c in ever.values() if "assessment" in c),
        interview=sum(1 for c in ever.values() if "interview" in c),
        offer=sum(1 for c in ever.values() if "offer" in c),
        rejected=sum(1 for r in rows if r.reply_outcome == "rejected"),
        no_reply=sum(1 for r in rows if r.reply_outcome == "no_reply"),
        needs_look=flagged,
        no_reply_weeks=no_reply_weeks or default_no_reply_weeks(),
        checked=checked,
    )


REPLY_COLUMNS = {"reply_outcome", "reply_count", "reply_last_checked_at"}


def reply_schema_ready(session: Session) -> bool:
    """Do the reply table and jobs columns exist? Checked with the inspector so
    no failing query (and no rollback of the caller's pending work) is needed."""
    insp = inspect(session.connection())  # the session's own connection: no pool checkin
    if not insp.has_table("job_replies") or not insp.has_table("jobs"):
        return False
    return REPLY_COLUMNS <= {c["name"] for c in insp.get_columns("jobs")}


def safe_reply_funnel(
    session: Session, since: datetime | None = None, *, no_reply_weeks: int | None = None
) -> ReplyFunnel | None:
    """reply_funnel, or None when the columns/table are missing (old database)."""
    try:
        if not reply_schema_ready(session):
            return None
        return reply_funnel(session, since, no_reply_weeks=no_reply_weeks)
    except SQLAlchemyError:
        return None


def needs_look_rows(session: Session, limit: int = 15) -> list[JobReplyModel]:
    """Flagged mails, newest first."""
    return (
        session.query(JobReplyModel)
        .filter(JobReplyModel.needs_review == 1)
        .order_by(JobReplyModel.received_at.desc(), JobReplyModel.message_id)
        .limit(limit)
        .all()
    )
