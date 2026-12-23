import json
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path

# Load environment variables from .env file FIRST (before any other imports)
from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, str(Path(__file__).parent))

import click
from db.database import get_session, init_db
from module1.runner import run as run_collector
from module2.runner import run_enrich
from module3 import claude_auth
from module3.runner import MODELS_OUT_EXIT, run_module3, triage_health
from module4.funnel import compute_funnel, run_window_from_log
from module4.runner import health_verdict, run_module4
from sources import jobfound


@click.group()
def cli():
    """Job Application Automation System"""
    pass


@cli.command()
@click.option("--hours", default=168, help="Fetch emails from past N hours (default: 7 days)")
@click.option("--quiet", is_flag=True, help="Suppress verbose output")
@click.option("--dry-run", is_flag=True, help="List the alerts found; no DB writes, nothing marked read")
def collector(hours: int, quiet: bool, dry_run: bool):
    """Collect LinkedIn job-alert emails from Gmail and store in database"""

    if quiet:
        logging.basicConfig(level=logging.WARNING)
    else:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )

    try:
        # Initialize DB and create session in main.py (infrastructure setup)
        init_db()
        session = get_session()

        # Pass session to the module runner
        result = run_collector(session=session, hours=hours, dry_run=dry_run)

        click.echo(f"\nSummary:")
        click.echo(f"  Emails processed: {result.emails_processed}")
        click.echo(f"  Jobs extracted: {result.jobs_extracted}")
        click.echo(f"  New jobs: {result.new_jobs}")
        click.echo(f"  Duplicates skipped: {result.duplicate_jobs}")
        if result.errors:
            click.echo(f"  Errors: {len(result.errors)}")

    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        raise click.Abort()


@cli.command("collect-jobfound")
@click.option("--dry-run", is_flag=True, help="Fetch and filter; write nothing (not even the cursor)")
@click.option("--quiet", is_flag=True, help="Suppress verbose output")
@click.option(
    "--since-hours",
    default=jobfound.DEFAULT_SINCE_HOURS,
    show_default=True,
    help="With no stored cursor, how far back the sitemap gap fill looks",
)
@click.option("--no-gap-fill", is_flag=True, help="Feed only: skip the sitemap gap fill (cursor unchanged)")
@click.option(
    "--force-gap-fill",
    is_flag=True,
    hidden=True,
    help="Fetch every sitemap job page in the window, even ones the feed has (end-to-end checks)",
)
def collect_jobfound(dry_run: bool, quiet: bool, since_hours: int, no_gap_fill: bool, force_gap_fill: bool):
    """Collect jobs from jobfound.org (Atom feed + sitemap gap fill), pre-enriched"""

    if quiet:
        logging.basicConfig(level=logging.WARNING)
    else:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )

    if not dry_run:
        init_db()
    session = get_session()
    result = jobfound.collect(
        session,
        dry_run=dry_run,
        since_hours=since_hours,
        gap_fill=not no_gap_fill,
        force_gap_fill=force_gap_fill,
    )

    ins = result.insert
    click.echo(f"\nSummary{' (dry run, nothing written)' if dry_run else ''}:")
    click.echo(f"  Feed entries: {result.feed_entries}" + (f" (FAILED: {result.feed_error})" if result.feed_error else ""))
    if result.parse_skipped:
        click.echo(f"  Parse skipped: {result.parse_skipped}")
    if not no_gap_fill:
        click.echo(
            f"  Sitemap gap URLs: {result.gap_urls}"
            + (f" (FAILED: {result.sitemap_error})" if result.sitemap_error else "")
            + (f", {result.gap_truncated} left for next run" if result.gap_truncated else "")
        )
    click.echo(f"  Pages fetched: {result.pages_fetched} (errors: {result.page_errors})")
    click.echo(f"  Thin-description fallbacks: {result.thin_fallbacks} (failed: {result.thin_fallback_errors})")
    click.echo(f"  Kept: {result.kept} (page-URL fallbacks: {result.page_url_fallbacks})")
    click.echo(f"  Dropped: {sum(result.dropped_by_reason.values())}")
    for reason, n in sorted(result.dropped_by_reason.items(), key=lambda kv: -kv[1]):
        click.echo(f"    {reason}: {n}")
    click.echo(f"  {'Would insert' if dry_run else 'Inserted'}: {ins.inserted}")
    click.echo(f"  Duplicates: {ins.duplicates} {ins.duplicates_by or ''}".rstrip())
    if ins.errors:
        click.echo(f"  Insert errors: {len(ins.errors)} ({ins.errors[0]})")
    if result.cursor_after:
        click.echo(f"  Cursor: {result.cursor_before} -> {result.cursor_after}")
    if result.failed:
        sys.exit(1)


