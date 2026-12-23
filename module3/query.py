"""Rows eligible for Module 3 triage."""

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from db.models import JobModel
from module3 import letter_check
from policy import employer_blocklist


def _path_incomplete(col):
    return or_(col.is_(None), col == "")


def list_jobs_for_module3(
    session: Session,
    *,
    force: bool = False,
    job_id: int | None = None,
    queued: bool = False,
) -> list[JobModel]:
    """Enriched jobs that still need phase 1 and/or phase 2 (unless force=all enriched).

    job_id: restrict to a single job (still subject to the same idempotency
    filter below unless force=True) — used for one-off testing without
    running the full triage pass.

    Blocked employers are dropped here so we never even spend an LLM fit call
    or write a cover letter for a company we will never apply to. `force` does not
    override the blocklist by design.

    Rows the post-enrich rule filter dropped (prefilter_reason set, see
    module3/prefilter.py) are skipped in every mode except `force` together
    with `job_id`: re-scoring one prefiltered row is an explicit override,
    and its triage verdict then clears the prefilter drop (module3/persist.py).
    A plain `--force` or `--queued` never re-scores them.

    A plain `--force` also leaves alone jobs skipped for good (module4_last_status starting
    "skipped:" with should_apply false: `jobo needs skip`, the photo rule).
    """
    q = session.query(JobModel).filter(JobModel.module2_enriched_at.isnot(None))
    # A posting found closed is terminal: no re-score, no model call, no letter.
    q = q.filter(JobModel.module4_closed_at.is_(None))
    # A submitted application is never re-scored or re-marked closed (`--force` included).
    q = q.filter(JobModel.applied.isnot(True))
    if job_id is not None:
        q = q.filter(JobModel.id == job_id)
    if not (force and job_id is not None):
        q = q.filter(JobModel.prefilter_reason.is_(None))
    if force and job_id is None:
        # `jobo needs skip` and G's photo rule are final: a plain --force leaves a skipped job alone
        # (module3/persist.py keeps it skipped even for --force --job-id). A skipped: status on a row
        # that still wants an application (should_apply=1) is not final and is re-scored as usual.
        # NULL-safe: a never-attempted job has no status (LIKE on NULL is NULL, and NOT(NULL AND x)
        # would drop the row), so say each way a job stays in explicitly.
        q = q.filter(or_(
            JobModel.module4_last_status.is_(None),
            and_(
                ~JobModel.module4_last_status.like("skipped:%"),
                ~JobModel.module4_last_status.like("not_eligible:%"),
            ),
            JobModel.should_apply.is_(True),
        ))
    if queued:
        # Only the live apply queue (same filter module4 uses): should_apply,
        # not applied, not a dead listing. The runner re-runs both phases for
        # these, which is how cover letters are refreshed after a resume or
        # profile change without re-scoring every enriched row.
        q = (
            q.filter(JobModel.should_apply.is_(True))
            .filter(JobModel.applied.isnot(True))
            .filter(JobModel.module4_closed_at.is_(None))
        )
    elif not force:
        # Phase 2 is the cover letter only: every application uploads the one
        # final resume, so the legacy module3_resume_pdf_path plays no part.
        # A path whose letter was written before the honesty checks (no current
        # _letter_checked_version in metadata) counts as missing, so it is rewritten.
        scored = q.filter(JobModel.module3_fit_score.isnot(None)).all()
        unchecked = [
            r.id for r in scored
            if bool(r.should_apply) and (
                not str(r.module3_cover_pdf_path or "").strip()
                or not letter_check.is_checked_metadata(r.metadata_json)
            )
        ]
        q = q.filter(or_(
            JobModel.module3_fit_score.is_(None),
            JobModel.id.in_(unchecked) if unchecked else False,
        ))
    rows = q.order_by(JobModel.id).all()
    allowed, blocked = employer_blocklist.partition(rows)
    if blocked:
        employer_blocklist.log_blocked(blocked, "triage")
    return allowed
