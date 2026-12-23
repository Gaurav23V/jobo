"""Orchestrate Module 3 triage: fit call, then a cover letter when applying.

Phase 1 (fit) runs in parallel via a thread pool of `claude -p` subprocesses
(see module3/llm.py for the backend switch); results are persisted by the main
thread only. Phase 2 (cover letters) runs sequentially afterwards so pandoc and
DB writes stay simple and safe. The resume is never written here: every
application uploads the one final resume (policy/personal.py).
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
    claude_client,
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
from policy import location_rules, personal
from module3.claude_auth import AUTH_EXIT, FIX_HINT, ClaudeAuthError
from module3.llm import ModelsOutOfUsage
from module3.schema import CoverLetterCheckOutput, CoverLetterOutput, FitDecisionOutput
from module4 import persist as apply_persist
from module4 import preflight

logger = logging.getLogger(__name__)

# Stop the stage after this many Claude authentication failures (GHO-77): the
# login is gone and every further call fails the same way.
AUTH_FAILURE_LIMIT = 3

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
    phase2_run: int = 0
    phase2_skipped: int = 0
    phase2_closed: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    llm_usage: str = ""
    # GHO-77: calls that failed on the Claude login, jobs left untouched once
    # the stage stopped on it, and the stop reason (empty = did not stop).
    auth_failures: int = 0
    auth_skipped: int = 0
    auth_error: str = ""
    # Both the Sonnet subscription and the fallback model are out of usage: the stage stopped
    # early, `models_out` says who is blocked until when, `limit_skipped` jobs stay unscored
    # (or without a cover letter) for the next run.
    limit_skipped: int = 0
    models_out: str = ""
    # Jobs scored this run per model ("claude/sonnet", "opencode-go/deepseek-v4.1-flash").
    model_counts: dict[str, int] = field(default_factory=dict)

    @property
    def succeeded(self) -> int:
        return self.phase1_run + self.phase1_closed + self.phase2_run + self.phase2_closed

    @property
    def closed_total(self) -> int:
        return self.phase1_closed + self.phase2_closed


@dataclass
class TriageHealth:
    label: str  # OK, FAILED, FAILED (claude_auth), STOPPED (models out of usage)
    exit_code: int  # 0, 4, claude_auth.AUTH_EXIT, MODELS_OUT_EXIT
    reasons: list[str] = field(default_factory=list)


def triage_health(result: Module3Result) -> TriageHealth:
    """The stage verdict from its own counters (GHO-77: 154 of 154 failed and
    the pipeline still printed "=== triage OK ===")."""
    if result.auth_error:
        return TriageHealth("FAILED (claude_auth)", AUTH_EXIT, [
            f"Claude can't authenticate: {result.auth_error[:300]}",
            f"stopped after {result.auth_failures} auth failure(s); {result.auth_skipped} job(s) "
            f"left for the next run; {FIX_HINT}",
        ])
    if result.models_out:
        return TriageHealth("STOPPED (models out of usage)", MODELS_OUT_EXIT, [
            result.models_out[:300],
            f"{result.limit_skipped} job(s) left unscored for the next run",
        ])
    if result.failed and not result.succeeded:
        return TriageHealth("FAILED", 4, [
            f"every Claude call failed ({result.failed} of {result.failed}); nothing was triaged",
        ])
    return TriageHealth("OK", 0)


def _has_cover_letter(job) -> bool:
    """True when a checked phase 2 letter exists; skip re-generation."""
    return bool((job.module3_cover_pdf_path or "").strip()) and letter_check.is_checked_metadata(
        job.metadata_json
    )


def _workers() -> int:
    raw = os.environ.get("JOBO_TRIAGE_WORKERS", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return 12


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

    last_auth_error = ""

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
                model=llm.fit_model(),
            )
            return jid, company, url, fit, fit_model

        done = 0
        with ThreadPoolExecutor(max_workers=_workers()) as ex:
            # Run one call on its own first: it stores the shared system prompt
            # in the cache, so the parallel calls after it read it back cheaply
            # instead of all twelve writing it at once. While those warm-up
            # calls fail on the Claude login, keep going one at a time, so a
            # dead login costs AUTH_FAILURE_LIMIT calls, not one per job.
            futures = {}
            submitted = 0
            warm_auth_failures = 0
            warm_models_out = False
            while submitted < len(tasks):
                warm = ex.submit(do_fit, tasks[submitted])
                futures[warm] = tasks[submitted][0]
                submitted += 1
                wait([warm])
                if isinstance(warm.exception(), ModelsOutOfUsage):
                    warm_models_out = True  # both models are out: nothing else is started
                    break
                if not isinstance(warm.exception(), ClaudeAuthError):
                    break
                warm_auth_failures += 1
                if warm_auth_failures >= AUTH_FAILURE_LIMIT:
                    break
            if warm_models_out:
                result.limit_skipped += len(tasks) - submitted
            elif warm_auth_failures < AUTH_FAILURE_LIMIT:
                futures.update({ex.submit(do_fit, task): task[0] for task in tasks[submitted:]})
                submitted = len(tasks)
            if not warm_models_out:
                result.auth_skipped += len(tasks) - submitted
            for fut in as_completed(futures):
                jid = futures[fut]
                try:
                    _jid, company, url, fit, fit_model = fut.result()
                except CancelledError:
                    if result.models_out:
                        result.limit_skipped += 1
                    else:
                        result.auth_skipped += 1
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
                    if isinstance(e, ClaudeAuthError):
                        result.auth_failures += 1
                        last_auth_error = str(e)
                        if result.auth_failures >= AUTH_FAILURE_LIMIT and not result.auth_error:
                            result.auth_error = str(e)
                            # Calls already running finish; queued ones never start.
                            for other in futures:
                                other.cancel()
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
    if result.auth_error and apply_jobs:
        logger.warning(
            "Claude can't authenticate; skipping cover letters for %s job(s).", len(set(apply_jobs))
        )
        result.auth_skipped += len(set(apply_jobs))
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
        if result.auth_error:
            result.auth_skipped += 1
            continue
        if result.models_out:
            result.limit_skipped += 1
            continue

        fresh = session.get(JobModel, jid)
        if fresh is None:
            continue
        if not bool(fresh.should_apply):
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
                )
                attempts += 1
                problems = letter_problems(letter.cover_letter or "")
        except ModelsOutOfUsage as e:
            # Stop the stage: this job keeps its fit score and gets its cover letter next run.
            result.models_out = e.reason
            result.limit_skipped += 1
            continue
        except ClaudeAuthError as e:
            result.failed += 1
            result.auth_failures += 1
            last_auth_error = str(e)
            result.errors.append(f"job_id={jid} url={fresh.job_url}: cover letter: {e}")
            logger.warning("Cover letter failed for job_id=%s: %s", jid, e)
            if result.auth_failures >= AUTH_FAILURE_LIMIT:
                result.auth_error = str(e)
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

    if result.auth_failures and not result.auth_error and not result.succeeded \
            and result.auth_failures == result.failed:
        # Fewer jobs than AUTH_FAILURE_LIMIT, every one of them on the login.
        result.auth_error = last_auth_error
    if result.auth_error:
        logger.error(
            "Claude can't authenticate (claude_auth): stopped after %s auth failure(s), "
            "%s job(s) left for the next run.", result.auth_failures, result.auth_skipped,
        )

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

    if llm.backend() == "claude":
        usage = claude_client.usage_snapshot()
        if usage.calls:
            result.llm_usage = usage.summary()
            logger.info("Module 3 LLM usage: %s", result.llm_usage)
    return result