@cli.command("enrich")
@click.option("--dry-run", is_flag=True, help="Full pipeline; do not write to the database")
@click.option(
    "--force",
    is_flag=True,
    help="Re-process all jobs (ignore module2_attempted); may hit many URLs",
)
@click.option("--quiet", is_flag=True, help="Suppress verbose output")
@click.option(
    "--job-id",
    type=int,
    default=None,
    help="Restrict to a single job ID (add --force to retry a failed scrape)",
)
def enrich(quiet: bool, dry_run: bool, force: bool, job_id: int | None = None):
    """Enrich job rows by reading their job pages (Playwright for LinkedIn)."""

    if quiet:
        logging.basicConfig(level=logging.WARNING)
    else:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )
        # Per-request "HTTP Request ... 200 OK" is noise; real failures surface via module2 logs.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)

    try:
        init_db()
        session = get_session()
        result = run_enrich(session, dry_run=dry_run, force=force, job_id=job_id)

        click.echo("\nSummary:")
        click.echo(f"  Attempted: {result.attempted}")
        click.echo(f"  Succeeded: {result.succeeded}")
        click.echo(f"  Failed: {result.failed}")
        if result.closed:
            click.echo(f"  Closed (dead job): {result.closed}")
        if result.errors:
            click.echo(f"  Error lines: {len(result.errors)}")
            for e in result.errors[:20]:
                click.echo(f"    - {e}")
            if len(result.errors) > 20:
                click.echo(f"    ... and {len(result.errors) - 20} more")

    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        raise click.Abort()


@cli.command("prefilter")
@click.option("--dry-run", is_flag=True, help="Count what would be dropped; write nothing")
@click.option("--quiet", is_flag=True, help="Suppress per-row log lines")
def prefilter(dry_run: bool, quiet: bool):
    """Rule filter between enrich and triage (policy/job_filters.py): drop rows before a triage call."""
    from module3.prefilter import run_prefilter

    logging.basicConfig(
        level=logging.WARNING if quiet else logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    try:
        init_db()
        session = get_session()
        result = run_prefilter(session, dry_run=dry_run)
        click.echo("\n" + result.render(dry_run=dry_run))
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        raise click.Abort()


@cli.command("triage")
@click.option("--dry-run", is_flag=True, help="Run pipeline; do not write to the database")
@click.option(
    "--force",
    is_flag=True,
    help="Ignore idempotency; re-run fit and/or cover letters for enriched jobs",
)
@click.option(
    "--min-score",
    type=int,
    default=None,
    help="Minimum fit score (0-5) to set should_apply; overrides JOBO_MIN_FIT_SCORE / default",
)
@click.option(
    "--job-id",
    type=int,
    default=None,
    help="Restrict to a single job ID (for one-off testing); idempotency rules still apply unless --force",
)
@click.option(
    "--queued",
    is_flag=True,
    help="Re-score and rewrite cover letters for jobs in the apply queue only "
    "(should_apply, not applied, not closed); use after a resume/profile change",
)
@click.option("--quiet", is_flag=True, help="Suppress verbose output")
def triage(
    quiet: bool,
    dry_run: bool,
    force: bool,
    min_score: int | None,
    job_id: int | None,
    queued: bool,
):
    """Module 3: triage enriched jobs (Claude Code fit score + cover letter)."""
    from policy import personal
    personal.require_real("triage")

    if min_score is not None and not (0 <= min_score <= 5):
        click.echo("Error: --min-score must be between 0 and 5.", err=True)
        raise click.Abort()

    if quiet:
        logging.basicConfig(level=logging.WARNING)
    else:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)

    try:
        init_db()
        session = get_session()
        result = run_module3(
            session,
            dry_run=dry_run,
            force=force,
            min_score=min_score,
            job_id=job_id,
            queued=queued,
        )

        click.echo("\nSummary:")
        click.echo(f"  Attempted: {result.attempted}")
        click.echo(f"  Phase 1 run: {result.phase1_run}")
        click.echo(f"  Phase 1 skipped: {result.phase1_skipped}")
        click.echo(f"  Phase 2 run: {result.phase2_run}")
        click.echo(f"  Phase 2 skipped: {result.phase2_skipped}")
        if result.closed_total:
            click.echo(f"  Closed (dead listing): {result.closed_total}")
        click.echo(f"  Failed: {result.failed}")
        if result.auth_failures or result.auth_skipped:
            click.echo(
                f"  Claude auth failures: {result.auth_failures}; left for the next run: "
                f"{result.auth_skipped}"
            )
        if result.model_counts:
            click.echo("  Scored by: " + ", ".join(f"{m} x{n}" for m, n in sorted(result.model_counts.items())))
        if result.models_out:
            click.echo(f"  MODELS OUT OF USAGE: {result.models_out}; {result.limit_skipped} job(s) left unscored "
                       "for the next run")
        if result.llm_usage:
            click.echo(f"  LLM usage: {result.llm_usage}")
        if result.errors:
            click.echo(f"  Error lines: {len(result.errors)}")
            for e in result.errors[:20]:
                click.echo(f"    - {e}")
            if len(result.errors) > 20:
                click.echo(f"    ... and {len(result.errors) - 20} more")

    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        raise click.Abort()

    # Honest exit status, like apply's (GHO-77): 154 of 154 fit calls failed on
    # an expired Claude login and the pipeline still printed "triage OK".
    # 4 = FAILED; claude_auth.AUTH_EXIT tells daily_pipeline.sh to stop the run.
    health = triage_health(result)
    click.echo(f"\n  HEALTH: {health.label}")
    for r in health.reasons:
        click.echo(f"    ! {r}")
    if health.exit_code:
        sys.exit(health.exit_code)


