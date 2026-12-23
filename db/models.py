from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text, func
from sqlalchemy.orm import declarative_base

Base = declarative_base()


@dataclass
class Job:
    job_url: str
    company_name: Optional[str] = None
    job_title: Optional[str] = None
    location: Optional[str] = None
    applied: bool = False
    referred_json: str = "[]"
    date_released: Optional[datetime] = None
    source_platform: Optional[str] = None
    first_seen_at: datetime = field(default_factory=datetime.utcnow)
    last_seen_at: datetime = field(default_factory=datetime.utcnow)
    metadata_json: str = "{}"
    module2_attempted: bool = False
    module2_enriched_at: Optional[datetime] = None
    module2_model: Optional[str] = None
    module2_last_error: Optional[str] = None
    should_apply: Optional[bool] = None
    module3_fit_score: Optional[int] = None
    module3_fit_reasoning: Optional[str] = None
    module3_highlighted_projects: Optional[str] = None
    module3_resume_pdf_path: Optional[str] = None
    module3_cover_pdf_path: Optional[str] = None
    id: Optional[int] = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "company_name": self.company_name,
            "job_title": self.job_title,
            "location": self.location,
            "applied": self.applied,
            "referred_json": self.referred_json,
            "date_released": self.date_released.isoformat()
            if self.date_released
            else None,
            "job_url": self.job_url,
            "source_platform": self.source_platform,
            "first_seen_at": self.first_seen_at.isoformat(),
            "last_seen_at": self.last_seen_at.isoformat(),
            "metadata_json": self.metadata_json,
            "module2_attempted": self.module2_attempted,
            "module2_enriched_at": self.module2_enriched_at.isoformat()
            if self.module2_enriched_at
            else None,
            "module2_model": self.module2_model,
            "module2_last_error": self.module2_last_error,
            "should_apply": self.should_apply,
            "module3_fit_score": self.module3_fit_score,
            "module3_fit_reasoning": self.module3_fit_reasoning,
            "module3_highlighted_projects": self.module3_highlighted_projects,
            "module3_resume_pdf_path": self.module3_resume_pdf_path,
            "module3_cover_pdf_path": self.module3_cover_pdf_path,
        }


class JobModel(Base):
    __tablename__ = "jobs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_name = Column(String, nullable=True)
    job_title = Column(String, nullable=True)
    location = Column(String, nullable=True)
    applied = Column(Boolean, nullable=False, default=False)
    referred_json = Column(Text, nullable=False, default="[]")
    date_released = Column(DateTime, nullable=True)
    job_url = Column(String, nullable=False)
    source_platform = Column(String, nullable=True)
    first_seen_at = Column(DateTime, nullable=False, default=func.now())
    last_seen_at = Column(DateTime, nullable=False, default=func.now())
    metadata_json = Column(Text, nullable=False, default="{}")
    module2_attempted = Column(Boolean, nullable=False, default=False)
    module2_enriched_at = Column(DateTime, nullable=True)
    module2_model = Column(String, nullable=True)
    module2_last_error = Column(Text, nullable=True)
    should_apply = Column(Boolean, nullable=True)
    module3_fit_score = Column(Integer, nullable=True)
    module3_fit_reasoning = Column(Text, nullable=True)
    module3_highlighted_projects = Column(Text, nullable=True)
    # Legacy, unused: the per-job resume an older jobo wrote. Kept so old databases and their
    # history stay intact; nothing reads or writes it. Every application uploads the one
    # final resume (policy/personal.py final_resume_path()).
    module3_resume_pdf_path = Column(Text, nullable=True)
    module3_cover_pdf_path = Column(Text, nullable=True)
    # The model that scored the job's fit (the subscription model, or the fallback
    # when the subscription was out of usage); written with module3_fit_score.
    module3_model = Column(String, nullable=True)
    module4_last_status = Column(String, nullable=True)
    # The model that ran the job's last apply attempt (opencode model id); written when the
    # outcome is stored. NULL for jobs applied before the column existed or never run by an agent.
    module4_model = Column(String, nullable=True)
    module4_submitted_at = Column(DateTime, nullable=True)
    module4_attempts = Column(Integer, nullable=False, default=0)
    # Terminal-but-not-applied: the listing is dead (closed / no longer
    # accepting). Kept SEPARATE from `applied` because a dead posting sent
    # nothing - conflating the two is what made `applied=1` overcount by 67
    # rows historically. `applied` means "an application exists for this job";
    # `module4_closed_at` means "stop queueing this job, nothing was sent".
    module4_closed_at = Column(DateTime, nullable=True)
    # Closed-set bucket derived from (applied, module4_last_status); see
    # module4/outcome_taxonomy.py. module4_last_status stays free text (the
    # human-readable reason); this column is what the funnel metric groups by.
    module4_outcome = Column(String, nullable=True)
    # Post-enrich rule filter (policy/job_filters.py, `jobo prefilter`): the
    # reason key when the row was dropped before triage, else NULL. A dropped
    # row also gets should_apply=False and a "prefilter: <reason>" note in
    # module3_fit_reasoning; module 3 never selects it.
    prefilter_reason = Column(String, nullable=True)
    # Reply tracking (module5, `jobo replies`): the latest outcome of the
    # employer's replies to this application (received / rejected / interview /
    # assessment / offer, or no_reply once it has gone unanswered for N weeks),
    # recomputed from job_replies on every run. Times are naive UTC (mail
    # times); the rest of this table is naive local time.
    reply_outcome = Column(String, nullable=True)
    reply_outcome_at = Column(DateTime, nullable=True)
    # Matched replies, confirmations included.
    reply_count = Column(Integer, nullable=False, default=0)
    reply_last_checked_at = Column(DateTime, nullable=True)

    def to_job(self) -> Job:
        return Job(
            id=self.id,
            company_name=self.company_name,
            job_title=self.job_title,
            location=self.location,
            applied=self.applied,
            referred_json=self.referred_json,
            date_released=self.date_released,
            job_url=self.job_url,
            source_platform=self.source_platform,
            first_seen_at=self.first_seen_at,
            last_seen_at=self.last_seen_at,
            metadata_json=self.metadata_json,
            module2_attempted=bool(self.module2_attempted),
            module2_enriched_at=self.module2_enriched_at,
            module2_model=self.module2_model,
            module2_last_error=self.module2_last_error,
            should_apply=self.should_apply,
            module3_fit_score=self.module3_fit_score,
            module3_fit_reasoning=self.module3_fit_reasoning,
            module3_highlighted_projects=self.module3_highlighted_projects,
            module3_resume_pdf_path=self.module3_resume_pdf_path,
            module3_cover_pdf_path=self.module3_cover_pdf_path,
        )


