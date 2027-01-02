import logging
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from db.models import JobModel

logger = logging.getLogger(__name__)

# Rows a source inserted already enriched (sources/base.py) carry this as
# module2_model. Module 2 must never scrape them: their job_url is the apply
# link (often an employer ATS), not a LinkedIn listing to read, and a forced
# re-enrich would overwrite the source's metadata with a scrape of that page.
PRE_ENRICHED_SOURCES = ("jobfound",)

# A page that loaded without all its fields (LinkedIn signed out, rate limited or slow)
# is read again on later runs while the job is this new. Other failures stay as they are.
RETRY_INCOMPLETE_DAYS = 7


def is_pre_enriched(job: JobModel) -> bool:
    return job.module2_model in PRE_ENRICHED_SOURCES or job.source_platform in PRE_ENRICHED_SOURCES


def list_jobs_for_enrichment(
    session: Session, *, force: bool = False, job_id: int | None = None
) -> list[JobModel]:
    """Rows to process: all with module2_attempted false, plus recent incomplete reads
    (RETRY_INCOMPLETE_DAYS), unless force is True.

    job_id restricts to one row (any other failed scrape stays attempted
    forever, so re-enriching it needs `--job-id N --force`).

    Pre-enriched rows (PRE_ENRICHED_SOURCES) are never returned, not even under
    --force or --job-id; asking for one is logged as skipped.
    """
    q = session.query(JobModel)
    if job_id is not None:
        q = q.filter(JobModel.id == job_id)
        row = q.one_or_none()
        if row is not None and is_pre_enriched(row):
            logger.warning(
                "job_id=%s skipped: enriched by its source (%s), module 2 never re-enriches it",
                row.id, row.module2_model or row.source_platform,
            )
            return []
    if not force:
        recent = datetime.utcnow() - timedelta(days=RETRY_INCOMPLETE_DAYS)
        q = q.filter(or_(
            JobModel.module2_attempted.is_(False),
            and_(
                JobModel.module2_enriched_at.is_(None),
                JobModel.module2_last_error.like("%incomplete_extraction%"),
                JobModel.module4_closed_at.is_(None),
                JobModel.first_seen_at >= recent,
            ),
        ))
    elif job_id is None:
        skipped = sum(1 for r in q.with_entities(JobModel.module2_model, JobModel.source_platform)
                      if r[0] in PRE_ENRICHED_SOURCES or r[1] in PRE_ENRICHED_SOURCES)
        if skipped:
            logger.info("--force: %d row(s) enriched by their source skipped (never re-enriched)", skipped)
    # coalesce: a LinkedIn row's module2_model is NULL until it is enriched,
    # and NOT IN on a NULL would drop it.
    q = q.filter(func.coalesce(JobModel.module2_model, "").notin_(PRE_ENRICHED_SOURCES)).filter(
        func.coalesce(JobModel.source_platform, "").notin_(PRE_ENRICHED_SOURCES)
    )
    return q.order_by(JobModel.id).all()