@cli.command("all")
@click.pass_context
def run_all(ctx: click.Context):
    """Run collector then enrich, each with its default options."""

    ctx.invoke(collector, hours=168, dry_run=False, quiet=False)
    ctx.invoke(enrich, dry_run=False, force=False, quiet=False)


@cli.command("apply")
@click.option("--dry-run", is_flag=True, help="Do not write submission state to DB")
@click.option("--limit", type=int, default=None, help="Max jobs to attempt this run")
@click.option("--force", is_flag=True, help="Retry jobs even after failed attempts")
@click.option(
    "--job-id",
    type=int,
    default=None,
    help="Restrict to a single job ID (for one-off testing); job must already have should_apply=1",
)
@click.option("--quiet", is_flag=True, help="Suppress verbose output")
@click.option(
    "--form-workers",
    type=click.IntRange(0, 5),
    default=0,
    show_default=True,
    help="Parallel apply (module4/parallel.py): one LinkedIn worker plus this many form "
    "workers, each with its own browser. 0 = the single-worker runner.",
)
@click.option(
    "--job-ids",
    default="",
    help="Parallel apply only: restrict the run to these comma-separated job IDs "
    "(a small proof batch); queue rules still apply.",
)
@click.option(
    "--plan",
    is_flag=True,
    help="Print how each queued job would be routed (ATS kind, blocklist, paused site, "
    "preflight, which worker) and exit. No browser, agent, network or DB write. Takes "
    "--job-id, --limit and --force.",
)
def apply(
    quiet: bool, dry_run: bool, limit: int | None, force: bool, job_id: int | None,
    form_workers: int, job_ids: str, plan: bool,
):
    """Module 4: submit applications for should_apply jobs (OpenCode agent + jobo's browser tools)."""
    if plan:
        from module4 import plan as plan_mod

        logging.basicConfig(level=logging.WARNING)
        # No init_db(): it may ALTER jobs.db, and the plan writes nothing.
        missing = plan_mod.missing_columns()
        if missing:
            raise click.ClickException(
                f"jobs.db lacks column(s) {', '.join(missing)}; run `jobo prefilter --dry-run` "
                "on it once (adds them) and retry"
            )
        session = get_session()
        click.echo(plan_mod.render(plan_mod.build_plan(session, job_id=job_id, limit=limit, force=force)))
        return

    from policy import personal
    personal.require_real("apply")
    from module4 import opencode_driver

    bad_runner = opencode_driver.runner_setting_error()
    if bad_runner:
        raise click.UsageError(bad_runner)
    ids = [int(x) for x in job_ids.replace(" ", "").split(",") if x]
    if ids and not form_workers:
        raise click.UsageError("--job-ids needs --form-workers (single-worker runs take --job-id)")

    if quiet:
        logging.basicConfig(level=logging.WARNING)
    else:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )

    try:
        init_db()
        session = get_session()
        if form_workers:
            from module4.parallel import run_parallel

            result = run_parallel(
                session, form_workers=form_workers, dry_run=dry_run, limit=limit, force=force,
                job_id=job_id, job_ids=ids or None,
            )
        else:
            result = run_module4(session, dry_run=dry_run, limit=limit, force=force, job_id=job_id)

        click.echo("\nSummary:")
        click.echo(f"  Attempted:          {result.attempted}")
        click.echo(f"  APPLICATIONS SENT:  {result.submitted}   <- real submissions")
        click.echo(f"  Closed (dead job):  {result.closed}")
        if getattr(result, "not_eligible", 0):
            click.echo(f"  Not eligible:       {result.not_eligible}")
        click.echo(f"  Already applied:    {result.already_applied}")
        click.echo(f"  Failed:             {result.failed}")
        if result.dropped:
            click.echo(f"    of which dropped: {result.dropped} (hit max attempts or not retryable)")
        if result.permanent_blocked:
            click.echo(
                f"  Not retryable:      {result.permanent_blocked} "
                "(captcha, missing DOB/PAN, Google-only sign-in, dead account; dropped)"
            )
        if result.paused:
            click.echo(
                f"  Paused sites:       {result.paused} "
                "(policy/paused_sites.py; kept for later, no attempt charged)"
            )
        if result.captcha_parked:
            click.echo(
                f"  hCaptcha walls:     {result.captcha_parked} "
                "(module4/captcha_walls.py; parked, no attempt charged)"
            )
        if result.address_parked:
            click.echo(
                f"  Address required:   {result.address_parked} "
                "(module4/address_wall.py; parked for G, no attempt charged)"
            )
        if result.sent_parked:
            click.echo(
                f"  May have been sent: {result.sent_parked} "
                "(module4/sent_park.py; model quota ran out mid-job, parked, check then --job-id)"
            )
        if result.needs_you:
            click.echo(
                f"  Needs you:          {result.needs_you} "
                "(module4/needs_you.py; listed, no attempt charged: see `jobo needs`)"
            )
        if result.emailed or result.email_drafted:
            click.echo(
                f"  By email:           {result.emailed} sent, {result.email_drafted} "
                "drafted (module4/email_apply.py; mailto-only postings)"
            )
        if result.circuit_broken:
            click.echo(f"  Circuit-broken:     {result.circuit_broken}")
        if form_workers:
            click.echo(
                f"  Routed:             {result.routed_form} to form workers, "
                f"{result.routed_linkedin} kept by the LinkedIn worker, "
                f"{result.rerouted} handed back"
            )
        if result.preflight_closed:
            click.echo(
                f"  Preflight-skipped:  {result.preflight_closed} "
                "(detected dead before spawning an agent)"
            )
        if result.infra_failures:
            click.echo(
                f"  Infra failures:     {result.infra_failures} "
                "(our browser broke; attempts NOT counted against these jobs)"
            )
        if result.blocked:
            click.echo(
                f"  Blocked employers:  {result.blocked} "
                "(hard blocklist; never attempted, no attempt consumed)"
            )
        if result.model_counts:
            click.echo("  Models:             " + ", ".join(f"{m} x{n}" for m, n in sorted(result.model_counts.items())))
        for note in result.limit_notes[:10]:
            click.echo(f"  Model limit:        {note}")
        if result.models_out:
            click.echo(
                f"  MODELS OUT OF USAGE: {result.models_out}; the stage stopped, "
                "the jobs it did not reach stay queued, nothing was charged"
            )
        if result.details:
            click.echo("  Details:")
            for d in result.details[:80]:
                click.echo(f"    - {d}")

        # Honest exit status. A stage that ran but failed EVERY item used to
        # exit 0, so daily_pipeline.sh printed "run complete, failed=0" after
        # the 2026-09-03 run sent 9 of 38 - and nobody noticed for a day.
        # The shell cannot see these counters, so the verdict is computed here
        # where the numbers actually live.
        #
        # Deliberately NOT counting as unhealthy: closed/already_applied
        # (correct no-ops), blocked employers (we refused on purpose), and
        # preflight skips. Only genuine failures and infra breakage.
        verdict = health_verdict(result)
        click.echo(f"\n  HEALTH: {verdict.label}")
        if verdict.reasons:
            for r in verdict.reasons:
                click.echo(f"    ! {r}")
        if not verdict.healthy:
            # Non-zero so the pipeline's own summary line stops lying. 3 is
            # DEGRADED there; anything else reads as FAILED (the apply agent could not run).
            raise SystemExit(4 if verdict.label == "FAILED" else 3)
        if result.models_out:
            # Healthy so far, but the stage stopped because both models are out of usage; a
            # distinct code so daily_pipeline.sh records a distinct verdict (not FAILED).
            raise SystemExit(MODELS_OUT_EXIT)

    except SystemExit:
        raise
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        raise click.Abort()


