"""Module 2 enrichment: read each job page with code and save what was read.

One loop, one database session: a row is counted as enriched only after its
own commit returned.
"""

import contextlib
import dataclasses
import logging
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from db.models import JobModel
from module2.title_check import is_site_text
from module2.enrichment_schema import EnrichmentOutput
from module2.linkedin_fetch import (
    ExtractedPageText,
    JobTab,
    enrich_delay_jitter,
    extract_linkedin_job,
    playwright_browser_context,
)
from module2.page_fetch import extract_job_page, is_linkedin_url
from module2.persist import save_enrichment_result
from module2.query import list_jobs_for_enrichment
from module4 import persist as apply_persist
from policy import job_filters, work_mode
from sources.base import FACTS_KEY

logger = logging.getLogger(__name__)


@dataclass
class EnrichResult:
    attempted: int = 0
    succeeded: int = 0
    failed: int = 0
    # Rows the page proved closed (posting_closed evidence): recorded closed, no model call.
    closed: int = 0
    errors: list[str] = field(default_factory=list)


# The posting's own text, which triage and the email writer read from
# metadata_json. The cap only stops a runaway page from filling a prompt;
# normal postings are a few thousand characters.
FULL_DESCRIPTION_KEY = "description_full"
FULL_DESCRIPTION_MAX_CHARS = 25_000


def attach_full_description(job_metadata: dict, description: str | None) -> dict:
    text = (description or "").strip()
    if text:
        if len(text) > FULL_DESCRIPTION_MAX_CHARS:
            text = text[:FULL_DESCRIPTION_MAX_CHARS].rstrip() + " [...]"
        job_metadata[FULL_DESCRIPTION_KEY] = text
    return job_metadata


# module2_model records how the row was read.
READ_JSONLD = "jsonld"  # the page's schema.org JobPosting
READ_SCRAPE = "scrape"  # the page's visible fields
READ_BOTH = f"{READ_JSONLD}+{READ_SCRAPE}"

_PAGE_FIELDS = ("title", "company", "location", "description")


def _add_employment_type(meta: dict, employment_type: str) -> None:
    """LinkedIn's "Employment type" criterion, verbatim, for a page whose JSON-LD gave none.

    The prefilter reads ``employment_type`` only for rows without ``_facts``; when
    JSON-LD made ``_facts`` (from pay or experience), an internship goes there too.
    """
    meta["employment_type"] = employment_type
    facts = meta.get(FACTS_KEY)
    internship = employment_type.strip().lower() in job_filters.INTERNSHIP_JOB_TYPES
    if internship and facts and not facts.get("job_type"):
        meta[FACTS_KEY] = {**facts, "job_type": employment_type}


def build_enrichment(ext: ExtractedPageText) -> tuple[EnrichmentOutput, str]:
    """What the page said, and how it was read (the ``module2_model`` value).

    JSON-LD wins field by field where the page has it; the scraped fields fill the
    rest. A posting date comes only from JSON-LD's ``datePosted``: LinkedIn's own
    pages say "3 weeks ago", and the exact dates on them belong to other jobs.
    """
    sj = ext.structured
    enrichment = sj.to_enrichment() if sj is not None else EnrichmentOutput()
    enrichment.company_name = enrichment.company_name or ext.company
    enrichment.job_title = enrichment.job_title or ext.title
    enrichment.location = enrichment.location or ext.location

    used_page = any(
        getattr(ext, name) and not (sj and getattr(sj, name)) for name in _PAGE_FIELDS
    )
    if ext.employment_type and not (sj and sj.employment_type):
        _add_employment_type(enrichment.job_metadata, ext.employment_type)
        used_page = True
    attach_full_description(
        enrichment.job_metadata, (sj.description if sj else None) or ext.description
    )
    # LinkedIn's own work-mode label is a separate key from JSON-LD's
    # remote_hybrid_onsite; stored only when a label was actually read.
    label = work_mode.normalize_label(ext.work_mode)
    if label:
        enrichment.job_metadata[work_mode.WORK_MODE_KEY] = label
        used_page = True

    if sj is None or not any(dataclasses.astuple(sj)):
        return enrichment, READ_SCRAPE
    return enrichment, READ_BOTH if used_page else READ_JSONLD


def _is_linkedin(job_url: str) -> bool:
    try:
        return is_linkedin_url(job_url)
    except ValueError:  # malformed URL: not LinkedIn; _extract reports it for its own row
        return False