class FailureLedgerModel(Base):
    """One recurring apply failure: a failure signature on one ATS host (GHO-44).

    `jobo run-report` keeps the seen-counts current from failure_ledger_runs;
    bucket/issue/fix_commit/status are triage fields set by `jobo ledger set`.
    """

    __tablename__ = "failure_ledger"

    signature = Column(String, primary_key=True)
    ats_host = Column(String, primary_key=True)
    first_seen = Column(String, nullable=True)  # run ts (ISO, UTC) of the first run
    last_seen = Column(String, nullable=True)
    seen_runs = Column(Integer, nullable=False, default=0)
    job_count = Column(Integer, nullable=False, default=0)  # distinct job ids
    bucket = Column(String, nullable=True)  # temporary / fixable / needs_g
    issue = Column(String, nullable=True)  # Paperclip identifier, e.g. GHO-57
    fix_commit = Column(String, nullable=True)
    status = Column(String, nullable=False, default="open")
    updated_at = Column(DateTime, nullable=False, default=func.now())


class FailureLedgerRunModel(Base):
    """Which jobs hit a (signature, host) in one run; makes the ledger idempotent."""

    __tablename__ = "failure_ledger_runs"

    signature = Column(String, primary_key=True)
    ats_host = Column(String, primary_key=True)
    run_log = Column(String, primary_key=True)
    run_ts = Column(String, nullable=False)
    job_ids_json = Column(Text, nullable=False, default="[]")


class JobReplyModel(Base):
    """One employer mail seen by `jobo replies`, matched to a job or not.

    Keyed by the Gmail message id, so a mail is fetched and classified once.
    job_id is NULL when no applied job matched; such rows are kept so the mail
    is not fetched again.
    """

    __tablename__ = "job_replies"

    message_id = Column(String, primary_key=True)
    thread_id = Column(String, nullable=True)
    job_id = Column(Integer, nullable=True, index=True)
    received_at = Column(DateTime, nullable=False)  # naive UTC
    from_addr = Column(String, nullable=True)
    subject = Column(String, nullable=True)  # truncated to 300 chars
    category = Column(String, nullable=False)
    classifier = Column(String, nullable=False, default="rules")  # rules | llm
    class_confidence = Column(String, nullable=True)  # high | low
    match_confidence = Column(String, nullable=True)  # high | medium | low
    match_reason = Column(Text, nullable=True)
    needs_review = Column(Integer, nullable=False, default=0)
    recorded_at = Column(DateTime, nullable=False, default=func.now())
