"""Orchestrate Module 3 triage: fit call, then a cover letter when applying.

Phase 1 (fit) runs in parallel via a thread pool of OpenCode processes
(see module3/llm.py for the OpenKodo / backup model switch); results are persisted
by the main thread only. Phase 2 (cover letters) runs sequentially afterwards so
pandoc and DB writes stay simple and safe. The resume is never written here:
every application uploads the one final resume (policy/personal.py).
"""

from __future__ import annotations

import json
import logging
import os
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass, field
from types import SimpleNamespace

from sqlalchemy.orm import Session

from db.models import JobModel
from module3 import (
    constants,
    context_loader,
    exclusions,
    job_bundle,
    letter_check,
    llm,
    manifest,
    pdf,
    prompts,
    persist,
    query,
    scoring_prep,
)
from policy import job_filters, location_rules, personal, work_mode
from module2.title_check import is_site_text
from module3.llm import ModelSetupError, ModelsOutOfUsage
from module3.schema import CoverLetterCheckOutput, CoverLetterOutput, FitDecisionOutput
from module4 import persist as apply_persist
from module4 import preflight

logger = logging.getLogger(__name__)

# `jobo triage` exit status when both models are out of usage and the stage stopped early.
MODELS_OUT_EXIT = 6

# First try plus up to two retries, each naming the problems the code checks or the
# model fact-check found. A letter that still fails is not written (no PDF, no
# application); the job stays queued for the next run, as any failed letter does.
MAX_LETTER_ATTEMPTS = 3


@dataclass
class Module3Result:
    attempted: int = 0
    phase1_run: int = 0
    phase1_skipped: int = 0
    # Closed postings found before scoring: no model call, no letter, terminal closed.
    phase1_closed: int = 0
    # LinkedIn's own work-mode label says On-site/Hybrid: rejected in code before a
    # model call (no score, no letter, not queued); Remote / no label proceed.
    phase1_not_remote: int = 0
    phase2_run: int = 0
    phase2_skipped: int = 0
    phase2_closed: int = 0
    phase2_not_remote: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    # Both the step's primary model and the backup model are unavailable: the stage stopped
    # early, `models_out` says who is blocked until when, `limit_skipped` jobs stay unscored
    # (or without a cover letter) for the next run.
    limit_skipped: int = 0
    models_out: str = ""
    # OpenCode itself could not start (missing binary/key/store): a setup failure, not a usage
    # limit; the stage stops and reports FAILED instead of "models out of usage".
    setup_error: str = ""
    # Jobs scored this run per model (full id incl. thinking variant).
    model_counts: dict[str, int] = field(default_factory=dict)

    @property
    def succeeded(self) -> int:
        return (
            self.phase1_run + self.phase1_closed + self.phase1_not_remote
            + self.phase2_run + self.phase2_closed + self.phase2_not_remote
        )

    @property
    def closed_total(self) -> int:
        return self.phase1_closed + self.phase2_closed


@dataclass
class TriageHealth:
    label: str  # OK, FAILED, STOPPED (models out of usage)
    exit_code: int  # 0, 4, MODELS_OUT_EXIT
    reasons: list[str] = field(default_factory=list)


def triage_health(result: Module3Result) -> TriageHealth:
    """The stage verdict from its own counters (a stage where every call failed must not
    print "=== triage OK ===")."""
    if result.setup_error:
        return TriageHealth("FAILED (model setup)", 4, [
            result.setup_error[:300],
            f"{result.limit_skipped} job(s) left unscored",
        ])
    if result.models_out:
        return TriageHealth("STOPPED (models out of usage)", MODELS_OUT_EXIT, [
            result.models_out[:300],
            f"{result.limit_skipped} job(s) left unscored for the next run",
        ])
    if result.failed and not result.succeeded:
        return TriageHealth("FAILED", 4, [
            f"every model call failed ({result.failed} of {result.failed}); nothing was triaged",
        ])
    return TriageHealth("OK", 0)


def _has_cover_letter(job) -> bool:
    """True when a checked phase 2 letter exists; skip re-generation."""
    return bool((job.module3_cover_pdf_path or "").strip()) and letter_check.is_checked_metadata(
        job.metadata_json
    )


