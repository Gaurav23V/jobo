"""Persist Module 3 phase 1 / phase 2 to SQLite."""

import json

from sqlalchemy.orm import Session

from db.models import JobModel
from module3 import letter_check
from module4 import persist as apply_persist
from module4.constants import max_attempts_per_job


def save_employer_page(session: Session, job: JobModel, page: dict, *, dry_run: bool = False) -> None:
    """Store what the employer's own page said as metadata_json['_employer_page'].

    Kept apart from the board summary in the same object (module3/job_bundle.py
    shows it as its own authoritative section); other keys are untouched.
    """
    try:
        meta = json.loads(job.metadata_json or "{}")
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    meta["_employer_page"] = page
    job.metadata_json = json.dumps(meta, ensure_ascii=False, default=str)
    if dry_run:
        return
    session.add(job)
    session.commit()


def mark_posting_closed(session: Session, job: JobModel, evidence: str, *, dry_run: bool = False) -> str:
    """A posting found closed BEFORE scoring: no fit score, no model call, no letter.

    Records ``closed:posting_closed: <evidence>`` (module4_outcome = closed),
    leaves ``module3_fit_score`` empty (nothing was scored) and puts the
    evidence in module3_fit_reasoning for a reader.
    """
    text = (evidence or "").strip() or "posting_closed"
    if not text.startswith("posting_closed"):
        text = f"posting_closed: {text}"
    job.module3_fit_reasoning = text
    job.should_apply = False
    apply_persist.mark_closed(session, job, status="closed", detail=text, dry_run=dry_run)
    return text


def apply_phase1_fit(
    session: Session,
    job: JobModel,
    *,
    fit_score: int,
    reasoning: str,
    highlighted_projects_json: str,
    should_apply: bool,
    dry_run: bool,
    model: str | None = None,
) -> None:
    job.module3_fit_score = fit_score
    if model:
        # Which model wrote this score (full id incl. thinking variant, e.g. "openkodo/deepseek-v4.1-flash-1214#high"):
        # same commit as the score, so a score never exists without its model.
        job.module3_model = model
    job.module3_fit_reasoning = reasoning
    job.module3_highlighted_projects = highlighted_projects_json
    # A job module4 has already permanently dropped (exhausted its retry
    # budget - see module4/constants.py MAX_ATTEMPTS_PER_JOB) must stay
    # dropped even under `triage --force`. Without this guard, re-triaging a
    # dropped job silently resurrects it into module4's apply queue, undoing
    # the drop decision without anyone asking for that (found 2026-09-02
    # while testing triage --force on already-dropped jobs).
    already_dropped_by_apply = (job.module4_attempts or 0) >= max_attempts_per_job() and not job.applied
    # A dead listing is terminal for the same reason. Before 2026-09-15 these
    # rows carried applied=1, so the queue filter hid them; now they correctly
    # carry applied=0, and only module4_closed_at keeps `triage --force` from
    # pushing a closed posting back into the apply queue.
    listing_is_dead = job.module4_closed_at is not None
    # A job the user skipped (`jobo needs skip`) or a form G's photo rule skipped (GHO-60) carries a
    # "skipped:" status and should_apply=0. Both are final decisions; no writer uses that prefix for
    # anything temporary (paused:, app_cap: and the parks have their own). A row that still wants an
    # application (should_apply=1) is not final, whatever its old status says.
    skipped_for_good = (
        (job.module4_last_status or "").startswith(("skipped:", "not_eligible:"))
        and not job.should_apply
    )
    job.should_apply = (
        should_apply and not already_dropped_by_apply and not listing_is_dead and not skipped_for_good
    )
    # A prefiltered row only reaches triage through `triage --force --job-id`
    # (module3/query.py): the owner asked for a real verdict, so the score
    # decides from here and the prefilter drop no longer applies.
    job.prefilter_reason = None
    if dry_run:
        return
    session.add(job)
    session.commit()


def apply_cover_letter(
    session: Session,
    job: JobModel,
    *,
    cover_pdf_path: str,
    dry_run: bool,
) -> None:
    job.module3_cover_pdf_path = cover_pdf_path
    # A letter only becomes usable after both code checks and the model
    # fact-check passed (module3/runner.py); record the check version so apply
    # can tell a checked letter from an old one written before these checks.
    try:
        meta = json.loads(job.metadata_json or "{}")
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    meta["_letter_checked_version"] = letter_check.LETTER_CHECK_VERSION
    job.metadata_json = json.dumps(meta, ensure_ascii=False, default=str)
    if dry_run:
        return
    session.add(job)
    session.commit()


def clear_cover_letter(session: Session, job: JobModel, *, dry_run: bool = False) -> None:
    """Remove an old/unchecked cover path before regenerating it."""
    job.module3_cover_pdf_path = None
    if dry_run:
        return
    session.add(job)
    session.commit()