@cli.command("apply-worker", hidden=True)
@click.option("--result", "result_path", type=click.Path(path_type=Path), required=True)
@click.option("--dry-run", is_flag=True)
@click.option("--force", is_flag=True)
def apply_worker(result_path: Path, dry_run: bool, force: bool):
    """One worker of a parallel apply run; started by `jobo apply --form-workers N`."""
    from module4.parallel import Worker, result_to_json

    worker = Worker.from_env()
    logging.basicConfig(
        level=logging.INFO,
        format=f"%(asctime)s - [{worker.name}] %(name)s - %(levelname)s - %(message)s",
    )
    init_db()
    session = get_session()
    result = run_module4(session, dry_run=dry_run, force=force, worker=worker)
    result_path.write_text(json.dumps(result_to_json(result), default=str))


def _parse_when(value: str) -> datetime:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    raise click.BadParameter(f"could not parse {value!r} as a date/datetime")


@cli.command("funnel")
@click.option(
    "--run-log",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Print the funnel for one pipeline run, using that run's own log file "
    "(data/logs/run_*.log) to bound the window.",
)
@click.option("--since", default=None, help="Window start (YYYY-MM-DD[ HH:MM:SS]); default 7 days ago")
@click.option("--until", default=None, help="Window end (YYYY-MM-DD[ HH:MM:SS]); default now")
def funnel(run_log: Path | None, since: str | None, until: str | None):
    """The apply-rate funnel: of should_apply=1 jobs still open, share submitted."""

    if run_log and (since or until):
        raise click.UsageError("--run-log is exclusive with --since/--until")

    init_db()
    session = get_session()

    if run_log:
        start, end = run_window_from_log(run_log)
        result = compute_funnel(session, since=start, until=end + timedelta(seconds=1))
        click.echo(result.render(f"Funnel for run log {run_log}"))
        _echo_reply_funnel(session)
        return

    since_dt = _parse_when(since) if since else datetime.now() - timedelta(days=7)
    until_dt = _parse_when(until) if until else datetime.now()
    result = compute_funnel(session, since=since_dt, until=until_dt)
    click.echo(result.render("Funnel for date range"))
    _echo_reply_funnel(session)