def _workers() -> int:
    """Fit calls running at once: 2 by default (OpenKodo allows ~3 requests in flight for
    the whole key); JOBO_TRIAGE_WORKERS overrides it."""
    raw = os.environ.get("JOBO_TRIAGE_WORKERS", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return 2


def _prepare_batch(jobs) -> dict:
    """Read the employer page / liveness for each job about to be scored.

    Network reads run in the same worker pool as the fit calls, on detached
    snapshots (no ORM object is touched off the main thread). Returns
    ``{job_id: scoring_prep.PrepResult}``.
    """
    if not jobs:
        return {}
    rows = [
        SimpleNamespace(
            id=j.id, job_url=j.job_url, metadata_json=j.metadata_json,
            source_platform=j.source_platform,
        )
        for j in jobs
    ]

    def work(row):
        try:
            return row.id, scoring_prep.prepare_job(row)
        except Exception as e:  # an unreadable page must never stop the batch
            logger.warning("job_id=%s: pre-score check failed: %s", row.id, e)
            return row.id, scoring_prep.PrepResult()

    out: dict = {}
    with ThreadPoolExecutor(max_workers=min(_workers(), max(1, len(rows)))) as ex:
        for jid, prep in ex.map(work, rows):
            out[jid] = prep
    return out


def _evidence(text: str) -> str:
    text = (text or "").strip() or "posting_closed"
    return text if text.startswith("posting_closed") else f"posting_closed: {text}"


def _reject_stored_not_remote(
    session: Session, job: JobModel, result: Module3Result, *, phase: int, dry_run: bool
) -> bool:
    """Reject a stored On-site/Hybrid LinkedIn label in code, before any model call.

    Remote and a missing/unreadable label return False (proceed as before).
    """
    label = work_mode.label_from_metadata(job.metadata_json)
    if not work_mode.is_rejected_label(label):
        return False
    reason = work_mode.reject_reason(label)
    job.should_apply = False
    job.prefilter_reason = job_filters.REASON_NOT_REMOTE
    job.module3_fit_reasoning = reason
    if phase == 1:
        result.phase1_not_remote += 1
    else:
        result.phase2_not_remote += 1
    logger.info("job_id=%s: %s", job.id, reason)
    if dry_run:
        return True
    session.add(job)
    session.commit()
    return True


def _apply_location_verdict(fit, code_evidence: str | None) -> tuple[int, str]:
    """Enforce the location hard exclusion on the model's own verdict.

    The model judges the wording (``location_restricted`` + ``location_evidence``);
    a high-precision code rule (policy/location_rules.py) can only add a
    restriction, never remove one, and can never drop a job that doesn't state one.
    """
    score = int(fit.fit_score)
    reasoning = fit.reasoning or ""
    evidence = (code_evidence or "").strip()
    restricted = bool(getattr(fit, "location_restricted", False)) or bool(evidence)
    if not restricted:
        return score, reasoning
    if not evidence:
        evidence = (getattr(fit, "location_evidence", "") or "").strip()
    if not evidence:
        evidence = "the posting requires living or working in another country or region"
    if score > 1:
        score = 1
    prefix = (
        "Location restriction (not eligible: the candidate works remotely from "
        f"their own country only): {evidence}"
    )
    detailed = f"{prefix}. {reasoning}" if reasoning and prefix not in reasoning else (reasoning or prefix)
    return score, detailed


def run_module3(
    session: Session,
    *,
    dry_run: bool = False,
    force: bool = False,
    min_score: int | None = None,
    job_id: int | None = None,
    queued: bool = False,
) -> Module3Result:
    """queued: re-run fit AND cover letter for every job in the apply queue
    (should_apply, not applied, not closed) and nothing else. Implies force
    for those rows."""
    llm.check_backend()
    problem = personal.final_resume_problem()
    if problem:  # nothing could be applied to: stop before any model call
        raise RuntimeError(problem)
    threshold = min_score if min_score is not None else constants.min_fit_score_apply()
    profile_path = constants.profile_context_path()
    jobs = query.list_jobs_for_module3(session, force=force, job_id=job_id, queued=queued)
    force = force or queued
    result = Module3Result()
    if not jobs:
        return result

    try:
        profile_md = context_loader.load_profile_text(profile_path)
    except FileNotFoundError as e:
        result.errors.append(str(e))
        return result

    tex_path = personal.resume_tex_path()
    if not tex_path.is_file():
        raise RuntimeError(f"resume source not found: {tex_path} (cover letters are written from it)")
    resume_latex = tex_path.read_text(encoding="utf-8", errors="replace")
    # The letter prompt gets the introduction with job-search preferences removed
    # ("What I'm Looking For", pay/currency/visa/country priority); the fit prompt
    # still gets the full profile.
    intro_md = context_loader.get_letter_intro_markdown(profile_md)

    # Everything identical across jobs goes in the system prompt, which the
    # backend caches; only the job-specific text goes in the user message.
    fit_system = prompts.fit_system(
        profile_markdown=context_loader.build_fit_profile(profile_md),
        home_location=str(personal.get("location", "") or ""),
    )
    cover_system = prompts.cover_letter_system(
        introduction_markdown=intro_md, resume_latex=resume_latex
    )
    check_system = prompts.letter_check_system()

    # ---------------- Phase 1: fit decisions in parallel ----------------
    to_fit = []
    apply_jobs = []
    for job in jobs:
        result.attempted += 1
        if job.module3_fit_score is not None and not force:
            result.phase1_skipped += 1
        else:
            to_fit.append(job)
            continue  # decide apply after the fit call lands
        if bool(job.should_apply):
            apply_jobs.append(job.id)

    employer_pages: dict = {}
    if to_fit:
        # Stored On-site/Hybrid labels are rejected BEFORE any network read or fit call.
        prechecked = []
        for job in to_fit:
            if not _reject_stored_not_remote(session, job, result, phase=1, dry_run=dry_run):
                prechecked.append(job)
        to_fit = prechecked
    if to_fit:
        # Closed postings are terminal BEFORE any fit call; jobfound rows get the
        # employer's own page read and stored apart from the board summary.
        preps = _prepare_batch(to_fit)
        kept = []
        for job in to_fit:
            prep = preps.get(job.id) or scoring_prep.PrepResult()
            if prep.employer_page is not None:
                persist.save_employer_page(session, job, prep.employer_page, dry_run=dry_run)
                employer_pages[job.id] = prep.employer_page
            if prep.closed_evidence:
                evidence = persist.mark_posting_closed(
                    session, job, prep.closed_evidence, dry_run=dry_run
                )
                result.phase1_closed += 1
                logger.info(
                    "job_id=%s: closed before scoring (%s); no fit call.", job.id, evidence
                )
                continue
            kept.append(job)
        to_fit = kept

    if to_fit:
        logger.info(
            "Phase 1: %s fit calls via %s (%s workers)...",
            len(to_fit),
            llm.backend(),
            _workers(),
        )

        # Extract everything from the ORM in THIS (main) thread before handing
        # work to the pool. Worker threads must never touch Session-bound
        # objects: SQLite sessions aren't thread-safe, and a mid-flight
        # rollback leaves worker-held instances stale ("row is not present").
        tasks = [
            (
                job.id,
                job.company_name,
                job.job_url,
                job_bundle.build_job_bundle_text(job),
            )
            for job in to_fit
        ]

        def do_fit(task):
            # Worker threads only touch the LLM; all DB access stays in the
            # main thread (SQLite session is not thread-safe).
            jid, company, url, bundle = task
            fit, fit_model = llm.structured_call(
                system_instruction=fit_system,
                user_text=prompts.fit_user_prompt(job_bundle=bundle),
                response_model=FitDecisionOutput,
                purpose="scoring",
            )
            return jid, company, url, fit, fit_model

        done = 0
        with ThreadPoolExecutor(max_workers=_workers()) as ex:
            # Run one call on its own first: it warms the shared prompt, and while both
            # models are out it stops the stage after one call instead of starting many.
            futures = {}
            submitted = 0
            warm_models_out = False
            warm = ex.submit(do_fit, tasks[submitted])
            futures[warm] = tasks[submitted][0]
            submitted += 1
            wait([warm])
            warm_setup = warm.exception() if isinstance(warm.exception(), ModelSetupError) else None
            if isinstance(warm.exception(), ModelsOutOfUsage):
                warm_models_out = True  # both models are out: nothing else is started
            if warm_models_out or warm_setup:
                result.limit_skipped += len(tasks) - submitted
            else:
                futures.update({ex.submit(do_fit, task): task[0] for task in tasks[submitted:]})
                submitted = len(tasks)
            for fut in as_completed(futures):
                jid = futures[fut]
                try:
                    _jid, company, url, fit, fit_model = fut.result()
                except CancelledError:
                    if result.models_out or result.setup_error:
                        result.limit_skipped += 1
                    continue
                except ModelSetupError as e:
                    # OpenCode cannot start: fail the stage (setup problem, not a usage limit).
                    session.rollback()
                    result.limit_skipped += 1
                    if not result.setup_error:
                        result.setup_error = e.reason
                        for other in futures:
                            other.cancel()
                    continue
                except ModelsOutOfUsage as e:
                    # Both models are out of usage: stop the stage. Calls already running
                    # finish, queued ones never start, every job without a score stays
                    # unscored for the next run.
                    session.rollback()
                    result.limit_skipped += 1
                    if not result.models_out:
                        result.models_out = e.reason
                        for other in futures:
                            other.cancel()
                    continue
                except Exception as e:
                    # A failed LLM call can leave the SQLite session in a bad
                    # state; roll back so later jobs aren't poisoned by it.
                    session.rollback()
                    result.failed += 1
                    result.errors.append(f"job_id={jid}: fit: {e}")
                    logger.warning("Fit failed for job_id=%s: %s", jid, e)
                    continue
                job = session.get(JobModel, jid)
                if job is None:
                    continue
                # Location hard exclusion: the model judges the wording; the cheap
                # rules can only add a restriction, never drop a job that states none.
                code_ev = location_rules.cheap_restriction(
                    text=scoring_prep.restriction_text(job, employer_pages.get(jid)),
                    applicant_location_requirements=(
                        scoring_prep.applicant_location_requirements(job, employer_pages.get(jid))
                    ),
                    home_country=personal.home_country() or "India",
                )
                fit_score, fit_reasoning = _apply_location_verdict(fit, code_ev)
                should_apply = fit_score >= threshold
                excluded = exclusions.exclusion_reason(str(job.job_title or ""))
                if excluded and should_apply:
                    logger.info(
                        "job_id=%s: fit %s but not queued: %s.", jid, fit_score, excluded
                    )
                    should_apply = False
                hl_json = json.dumps(fit.highlighted_project_names, ensure_ascii=False)
                try:
                    persist.apply_phase1_fit(
                        session,
                        job,
                        fit_score=fit_score,
                        reasoning=fit_reasoning,
                        highlighted_projects_json=hl_json,
                        should_apply=should_apply,
                        dry_run=dry_run,
                        model=fit_model,
                    )
                except Exception as e:
                    session.rollback()
                    result.failed += 1
                    result.errors.append(f"job_id={jid}: persist: {e}")
                    logger.warning("Persist failed for job_id=%s: %s", jid, e)
                    continue
                if should_apply:
                    apply_jobs.append(job.id)
                done += 1
                key = fit_model or "unrecorded"
                result.model_counts[key] = result.model_counts.get(key, 0) + 1
                if done % 20 == 0:
                    logger.info("Phase 1 progress: %s/%s", done, len(to_fit))

        result.phase1_run = done

    # ---------------- Phase 2: cover letters, sequential ----------------
    if result.setup_error and apply_jobs:
        result.limit_skipped += len(set(apply_jobs))
        apply_jobs = []
    if result.models_out and apply_jobs:
        logger.warning(
            "Both models are out of usage; skipping cover letters for %s job(s).", len(set(apply_jobs))
        )
        result.limit_skipped += len(set(apply_jobs))
        apply_jobs = []
    seen = set()
    for jid in apply_jobs:
        if jid in seen:
            continue
        seen.add(jid)
        if result.models_out or result.setup_error:
            result.limit_skipped += 1
            continue

        fresh = session.get(JobModel, jid)
        if fresh is None:
            continue
        if not bool(fresh.should_apply):
            continue
        # Stored On-site/Hybrid labels (scored before this check existed) never get a letter.
        if _reject_stored_not_remote(session, fresh, result, phase=2, dry_run=dry_run):
            continue
        if _has_cover_letter(fresh) and not force:
            result.phase2_skipped += 1
            continue

        # Same dead-listing and location checks the fit stage and module4 run:
        # a cached expired validThrough, the employer page / public job JSON (or
        # the conservative LinkedIn check), then the high-precision location
        # rules on that page and the board text. This stops us paying for a
        # letter nobody will send, and also catches rows scored before these
        # checks existed: a restricted old pick is capped and dequeued here
        # rather than getting a new cover letter from its old high score.
        prep = scoring_prep.prepare_job(fresh)
        if prep.employer_page and prep.employer_fetched:
            persist.save_employer_page(session, fresh, prep.employer_page, dry_run=dry_run)
        if prep.closed_evidence:
            apply_persist.mark_closed(
                session, fresh, status="closed", detail=prep.closed_evidence, dry_run=dry_run
            )
            result.phase2_closed += 1
            logger.info(
                "job_id=%s: listing is closed (%s); skipping the cover letter.",
                jid, prep.closed_evidence,
            )
            continue
        phase2_loc = location_rules.cheap_restriction(
            text=scoring_prep.restriction_text(fresh, prep.employer_page),
            applicant_location_requirements=scoring_prep.applicant_location_requirements(
                fresh, prep.employer_page
            ),
            home_country=personal.home_country() or "India",
        )
        if phase2_loc:
            capped = min(int(fresh.module3_fit_score or 0), 1)
            persist.apply_phase1_fit(
                session,
                fresh,
                fit_score=capped,
                reasoning=(
                    "Location restriction (not eligible: the candidate works remotely "
                    f"from their own country only): {phase2_loc}"
                ),
                highlighted_projects_json=fresh.module3_highlighted_projects or "[]",
                should_apply=False,
                dry_run=dry_run,
            )
            logger.info(
                "job_id=%s: location restriction (%s); dequeued and skipping the cover letter.",
                jid, phase2_loc,
            )
            continue

        # Website text saved as the title ("Join LinkedIn") would go into the letter,
        # because the letter check requires the stored title. No title, no letter.
        if is_site_text(fresh.job_title):
            if (fresh.module3_cover_pdf_path or "").strip():
                persist.clear_cover_letter(session, fresh, dry_run=dry_run)
            result.failed += 1
            result.errors.append(
                f"job_id={jid} url={fresh.job_url}: cover letter: the saved job title "
                f"{fresh.job_title!r} is website text; re-read it with "
                f"`jobo enrich --job-id {jid} --force`"
            )
            logger.warning("job_id=%s: title %r is website text; no cover letter.", jid, fresh.job_title)
            continue

        # An old letter written before the honesty checks must never be uploaded:
        # drop its path before regenerating, so a failed retry leaves no letter at all.
        if (fresh.module3_cover_pdf_path or "").strip() and not _has_cover_letter(fresh):
            persist.clear_cover_letter(session, fresh, dry_run=dry_run)
        bundle = job_bundle.build_job_bundle_text(fresh)
        raw_hl = fresh.module3_highlighted_projects or "[]"
        try:
            project_list = json.loads(raw_hl)
        except json.JSONDecodeError:
            project_list = []
        if not isinstance(project_list, list):
            project_list = []
        project_excerpts = context_loader.get_project_bodies(
            profile_md,
            [str(x) for x in project_list],
        )

        letter_sources = letter_check.source_text(
            resume_latex=resume_latex,
            intro_markdown=intro_md,
            project_excerpts=project_excerpts,
        )
        company = fresh.company_name or ""
        title = fresh.job_title or ""
        country = personal.home_country()

        def letter_problems(text: str) -> list[str]:
            return letter_check.code_problems(
                text, company=company, title=title, country=country, sources=letter_sources
            )

        try:
            letter, letter_model = llm.structured_call(
                system_instruction=cover_system,
                user_text=prompts.cover_letter_user_prompt(
                    job_bundle=bundle,
                    project_excerpts=project_excerpts,
                ),
                response_model=CoverLetterOutput,
                purpose="letters",
            )
            attempts = 1
            problems = letter_problems(letter.cover_letter or "")
            # Code checks catch what a regex can prove; one model fact-check pass
            # compares every claim with the sources. Every attempt must pass both.
            while True:
                if not problems:
                    verdict, _check_model = llm.structured_call(
                        system_instruction=check_system,
                        user_text=prompts.letter_check_user_prompt(
                            letter=letter.cover_letter or "",
                            sources=letter_sources,
                            job_bundle=bundle,
                        ),
                        response_model=CoverLetterCheckOutput,
                        purpose="letters",
                    )
                    if verdict.supported and not verdict.problems:
                        break
                    problems = list(verdict.problems) or [
                        "the fact-check found an unsupported claim"
                    ]
                if attempts >= MAX_LETTER_ATTEMPTS:
                    raise RuntimeError(
                        f"cover letter failed checks after {attempts} attempt(s): "
                        + "; ".join(str(p) for p in problems[:6])
                    )
                logger.info(
                    "job_id=%s: cover letter attempt %s failed checks (%s); retrying.",
                    jid, attempts, "; ".join(str(p) for p in problems[:4]),
                )
                letter, letter_model = llm.structured_call(
                    system_instruction=cover_system,
                    user_text=prompts.letter_retry_user_prompt(
                        job_bundle=bundle,
                        project_excerpts=project_excerpts,
                        previous_letter=letter.cover_letter or "",
                        problems=problems,
                    ),
                    response_model=CoverLetterOutput,
                    purpose="letters",
                )
                attempts += 1
                problems = letter_problems(letter.cover_letter or "")
        except ModelSetupError as e:
            result.setup_error = result.setup_error or e.reason
            result.limit_skipped += 1
            continue
        except ModelsOutOfUsage as e:
            # Stop the stage: this job keeps its fit score and gets its cover letter next run.
            result.models_out = e.reason
            result.limit_skipped += 1
            continue
        except Exception as e:
            result.failed += 1
            result.errors.append(f"job_id={jid} url={fresh.job_url}: cover letter: {e}")
            logger.exception("Cover letter failed for job_id=%s", jid)
            continue

        # module3_model stays the model that wrote the fit score; the cover letter's is logged.
        logger.info(
            "job_id=%s: cover letter written by %s (fit score by %s).", jid, letter_model or "unrecorded",
            fresh.module3_model or "unrecorded",
        )
        art_dir = constants.artifacts_dir() / str(jid)
        try:
            cover_pdf = art_dir / "cover.pdf"
            cover_text = (letter.cover_letter or "").replace("—", ", ").replace("–", "-")
            pdf.cover_to_pdf(cover_text, cover_pdf)
            cover_path_str = str(cover_pdf.resolve())
        except Exception as e:
            result.failed += 1
            result.errors.append(f"job_id={jid} url={fresh.job_url}: pdf: {e}")
            logger.exception("PDF generation failed for job_id=%s", jid)
            continue

        persist.apply_cover_letter(session, fresh, cover_pdf_path=cover_path_str, dry_run=dry_run)
        try:
            manifest.write_manifest(
                art_dir=art_dir,
                job_id=jid,
                company=fresh.company_name or "",
                title=fresh.job_title or "",
                resume_latex=resume_latex,
                profile_markdown=profile_md,
                cover_pdf_path=cover_path_str,
            )
        except Exception as e:  # pragma: no cover - audit trail only, never block the run
            logger.warning("Failed to write manifest for job_id=%s: %s", jid, e)
        result.phase2_run += 1

    if result.models_out:
        logger.error(
            "Triage stopped early: %s; %s job(s) left unscored for the next run.",
            result.models_out, result.limit_skipped,
        )
    if result.model_counts:
        logger.info(
            "Module 3 jobs scored per model: %s",
            ", ".join(f"{m}={n}" for m, n in sorted(result.model_counts.items())),
        )

    return result