def _safe_extract(tab: JobTab, job: JobModel) -> ExtractedPageText:
    """LinkedIn rows use the browser; any other page is one plain GET (no browser).

    A bad non-LinkedIn row (malformed URL, unexpected error) fails only itself. The LinkedIn
    path is NOT wrapped: if the browser dies (``tab.blank()`` cannot open a tab) the run stops,
    and the remaining rows stay un-attempted for the next run.
    """
    try:
        linkedin = is_linkedin_url(job.job_url)
    except ValueError as e:  # malformed URL
        logger.warning(f"job_id={job.id} bad url={job.job_url}: {e}")
        return ExtractedPageText(error=f"fetch_failed: {e}")
    if linkedin:
        return extract_linkedin_job(tab, job.job_url)
    try:
        return extract_job_page(job.job_url)
    except Exception as e:
        logger.warning(f"job_id={job.id} extraction failed url={job.job_url}: {e}")
        return ExtractedPageText(error=f"fetch_failed: {e}")


def _save_one(
    session: Session, job: JobModel, ext: ExtractedPageText, *, dry_run: bool
) -> str | None:
    """Save one row's outcome. Returns the failure line, or None when it was enriched."""
    if not ext.error and is_site_text(ext.title):
        # Last gate for every reader: a sign-in heading must never become a job title.
        ext.error = f"incomplete_extraction: missing title (the page shows {ext.title!r}, not the job)"
    if ext.error:
        msg = f"job_id={job.id} url={job.job_url} scrape: {ext.error}"
        logger.warning(msg)
        if dry_run:
            logger.info(f"[dry-run] Would persist scrape failure: {ext.error}")
        else:
            save_enrichment_result(
                session, job, enrichment=None, error_message=f"scrape: {ext.error}"
            )
        if ext.error.startswith("posting_closed") and not job.applied:
            # A dead posting is terminal: recorded closed with its evidence, never
            # scored, never given a letter or an application. An applied row keeps
            # its submitted record untouched.
            job.module3_fit_reasoning = ext.error
            apply_persist.mark_closed(
                session, job, status="closed", detail=ext.error, dry_run=dry_run
            )
            logger.info("job_id=%s: posting closed during enrich (%s).", job.id, ext.error)
        return msg

    enrichment, read_by = build_enrichment(ext)
    if dry_run:
        logger.info(
            f"[dry-run] Would persist job_id={job.id} read_by={read_by} "
            f"enrichment={enrichment.model_dump()}"
        )
    else:
        save_enrichment_result(session, job, enrichment=enrichment, model_name=read_by)
    logger.info(f"job_id={job.id} enrich finished ok ({read_by})")
    return None


def run_enrich(
    session: Session, *, dry_run: bool = False, force: bool = False, job_id: int | None = None
) -> EnrichResult:
    """Read and save the pending rows one after another.

    The browser is opened only when the batch has a LinkedIn row. A row that
    cannot be saved is rolled back, counted as failed and left for the next run.
    """
    result = EnrichResult()
    jobs = list_jobs_for_enrichment(session, force=force, job_id=job_id)
    logger.info(f"Enrich: {len(jobs)} job(s) to process (force={force}, dry_run={dry_run})")
    if not jobs:
        return result

    needs_browser = any(_is_linkedin(j.job_url) for j in jobs)
    with (playwright_browser_context() if needs_browser else contextlib.nullcontext()) as context:
        with contextlib.closing(JobTab(context)) as tab:
            for job in jobs:
                enrich_delay_jitter()
                row_id = job.id
                logger.info(f"job_id={row_id} extraction starting url={job.job_url}")
                ext = _safe_extract(tab, job)
                result.attempted += 1
                try:
                    failure = _save_one(session, job, ext, dry_run=dry_run)
                except Exception as e:
                    session.rollback()
                    logger.exception(f"job_id={row_id} could not be saved")
                    failure = f"job_id={row_id} not saved: {e}"
                if failure is None:
                    result.succeeded += 1
                else:
                    result.failed += 1
                    result.errors.append(failure)
                    if ext.error and ext.error.startswith("posting_closed") and not job.applied:
                        result.closed += 1

    logger.info(
        f"Enrich done: attempted={result.attempted} ok={result.succeeded} "
        f"failed={result.failed}"
    )
    return result