def _echo_reply_funnel(session) -> None:
    """The after-apply line of `jobo funnel`; silent when it cannot be computed.

    Uses the caller's session. The "no reply N+ wks" label follows
    JOBO_REPLY_NO_REPLY_WEEKS (default 4); `jobo replies` prints its own value.
    """
    from module5.funnel import safe_reply_funnel

    f = safe_reply_funnel(session)
    if f is not None:
        click.echo("")
        click.echo(f.render())


@cli.command("replies")
@click.option("--days", default=120, show_default=True, help="Look at mail from the past N days")
@click.option(
    "--no-reply-weeks",
    type=click.IntRange(min=1),
    default=4,
    show_default=True,
    envvar="JOBO_REPLY_NO_REPLY_WEEKS",
    help="Mark an application with no reply after this many weeks",
)
@click.option(
    "--llm",
    is_flag=True,
    help="Ask the LLM about mails the rules are unsure of (off by default; "
    "at most JOBO_REPLY_LLM_MAX, default 20, per run)",
)
@click.option("--max-messages", default=1000, show_default=True, help="Cap on mails read per run")
@click.option(
    "--dump",
    "dump_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Read mail from a local JSON dump instead of Gmail (format: module5/mail_source.py)",
)
@click.option(
    "--own-address",
    "own_addresses",
    multiple=True,
    help="With --dump: skip mail from this address (the user's own); repeatable",
)
@click.option(
    "--rebuild",
    is_flag=True,
    help="Re-read every saved mail by id, re-classify and re-match it, then recompute "
    "outcomes (after the rules or matcher changed)",
)
@click.option(
    "--print-queries",
    is_flag=True,
    help="Print the Gmail searches a run would send and exit (reads no mail, writes nothing)",
)
@click.option("--quiet", is_flag=True, help="Print only the summary and the funnel line")
def replies(
    days: int,
    no_reply_weeks: int,
    llm: bool,
    max_messages: int,
    dump_path: Path | None,
    own_addresses: tuple[str, ...],
    rebuild: bool,
    print_queries: bool,
    quiet: bool,
):
    """Track employer replies to sent applications (read-only on the mailbox).

    Reads mail with Gmail list/get only, matches each reply to an applied job,
    classifies it (received / rejected / interview / assessment / offer),
    stores the history and the latest outcome per job, and marks applications
    with no reply after N weeks.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from db import database
    from module5.funnel import needs_look_rows, reply_funnel
    from module5.mail_source import GmailApiSource, JsonDumpSource
    from module5.tracker import run_queries, track_replies, utc_now

    if quiet:
        logging.basicConfig(level=logging.WARNING)
    else:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )

    if print_queries:
        # Same planner as a real run, but read-only: no init_db / migrations, no
        # new database file, and an unmigrated or empty database just has no jobs.
        planned: list[str] = []
        if database.DB_PATH.exists():
            session = get_session()
            try:
                planned = run_queries(session, utc_now(), days)
            except SQLAlchemyError:
                planned = []
            finally:
                session.close()
        if not planned:
            click.echo("no applied jobs - nothing to search")
            return
        for q in planned:
            click.echo(q)
        return

    init_db()
    session = get_session()

    try:
        source = (
            JsonDumpSource(dump_path, own_addresses=own_addresses)
            if dump_path
            else GmailApiSource()
        )
        summary = track_replies(
            session,
            source,
            days=days,
            no_reply_weeks=no_reply_weeks,
            llm=llm,
            max_messages=max_messages,
            rebuild=rebuild,
        )
    except Exception as e:
        click.echo(f"replies: failed: {type(e).__name__}: {e}", err=True)
        sys.exit(1)

    click.echo(summary.render())
    click.echo(reply_funnel(session, no_reply_weeks=no_reply_weeks).render())
    if quiet:
        return
    flagged = needs_look_rows(session, limit=15)
    if flagged:
        click.echo("")
        click.echo(f"Needs a look (newest {len(flagged)}):")
        for r in flagged:
            domain = (r.from_addr or "?").rpartition("@")[2] or "?"
            click.echo(
                f"  {r.received_at:%Y-%m-%d}  {domain}  [{r.category}]  "
                f"{(r.subject or '')[:80]}"
            )


@cli.command("run-report")
@click.option(
    "--run-log",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    required=True,
    help="The pipeline run's log (data/logs/run_*.log)",
)
@click.option("--json", "as_json", is_flag=True, help="Print the whole report as one JSON object")
@click.option(
    "--verdicts",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="pipeline_verdicts.jsonl to read (default: next to the run log)",
)
def run_report(run_log: Path, as_json: bool, verdicts: Path | None):
    """Post-run triage report: verdicts, apply rate, failure clusters (GHO-44).

    Read-only on jobs, except that it upserts this run's failure-ledger counts
    (idempotent per log).
    """
    from module4 import run_report as rr

    init_db()
    report = rr.build_report(get_session(), run_log, verdicts_path=verdicts)
    if as_json:
        click.echo(json.dumps(report.to_json(), indent=2, default=str))
    else:
        click.echo(rr.render_text(report))


@cli.command("status")
@click.option(
    "--run",
    "run_id",
    default=None,
    help="Show this run instead of the latest: its stamp (20261221_1000), run_<stamp>.log or the log path",
)
@click.option(
    "--last",
    type=click.IntRange(1, 60),
    default=None,
    help="One compact line per run for the last N runs",
)
@click.option("--json", "as_json", is_flag=True, help="Print the result as JSON")
@click.option(
    "--log-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Where the run logs and pipeline_verdicts.jsonl are (default: data/logs)",
)
def status(run_id: str | None, last: int | None, as_json: bool, log_dir: Path | None):
    """A short plain-language summary of the latest pipeline run.

    What was collected, scored and applied, new employer replies, the jobs that
    need you (with links) and anything that went wrong: failed stages, expired
    sign-ins, a stuck run, a missed scheduled run. Read-only and local: it opens
    the jobs database read-only and sends nothing anywhere.
    """
    from module4 import run_status

    if run_id is not None and last is not None:
        raise click.UsageError("--run and --last cannot be combined")
    try:
        report = run_status.status(run=run_id, last=last, log_dir=log_dir)
    except run_status.UnknownRun as exc:
        raise click.ClickException(str(exc))
    if as_json:
        click.echo(json.dumps(report.to_json(), indent=2, default=str))
    else:
        click.echo(run_status.render(report, compact=last is not None))


@cli.group("ledger")
def ledger():
    """The failure ledger: one row per (failure signature, ATS host)."""


@ledger.command("set")
@click.argument("signature")
@click.option("--host", default=None, help="ATS host; omit to update every host with this signature")
@click.option("--bucket", type=click.Choice(["temporary", "fixable", "needs_g"]), default=None)
@click.option("--issue", default=None, help="Paperclip identifier, e.g. GHO-57")
@click.option("--fix-commit", default=None)
@click.option(
    "--status",
    type=click.Choice(["open", "fixing", "fixed", "wont_fix", "needs_g"]),
    default=None,
)
def ledger_set(signature, host, bucket, issue, fix_commit, status):
    """Record triage or a fix for a signature (wont_fix is recorded only)."""
    from module4 import run_report as rr

    init_db()
    # Render inside the session: the commit expires the rows, and a session
    # dropped on return leaves them detached and unreadable (GHO-59).
    with get_session() as session:
        try:
            entries = rr.ledger_set(
                session, signature, host=host, bucket=bucket, issue=issue,
                fix_commit=fix_commit, status=status,
            )
        except LookupError as exc:
            raise click.UsageError(str(exc))
        click.echo(rr.render_ledger(entries))


@ledger.command("list")
@click.option(
    "--status",
    type=click.Choice(["open", "fixing", "fixed", "wont_fix", "needs_g"]),
    default=None,
)
@click.option("--json", "as_json", is_flag=True)
def ledger_list(status, as_json):
    """List ledger entries, most recently seen first."""
    from module4 import run_report as rr

    init_db()
    with get_session() as session:
        entries = rr.ledger_list(session, status)
        if as_json:
            click.echo(json.dumps([rr.ledger_dict(e) for e in entries], indent=2))
        else:
            click.echo(rr.render_ledger(entries))


def _needs_text(rows) -> str:
    if not rows:
        return "Nothing needs you."
    lines = [f"Needs you: {len(rows)} job(s). None of them is retried, or charged an attempt, until you clear it.", ""]
    for job, need in rows:
        lines.append(f"[{need.kind}] job {job.id}: {job.company_name or '?'} - {job.job_title or '?'}")
        lines.append(f"    why:    {need.reason}")
        if need.detail:
            lines.append(f"    detail: {need.detail if len(need.detail) <= 200 else need.detail[:199] + '…'}")
        lines.append(f"    needed: {need.needed}")
        if need.link:
            lines.append(f"    link:   {need.link}")
        lines.append(f"    then:   {need.commands_for(job.id)}")
        lines.append("")
    lines.append("jobo needs check  drops the ones whose LinkedIn posting has closed (no browser, no model).")
    return "\n".join(lines)


def _needs_session():
    init_db()
    return get_session()


@cli.group("needs", invoke_without_command=True)
@click.option("--json", "as_json", is_flag=True, help="Print the list as JSON")
@click.pass_context
def needs(ctx: click.Context, as_json: bool):
    """Jobs jobo cannot finish without you (a question it has no true answer to, a captcha,
    a sign-in, an application that may already have gone out).

    Listed jobs are never retried or charged an attempt until you clear them with
    `answer`, `skip`, `applied` or `check`. jobo never notifies you: run this when you want to.
    """
    if ctx.invoked_subcommand is not None:
        return
    from module4 import needs_you

    with _needs_session() as session:
        rows = needs_you.list_needs(session)
        if as_json:
            click.echo(json.dumps([
                {"job_id": j.id, "company": j.company_name, "title": j.job_title, "job_url": j.job_url,
                 "attempts": j.module4_attempts or 0, **n.to_json(), "commands": n.commands_for(j.id)}
                for j, n in rows
            ], indent=2))
        else:
            click.echo(_needs_text(rows))


def _needs_run(fn, *args, **kwargs):
    from module4 import needs_you

    try:
        return fn(*args, **kwargs)
    except needs_you.NeedsError as e:
        raise click.ClickException(str(e))


@needs.command("answer")
@click.argument("job_id", type=int)
@click.argument("text")
@click.option("--label", default=None, help="Name of the question in your candidate facts (default: the question jobo listed)")
def needs_answer(job_id: int, text: str, label: str | None):
    """Answer a listed job. A question's answer is saved to your private candidate facts (reused on
    every form) and the job is queued once more. For a sent-check, answer yes (marked applied) or no
    (queued again). For a sign-in, TEXT is a note kept on the job only (for example "signed in to
    Google") and the job is queued once more. A captcha cannot be answered."""
    from module4 import needs_you

    with _needs_session() as session:
        click.echo(_needs_run(needs_you.answer, session, job_id, text, label=label).message)


@needs.command("skip")
@click.argument("job_id", type=int)
def needs_skip(job_id: int):
    """Drop a listed job for good."""
    from module4 import needs_you

    with _needs_session() as session:
        click.echo(_needs_run(needs_you.skip, session, job_id))


@needs.command("applied")
@click.argument("job_id", type=int)
@click.option("--on", "on", default=None, help="The day you applied, YYYY-MM-DD (default: today)")
def needs_applied(job_id: int, on: str | None):
    """You applied yourself: mark the job applied (it is never sent twice; replies are tracked)."""
    from module4 import needs_you

    day = None
    if on:
        try:
            day = datetime.strptime(on, "%Y-%m-%d").date()
        except ValueError:
            raise click.UsageError("--on takes a date as YYYY-MM-DD")
    with _needs_session() as session:
        click.echo(_needs_run(needs_you.mark_applied_by_user, session, job_id, on=day))


@needs.command("check")
@click.option("--limit", type=int, default=None, help="Look at no more than N listed jobs")
def needs_check(limit: int | None):
    """Drop listed jobs whose LinkedIn posting has closed (one paced HTTP request each; no browser,
    no model, nothing sent)."""
    from module4 import needs_you

    with _needs_session() as session:
        r = needs_you.check(session, limit=limit)
        click.echo(
            f"Checked {r.looked_at} LinkedIn posting(s): {len(r.closed)} closed (left the list), "
            f"{r.still_open} still open, {r.unknown} could not be read (left alone); "
            f"{r.skipped} not on LinkedIn (nothing to check without a browser)."
        )
        if r.closed:
            click.echo("  closed: " + ", ".join(f"job {i}" for i in r.closed))


@cli.group("passwords")
def passwords():
    """Job-site passwords live only in Bitwarden (see README: Job-site passwords)."""


@passwords.command("import")
@click.option("--yes", is_flag=True, help="Write to Bitwarden (the default is a dry run that writes nothing)")
@click.pass_context
def passwords_import(ctx: click.Context, yes: bool):
    """Copy the old passwords in secrets.json (account_password, site_passwords) into Bitwarden.

    Dry run by default: prints which items it would create or skip (hosts only, never a password)
    and writes nothing. --yes writes. Safe to run twice: existing items are skipped. Bitwarden must
    be unlocked (BW_SESSION or the session file).
    """
    from module4 import passwords_import as importer

    ctx.exit(importer.run(yes=yes, echo=click.echo))


@cli.command("auth-check")
@click.option(
    "--stage",
    required=True,
    help="Which gate this is, for the log/verdict (e.g. pipeline, triage)",
)
def auth_check(stage: str):
    """Can Claude authenticate? The sign-in gate for scripts/daily_pipeline.sh.

    Exit 0 = proceed (also when the check itself could not tell), exit 77 = the Claude login
    expired and cannot be refreshed (GHO-77): every Claude stage would fail, so stop the run.
    There is no usage gate: a model that runs out of usage is handled where it happens (the
    apply and triage stages switch to the fallback model). stdout is one JSON object for the
    verdict line; stderr is one human log line.
    """
    auth = claude_auth.check_auth()
    auth_msg = claude_auth.gate_message(auth, stage)
    if auth_msg:
        click.echo(auth_msg, err=True)
    decision = "FAILED_CLAUDE_AUTH" if auth.failed else "OK"
    click.echo(json.dumps({"gate": stage, "decision": decision, "claude_auth": auth.record()}))
    sys.exit(claude_auth.AUTH_EXIT if auth.failed else 0)


@cli.command("email-apply")
@click.argument("job_id", type=int)
@click.option("--mailto", default="", help="The posting's mailto: href (default: the one in the job's last status)")
@click.option("--draft", "how", flag_value="draft", default=True, help="Create a Gmail draft only (default)")
@click.option("--send", "how", flag_value="send", help="Write and send the email now")
@click.option("--send-draft", "how", flag_value="send-draft", help="Send the job's parked email draft, with the current resume attached")
def email_apply_cmd(job_id: int, mailto: str, how: str):
    """Apply to one mailto-only posting by email from the candidate's Gmail.

    Counts a sent email as submitted (module4_last_status keeps the Gmail
    message id); a draft parks the job as email_draft: with the draft id.
    """
    from db.models import JobModel
    from module4 import email_apply, persist
    from policy import personal

    logging.basicConfig(level=logging.INFO)
    problem = personal.final_resume_problem()
    if problem:
        raise click.ClickException(problem)
    session = get_session()
    try:
        job = session.get(JobModel, job_id)
        if job is None:
            raise click.ClickException(f"no job {job_id}")
        if job.applied:
            raise click.ClickException(f"job {job_id} is already applied: {job.module4_last_status}")
        if how == "send-draft":
            parked = email_apply.parked_draft(job.module4_last_status)
            if not parked:
                raise click.ClickException(f"job {job_id} has no parked email draft")
            mid = email_apply.send_draft(parked[0], job.id)
            persist.mark_applied(session, job, status=email_apply.sent_status(mid, parked[1]))
            click.echo(f"job {job_id}: sent draft {parked[0]} to {parked[1]} (gmail id {mid})")
            return
        target = email_apply.parse_mailto(mailto or job.module4_last_status)
        if not target:
            raise click.ClickException(f"no mailto address for job {job_id}; pass --mailto")
        res = email_apply.apply_by_email(job, target, job.module4_last_status or "", how=how)
        if res.sent:
            persist.mark_applied(session, job, status=res.status)
        else:
            persist.mark_status(session, job, res.status)
        click.echo(f"To: {res.to}\nSubject: {res.subject}\nAttachments: {', '.join(res.files)}\n")
        click.echo(res.body)
        click.echo(f"\nstatus: {res.status}")
    finally:
        session.close()


@cli.command("doctor")
@click.option("--json", "as_json", is_flag=True, help="Print the checks as JSON")
@click.option(
    "--offline",
    is_flag=True,
    help="Report items that need a real login (Gmail OAuth client/token, LinkedIn "
    "session, OpenCode sign-in) as SKIP instead of checking them (tests, fresh clones)",
)
def doctor(as_json: bool, offline: bool):
    """Check this machine is ready to run jobo: one line per item, with a fix.

    Exit 0 when nothing is MISSING (WARN items are optional, SKIP items were
    not checked). Never prints the account password.
    """
    from jobo_setup import doctor as checks_mod

    checks = checks_mod.run_checks(offline=offline)
    render = checks_mod.to_json if as_json else checks_mod.render
    click.echo(render(checks, offline=offline))
    sys.exit(checks_mod.exit_code(checks))


if __name__ == "__main__":
    cli()
