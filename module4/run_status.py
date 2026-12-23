"""`jobo status`: one short, plain-language summary of a pipeline run, on demand.

This replaces the old automatic run summary (that script is deleted): nothing
is sent anywhere any more. You ask, you get the answer.

Strictly read-only and local:
  * the jobs database is opened read-only (SQLite `mode=ro`), is never created when
    missing, and no migration runs. `jobo run-report` upserts failure-ledger rows; this
    module only uses its pure helpers (find_verdict, jobs_from_log, claude_auth_cause,
    signature_for, suggested_bucket);
  * the only other inputs are data/logs/run_<STAMP>.log, data/logs/pipeline_verdicts.jsonl
    and, to learn the schedule, `crontab -l` (read-only, 5 second limit, replaceable in tests);
  * no network, no Gmail, no chat message, no webhook.

What it reuses instead of re-deriving: the verdict line scripts/daily_pipeline.sh writes
per run (per-stage verdicts), the counter lines each stage prints into the log (collected,
enriched, prefilter drops and reasons, triage and apply counts), the funnel's run window
and should_apply count (module4/funnel.py compute_funnel), run-report's Claude-auth detection,
the one "needs you" list (module4/needs_you.py list_needs: the same jobs `jobo needs` shows), the
cool-down and email-draft parks the apply stage writes into module4_last_status (counted as
"waiting", never as needs-you), and the reply tables of module5.

Times: run logs are naive LOCAL time. jobs.first_seen_at (what the funnel window filters on)
and job_replies.recorded_at are naive UTC, so the log's window is converted to UTC before
it is compared with them. Nothing here filters on the columns stored in local time
(module4_submitted_at, module4_closed_at). "Replies since the previous run" are the
replies recorded after the previous run ended (its own reply stage has run by then) and,
for an older run, up to the moment that run ended.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from db.models import JobModel, JobReplyModel
from module3.claude_auth import FIX_HINT
from module4 import application_caps, email_apply, model_usage, needs_you
from module4 import run_report as rr
from module4.funnel import compute_funnel, run_window_from_log
from policy import host, job_filters

# A run whose log has no finished marker and has not been written to for this long
# is reported as stuck (the old automatic summary's rule: > 240 min). One apply job can take
# a while, and the apply stage logs a line per step, so silence means trouble.
STUCK_MINUTES = 240
STUCK_ENV = "JOBO_STATUS_STUCK_MINUTES"

# Scheduled run times (local). JOBO_RUN_HOURS="10,22" or "10:00,22:30" wins, then the
# daily_pipeline.sh lines of `crontab -l` for this checkout (the setup wizard installs
# 0 10 and 0 22), then, when the crontab has no such line, this default (not on macOS,
# where runs are manual for now: no crontab line = no schedule). If the crontab
# cannot be read, or a daily_pipeline.sh line is not a simple one, the schedule is
# unknown and the missed-run check is skipped rather than guessed; JOBO_RUN_HOURS=off
# (or none) skips it on purpose, and an unusable value skips it too (never a silent default).
# A slot is (hour, minute, weekdays) with Python weekdays (Mon=0), None = every day.
Slot = tuple[int, int, "frozenset[int] | None"]
DEFAULT_SLOTS: tuple[Slot, ...] = ((10, 0, None), (22, 0, None))
CRONTAB_TIMEOUT_SEC = 5
SCHEDULE_OFF = {"off", "none"}  # JOBO_RUN_HOURS=off turns the missed-run check off
SCHEDULE_ENV = "JOBO_RUN_HOURS"
# A slot counts as missed when no run STARTED in [slot - EARLY, slot + LATE] and the
# slot is at least WAIT old, within the last LOOKBACK hours and not before the oldest
# known run (so a fresh install or pruned logs never read as missed runs).
SLOT_EARLY_MIN = 10
SLOT_LATE_MIN = 90
SLOT_WAIT_MIN = 30
MISSED_LOOKBACK_HOURS = 48

LIST_CAP = 10  # "needs you" rows shown in text; --json has them all

RUN_LOG_RE = re.compile(r"^run_(\d{8}_\d{4})\.log$")
STAMP_FMT = "%Y%m%d_%H%M"

OVERALL_WORDS = {
    "OK": "every stage finished fine",
    "FAILED": "finished, but a stage had a problem",
    "STOPPED_MODELS_OUT": "finished early: both models were out of usage, so some jobs are left queued",
    "SKIPPED_OVERLAP": "skipped: the previous run was still going",
    "FAILED_GMAIL_AUTH": "stopped: Gmail sign-in expired",
    "FAILED_CLAUDE_AUTH": "stopped: Claude sign-in expired",
}
# One word for the compact --last line.
SHORT_OVERALL = {
    "OK": "ok",
    "FAILED": "had problems",
    "SKIPPED_OVERLAP": "skipped",
    "STOPPED_MODELS_OUT": "models out",
    "FAILED_GMAIL_AUTH": "sign-in failed",
    "FAILED_CLAUDE_AUTH": "sign-in failed",
}
# Prefilter drop reasons (policy/job_filters.py) in plain words; others: underscores -> spaces.
REASON_WORDS = {
    job_filters.REASON_INTERNSHIP: "internships",
    job_filters.REASON_QA: "QA/testing roles",
    job_filters.REASON_NON_TECH: "non-tech roles",
    job_filters.REASON_TOO_SENIOR: "too senior",
    job_filters.REASON_LOW_PAY: "low pay",
}
SKIP_WORDS = {
    "SKIPPED_OVERLAP": "the previous run was still going",
}
STAGE_NAMES = {
    "collector": "Gmail collector",
    "jobfound": "jobfound collector",
    "replies": "reply tracking",
    "needs_check": "needs-you check",
    "enrich": "enrich",
    "prefilter": "prefilter",
    "triage": "triage",
    "apply": "apply",
    "directsdk_patch": "apply-agent patch check",  # stage removed; kept so older run logs still read
    "claude_auth": "Claude sign-in check",
}
QUIET_VERDICTS = {"OK", "DISABLED"}

# Parks that only wait (a cool-down, an email draft) are never needs: they are counted in a run's
# set-aside numbers (ASIDE_WORDS) and never listed. The needs-you list is module4/needs_you.py.
# run-report's needs_g signatures for jobs stuck THIS run that are not on the needs-you list (a signed-out
# LinkedIn, a photo form, ...): run-wide or policy causes, shown apart from the list.
NEEDS_G_WORDS = {
    "personal:id_or_dob": "asks for an ID number, date of birth or marks you have not given",
    "personal:photo": "asks for a photo",
    "personal:address": "needs a street address or postal code",
    "personal:disclosures": "asks for disclosures only you can answer",
    "signin:linkedin": "needs a LinkedIn sign-in",
    "signin:oauth_only": "only signs in with Google/Apple/SSO",
    "signin:required": "needs a sign-in the agent cannot do",
    "account:exists_password": "an account already exists and its password is unknown",
    "field:no_true_option": "a required answer is missing from the site's own list",
    "captcha:wall_parked": "a captcha wall that cannot be passed automatically",
}
# Where run-report says a Claude sign-in error was seen, in words.
AUTH_WHERE = {"gate": "the sign-in check before the run", "pipeline": "the run"}
NEEDS_G_FALLBACK = "only a person can clear this (the run log has the details)"

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_COUNTER_RE = re.compile(r"^ {0,2}([A-Za-z][A-Za-z0-9 ()/'-]*?):\s+(\d+)\b")
_REASON_RE = re.compile(r"^ {4}([\w:. -]+?):\s+(\d+)\s*$")
_EMAIL_LINE_RE = re.compile(r"^\s+By email:\s+(\d+) sent, (\d+) drafted")
_STAGE_START_RE = re.compile(r"=== (\w+) starting ===")
_STAGE_OK_RE = re.compile(r"=== (\w+) OK ===")
_STAGE_FAIL_RE = re.compile(r"!!! (\w+) (FAILED|COMPLETED BUT DEGRADED)")
_FINISHED_RE = re.compile(
    r"=== run (?:complete|skipped|stopped)|Another pipeline instance is already running"
    r"|Gmail auth appears expired|Could not take .* Skipping this slot"
)
_GMAIL_AUTH_RE = re.compile(r"invalid_grant|Requested entity was not found|HttpError 401")


# ------------------------------------------------------------------ data


@dataclass
class RunLog:
    stamp: str
    path: Path
    start: datetime  # naive local, from the file name


@dataclass
class RunStatus:
    run_id: str
    log: str
    started: str
    last_activity: str | None
    duration_min: int | None
    state: str  # finished | running | stuck
    overall: str | None
    overall_text: str
    stages: list[dict] = field(default_factory=list)
    collected: dict[str, int] = field(default_factory=dict)
    enrich: dict | None = None
    prefilter: dict | None = None
    triage: dict | None = None
    apply: dict | None = None
    replies: dict | None = None
    models: dict | None = None  # which model ran how many jobs, when jobo switched (model_usage)
    needs_you: list[dict] = field(default_factory=list)
    also_stuck: list[dict] = field(default_factory=list)  # stuck this run, only you can fix, NOT on the needs-you list
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    skipped_for: dict | None = None  # the unfinished run a SKIPPED_OVERLAP stub gave way to

    def to_json(self) -> dict:
        return asdict(self)


# ------------------------------------------------------------------ runs


REPO = Path(__file__).resolve().parent.parent


def default_log_dir() -> Path:
    """data/logs, where scripts/daily_pipeline.sh writes run_<STAMP>.log and the verdicts."""
    return REPO / "data" / "logs"


def default_db_path() -> Path:
    """The jobs database, honouring JOBO_DB_PATH at call time (as db.database does at import)."""
    from db import database

    raw = os.environ.get("JOBO_DB_PATH")
    return Path(raw) if raw else Path(database.DB_PATH)


def list_runs(log_dir: Path) -> list[RunLog]:
    """Run logs in the directory, oldest first. A missing directory is just no runs."""
    runs: list[RunLog] = []
    if not log_dir.is_dir():
        return runs
    for p in log_dir.iterdir():
        m = RUN_LOG_RE.match(p.name)
        if not m or not p.is_file():
            continue
        try:
            start = datetime.strptime(m.group(1), STAMP_FMT)
        except ValueError:
            continue
        runs.append(RunLog(stamp=m.group(1), path=p, start=start))
    runs.sort(key=lambda r: r.stamp)
    return runs


class UnknownRun(LookupError):
    pass


class AmbiguousRun(UnknownRun):
    pass


def resolve_run(arg: str, runs: list[RunLog]) -> RunLog | None:
    """A run by stamp (20261221_1000), file name or path; a unique stamp prefix also works.

    None when nothing matches; AmbiguousRun (naming the matches) when a prefix matches several."""
    name = Path(arg.strip()).name
    stamp = name[4:] if name.startswith("run_") else name
    stamp = stamp[:-4] if stamp.endswith(".log") else stamp
    for r in runs:
        if r.stamp == stamp:
            return r
    hits = [r for r in runs if stamp and r.stamp.startswith(stamp)]
    if len(hits) > 1:
        shown = ", ".join(r.stamp for r in hits[-6:])
        raise AmbiguousRun(
            f"{arg!r} is ambiguous: it matches {len(hits)} runs ({'... ' if len(hits) > 6 else ''}{shown}). "
            "Give more of the stamp."
        )
    return hits[0] if hits else None


def _verdict_starts(verdicts_path: Path) -> list[datetime]:
    """Start times named by the `log` field of every verdict line (log files may be pruned)."""
    out: list[datetime] = []
    if not verdicts_path.is_file():
        return out
    with verdicts_path.open(errors="replace") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            m = RUN_LOG_RE.match(Path(str(rec.get("log") or "")).name)
            if m:
                try:
                    out.append(datetime.strptime(m.group(1), STAMP_FMT))
                except ValueError:
                    pass
    return out


# ------------------------------------------------------------------ log


@dataclass
class LogFacts:
    stages: dict[str, dict] = field(default_factory=dict)  # name -> {status, counters, reasons}
    finished: bool = False
    gmail_auth: bool = False


def parse_log(path: Path) -> LogFacts:
    """Per-stage status and the counter lines each stage printed into the run log."""
    facts = LogFacts()
    current: str | None = None
    with path.open(errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            if _FINISHED_RE.search(line):
                facts.finished = True
            m = _STAGE_START_RE.search(line)
            if m:
                current = m.group(1)
                facts.stages[current] = {"status": "running", "counters": {}, "reasons": {}}
                continue
            m = _STAGE_OK_RE.search(line)
            if m and m.group(1) in facts.stages:
                facts.stages[m.group(1)]["status"] = "ok"
                current = None
                continue
            m = _STAGE_FAIL_RE.search(line)
            if m and m.group(1) in facts.stages:
                facts.stages[m.group(1)]["status"] = (
                    "degraded" if "DEGRADED" in m.group(2) else "failed"
                )
                current = None
                continue
            if current is None or line.startswith("["):
                continue
            st = facts.stages[current]
            if current == "collector" and _GMAIL_AUTH_RE.search(line):
                facts.gmail_auth = True
            m = _EMAIL_LINE_RE.match(line)
            if m:
                st["counters"]["emailed"] = int(m.group(1))
                st["counters"]["email_drafted"] = int(m.group(2))
                continue
            m = _COUNTER_RE.match(line)
            if m:
                st["counters"][m.group(1).strip()] = int(m.group(2))
                continue
            m = _REASON_RE.match(line)
            if m and current == "prefilter":
                st["reasons"][m.group(1).strip()] = int(m.group(2))
    return facts


# ------------------------------------------------------------------ database


def open_readonly_session(db_path: Path) -> Session | None:
    """A read-only session on an existing database file, else None (never creates one)."""
    if not db_path.is_file():
        return None
    uri = f"file:{quote(str(db_path))}?mode=ro"

    def connect() -> sqlite3.Connection:
        # mode=ro is what makes writes impossible (SQLite refuses them at the file level).
        return sqlite3.connect(uri, uri=True, timeout=5)

    engine = create_engine("sqlite://", creator=connect)
    return Session(engine)


def _utc_naive(local: datetime) -> datetime:
    """Naive local time -> naive UTC (job_replies times are naive UTC)."""
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def _short(text: str, n: int = 110) -> str:
    text = _EMAIL_RE.sub("<email>", " ".join((text or "").split()))
    return text if len(text) <= n else text[: n - 1] + "…"


def _detail(status: str, prefix: str) -> str:
    rest = status.strip()[len(prefix):]
    return (rest.split("|", 1)[1] if "|" in rest else rest).strip(" :")


def _waiting_kind(status: str | None, now: datetime) -> str | None:
    """'email_draft' / 'app_cap' for a park that only waits (not a need), else None."""
    if email_apply.is_parked(status):
        return "email_draft"
    if application_caps.is_parked(status, now.astimezone(timezone.utc)):  # naive local -> aware UTC
        return "app_cap"
    return None


def _need_reason(need: needs_you.Need) -> str:
    """The need's plain reason; a possibly-sent job also says what the agent had done."""
    if need.kind == needs_you.SENT_CHECK and need.detail:
        return f"{need.reason}: {_short(need.detail, 90)}"
    return need.reason


# ------------------------------------------------------------------ replies


def replies_window(session: Session, lo: datetime | None, hi: datetime | None) -> dict | None:
    """New employer replies recorded in (lo, hi] (naive UTC): counts, plus companies for
    interviews, assessments and offers. None when the reply tables do not exist yet."""
    from module5.funnel import reply_schema_ready
    from module5.tracker import confident_clause

    if not reply_schema_ready(session):
        return None
    q = session.query(JobReplyModel).filter(confident_clause())
    q = q.filter(JobReplyModel.category.in_(("rejected", "interview", "assessment", "offer")))
    flagged = session.query(JobReplyModel).filter(JobReplyModel.needs_review == 1)
    if lo is not None:
        q = q.filter(JobReplyModel.recorded_at > lo)
        flagged = flagged.filter(JobReplyModel.recorded_at > lo)
    if hi is not None:
        q = q.filter(JobReplyModel.recorded_at <= hi)
        flagged = flagged.filter(JobReplyModel.recorded_at <= hi)
    rows = q.all()
    ids = {r.job_id for r in rows if r.job_id is not None}
    names = (
        {j.id: j.company_name for j in session.query(JobModel).filter(JobModel.id.in_(sorted(ids))).all()}
        if ids else {}
    )
    out: dict = {"rejected": 0, "interview": [], "assessment": [], "offer": [], "needs_look": flagged.count()}
    seen: set[tuple[int | None, str]] = set()
    for r in rows:
        key = (r.job_id, r.category)
        if key in seen:  # several mails about one job and kind are one event
            continue
        seen.add(key)
        if r.category == "rejected":
            out["rejected"] += 1
        else:
            out[r.category].append(names.get(r.job_id) or "an unknown company")
    return out


# ------------------------------------------------------------------ needs you


def needs_you_rows(
    session: Session, attempted: set[int], touched: set[int], now: datetime
) -> tuple[list[dict], dict[str, int], list[dict]]:
    """(the needs-you list, this run's touched jobs set aside by kind, stuck-this-run extras).

    The list is exactly module4/needs_you.list_needs: every job waiting for a person, whatever run
    put it there (it waits until someone acts), so it is the same set `jobo needs` prints. The
    set-aside counts are this run's touched jobs on that list (by need kind) plus the ones that
    only wait (cool-down, email draft). The extras are this run's stuck jobs run-report files under
    needs_g that are NOT on the list (a signed-out LinkedIn, a photo form): causes of the run, not
    jobs waiting for an answer."""
    out: list[dict] = []
    aside: dict[str, int] = {}
    listed: set[int] = set()
    for job, need in needs_you.list_needs(session):
        listed.add(job.id)
        if job.id in touched:
            aside[need.kind] = aside.get(need.kind, 0) + 1
        out.append({
            "job_id": job.id, "company": job.company_name, "title": job.job_title, "kind": need.kind,
            "reason": _need_reason(need), "detail": _short(need.detail, 200),
            "link": need.link or job.job_url, "this_run": job.id in touched,
        })
    extras: list[dict] = []
    rows = (
        session.query(JobModel)
        .filter(JobModel.applied.isnot(True))
        .filter(JobModel.module4_last_status.isnot(None))
        .all()
    )
    for r in rows:
        if r.id in listed:
            continue
        status = r.module4_last_status or ""
        kind = _waiting_kind(status, now)
        if kind:
            if r.id in touched:
                aside[kind] = aside.get(kind, 0) + 1
        elif r.id in attempted and r.module4_outcome == "stuck":
            sig = rr.signature_for(status, r.company_name)
            if rr.suggested_bucket(sig) == "needs_g":
                extras.append({
                    "job_id": r.id, "company": r.company_name, "title": r.job_title, "kind": sig,
                    "reason": NEEDS_G_WORDS.get(sig, NEEDS_G_FALLBACK), "link": r.job_url,
                })
    extras.sort(key=lambda d: d["job_id"])
    return out, aside, extras


# ------------------------------------------------------------------ schedule


def _parse_slot_list(raw: str) -> list[tuple[int, int]] | None:
    """Hours or HH:MM times from JOBO_RUN_HOURS; None when any token is not one."""
    out: list[tuple[int, int]] = []
    for tok in raw.replace(";", ",").split(","):
        tok = tok.strip()
        if not tok:
            continue
        m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?", tok)
        if not m or int(m.group(1)) > 23 or int(m.group(2) or 0) > 59:
            return None
        slot = (int(m.group(1)), int(m.group(2) or 0))
        if slot not in out:
            out.append(slot)
    return sorted(out) or None


def _cron_field(text: str, lo: int, hi: int) -> set[int] | None:
    """Numbers of a simple cron field (5, 1,3 or 1-5, and lists of those); None for anything
    else (`*`, steps such as */5, names)."""
    out: set[int] = set()
    for part in text.split(","):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            return None
        first = int(m.group(1))
        last = int(m.group(2)) if m.group(2) else first
        if first < lo or last > hi or first > last:
            return None
        out.update(range(first, last + 1))
    return out


def _cron_slots(tab: str, root: Path | None) -> list[Slot] | None:
    """Slots of this checkout's daily_pipeline.sh lines: [] when there is none, None when a
    line is not a simple "minute hour * * weekday command" one (then the schedule is unknown)."""
    out: list[Slot] = []
    for line in tab.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "scripts/daily_pipeline.sh" not in s:
            continue
        if root is not None and str(root) not in s:
            continue
        parts = s.split(None, 5)
        if len(parts) < 6 or parts[2] != "*" or parts[3] != "*":
            return None
        minutes, hours = _cron_field(parts[0], 0, 59), _cron_field(parts[1], 0, 23)
        if minutes is None or hours is None:
            return None
        days: frozenset[int] | None = None
        if parts[4] != "*":
            raw = _cron_field(parts[4], 0, 7)  # cron: 0 and 7 are Sunday
            if raw is None:
                return None
            days = frozenset((d + 6) % 7 for d in raw)  # -> Python weekday, Mon=0
        for h in sorted(hours):
            for mi in sorted(minutes):
                if (h, mi, days) not in out:
                    out.append((h, mi, days))
    return sorted(out, key=lambda t: (t[0], t[1], sorted(t[2] or ())))


_UNREAD = object()


def _on_macos() -> bool:
    return host.is_macos()


def schedule_slots(
    *, env: dict | None = None, crontab_text: str | None | object = _UNREAD, root: Path | None = None
) -> tuple[list[Slot] | None, str]:
    """(scheduled run times, where they came from); slots None = schedule unknown.

    crontab_text: None means `crontab -l` could not be read."""
    raw = ((os.environ if env is None else env).get(SCHEDULE_ENV) or "").strip()
    if raw:
        if raw.lower() in SCHEDULE_OFF:
            return None, f"off ({SCHEDULE_ENV}={raw})"
        slots = _parse_slot_list(raw)
        if slots is None:  # a typo must not silently turn into some other schedule
            return None, (
                f"unknown ({SCHEDULE_ENV}={raw!r} not understood; use hours like 10,22 or 10:00,22:30, or off)"
            )
        return [(h, m, None) for h, m in slots], SCHEDULE_ENV
    if crontab_text is _UNREAD or crontab_text is None:
        return None, "unknown (crontab could not be read)"
    cron = _cron_slots(str(crontab_text), root)
    if cron is None:
        return None, "unknown (a daily_pipeline.sh crontab line is not a simple schedule)"
    if cron:
        return cron, "crontab"
    if _on_macos():
        return None, "off (runs are manual on macOS; set JOBO_RUN_HOURS to check for missed ones)"
    return list(DEFAULT_SLOTS), "default"


def read_crontab_safely() -> str | None:
    """`crontab -l` (read-only, CRONTAB_TIMEOUT_SEC), None when it cannot be read in time."""
    try:
        from jobo_setup.doctor import read_crontab

        return read_crontab(timeout=CRONTAB_TIMEOUT_SEC)
    except Exception:  # timeout, no permission, missing binary: the schedule is just unknown
        return None


def missed_slots(
    run_starts: list[datetime],
    slots: list[Slot],
    now: datetime,
) -> list[datetime]:
    """Scheduled slots in the last MISSED_LOOKBACK_HOURS that no run started near."""
    if not run_starts or not slots:
        return []
    earliest = min(run_starts)
    horizon = now - timedelta(hours=MISSED_LOOKBACK_HOURS)
    missed: list[datetime] = []
    day0 = (now - timedelta(hours=MISSED_LOOKBACK_HOURS)).replace(hour=0, minute=0, second=0, microsecond=0)
    for d in range((now.date() - day0.date()).days + 1):
        base = day0 + timedelta(days=d)
        for h, m, days in slots:
            slot = base.replace(hour=h, minute=m)
            if days is not None and slot.weekday() not in days:
                continue
            if slot < horizon or slot < earliest or slot > now - timedelta(minutes=SLOT_WAIT_MIN):
                continue
            lo, hi = slot - timedelta(minutes=SLOT_EARLY_MIN), slot + timedelta(minutes=SLOT_LATE_MIN)
            if not any(lo <= s <= hi for s in run_starts):
                missed.append(slot)
    return sorted(missed)


SOURCE_WORDS = {SCHEDULE_ENV: SCHEDULE_ENV, "crontab": "your crontab", "default": "the default 10:00 and 22:00"}


def missed_run_problems(
    runs: list[RunLog], verdicts_path: Path, now: datetime, *,
    slots: tuple[list[Slot] | None, str] | None = None,
) -> list[str]:
    """One line per missed slot; none when the schedule is unknown (nothing is guessed)."""
    if slots is None:
        slots = schedule_slots(crontab_text=read_crontab_safely(), root=REPO)
    found, source = slots
    if found is None:
        return []
    starts = [r.start for r in runs] + _verdict_starts(verdicts_path)
    ask = ("Is the machine on and was a run started?" if _on_macos()
           else "Is the machine on and cron installed? `jobo doctor` checks cron.")
    return [
        f"missed run: nothing started for the {slot:%H:%M} slot on {slot:%a %d %b} "
        f"(slot from {SOURCE_WORDS.get(source, source)}). {ask}"
        for slot in missed_slots(starts, found, now)
    ]


# ------------------------------------------------------------------ build


def _run_end(run: RunLog) -> datetime:
    """When a run's log was last written to: its last timestamped line, else the file time."""
    try:
        return run_window_from_log(run.path)[1]
    except (ValueError, OSError):
        return datetime.fromtimestamp(run.path.stat().st_mtime)


def _stuck_minutes() -> int:
    try:
        return max(1, int(os.environ.get(STUCK_ENV, STUCK_MINUTES)))
    except ValueError:
        return STUCK_MINUTES


def _fmt_age(minutes: int) -> str:
    return f"{minutes} min" if minutes < 120 else f"{minutes / 60:.1f} h"


def build_status(
    run: RunLog,
    runs: list[RunLog],
    *,
    verdicts_path: Path,
    session: Session | None,
    now: datetime,
    stuck_minutes: int | None = None,
) -> RunStatus:
    """The status of one run. `runs` (oldest first) gives the previous run for the reply window."""
    stuck_minutes = stuck_minutes or _stuck_minutes()
    verdict = rr.find_verdict(run.path, verdicts_path)
    facts = parse_log(run.path)
    try:
        start, end = run_window_from_log(run.path)
    except (ValueError, OSError):
        start = run.start
        end = datetime.fromtimestamp(run.path.stat().st_mtime)
    mtime = datetime.fromtimestamp(run.path.stat().st_mtime)
    overall = (verdict or {}).get("overall")
    finished = bool(verdict) or facts.finished
    age_min = max(0, int((now - mtime).total_seconds() // 60))
    state = "finished" if finished else ("stuck" if age_min > stuck_minutes else "running")

    if overall:
        overall_text = OVERALL_WORDS.get(overall, str(overall).replace("_", " ").lower())
    elif state == "finished":
        overall_text = "finished (no verdict line was recorded)"
    elif state == "stuck":
        overall_text = f"not finished and silent for {_fmt_age(age_min)}"
    else:
        overall_text = f"not finished yet, last log line {_fmt_age(age_min)} ago"

    st = RunStatus(
        run_id=run.stamp, log=str(run.path), started=run.start.isoformat(timespec="minutes"),
        last_activity=mtime.isoformat(timespec="minutes"),
        duration_min=int((end - start).total_seconds() // 60) if finished else None,
        state=state, overall=overall, overall_text=overall_text,
        stages=[{"stage": s.get("stage"), "verdict": s.get("verdict")} for s in (verdict or {}).get("stages") or []],
    )

    def counters(stage: str) -> dict:
        return (facts.stages.get(stage) or {}).get("counters") or {}

    # --- what happened, from the stage counter lines in the log
    gm, jf = counters("collector"), counters("jobfound")
    if "New jobs" in gm:
        st.collected["gmail_alerts"] = gm["New jobs"]
    if "Inserted" in jf:
        st.collected["jobfound"] = jf["Inserted"]
    en = counters("enrich")
    if "Attempted" in en:
        st.enrich = {"attempted": en["Attempted"], "succeeded": en.get("Succeeded", 0), "failed": en.get("Failed", 0)}
    pf = counters("prefilter")
    if "Dropped" in pf:
        st.prefilter = {
            "dropped": pf["Dropped"], "kept": pf.get("Kept"),
            "reasons": dict(sorted(facts.stages["prefilter"]["reasons"].items(), key=lambda kv: -kv[1])[:3]),
        }
    tr = counters("triage")
    if "Attempted" in tr:
        st.triage = {
            "scored": tr.get("Phase 1 run", 0), "failed": tr.get("Failed", 0), "good_fits": None,
            # Pressing dead postings found before scoring (their own counter line).
            "closed": tr.get("Closed (dead listing)", 0),
        }
    ap = counters("apply")
    if "Attempted" in ap:
        st.apply = {
            "attempted": ap["Attempted"],
            "applied": ap.get("APPLICATIONS SENT", 0),
            "closed": ap.get("Closed (dead job)", 0),
            "already_applied": ap.get("Already applied", 0),
            "failed": ap.get("Failed", 0),
            "may_have_been_sent": ap.get("May have been sent", 0),
            "captcha_parked": ap.get("hCaptcha walls", 0),
            "address_parked": ap.get("Address required", 0),
            "emailed": ap.get("emailed", 0),
            "email_drafted": ap.get("email_drafted", 0),
            "set_aside": {},
        }

    st.models = model_usage.summary(run.path, start, end if finished else now)

    # --- what the database knows (read-only)
    seen = rr.jobs_from_log(run.path)
    if session is None:
        st.notes.append("jobs database not found: good-fit counts, replies and the needs-you list are unavailable")
    else:
        try:
            # jobs.first_seen_at is naive UTC; the log's window is naive local time.
            fun = compute_funnel(
                session, since=_utc_naive(start), until=_utc_naive(end + timedelta(seconds=1))
            )
            if st.triage is not None:
                st.triage["good_fits"] = fun.should_apply_total
            elif fun.should_apply_total:
                st.triage = {"scored": None, "failed": 0, "good_fits": fun.should_apply_total}
            rows, aside, extras = needs_you_rows(session, seen.attempted, seen.touched, now)
            st.needs_you = rows
            st.also_stuck = extras
            if st.apply is not None:
                st.apply["set_aside"] = aside
            idx = runs.index(run) if run in runs else -1
            prev = runs[idx - 1] if idx > 0 else None
            is_latest = idx == len(runs) - 1
            rep = replies_window(
                session,
                _utc_naive(_run_end(prev)) if prev else None,
                None if is_latest else _utc_naive(end),
            )
            if rep is not None:
                rep["since"] = prev.stamp if prev else None
            st.replies = rep
        except SQLAlchemyError:
            st.notes.append(
                "jobs database could not be read (damaged, or from an old version?): "
                "some sections are missing"
            )

    # --- problems
    models_out = st.models["out"]
    for stage, why in models_out.items():
        st.problems.append(f"{STAGE_NAMES.get(stage, stage)}: stopped, {why}; "
                           "the jobs it did not reach stay queued, nothing was charged")
    for stg in st.stages:
        v = str(stg.get("verdict"))
        name = STAGE_NAMES.get(str(stg.get("stage")), str(stg.get("stage")))
        if v in QUIET_VERDICTS:
            continue
        if v in ("FAILED_CLAUDE_AUTH", "FAILED_GMAIL_AUTH") or (stg.get("stage") == "claude_auth" and v == "FAILED"):
            continue  # reported once below with the fix
        if v == "MODELS_OUT":
            if str(stg.get("stage")) not in models_out:
                st.problems.append(f"{name}: stopped, both models were out of usage; jobs are left queued")
        elif v == "DEGRADED":
            st.problems.append(f"{name}: finished, but with trouble (the run log has the details)")
        elif v.startswith("SKIPPED"):
            why = SKIP_WORDS.get(v) or v.removeprefix("SKIPPED_").replace("_", " ").lower()
            st.problems.append(f"{name}: skipped ({why})")
        elif v == "FAILED":
            st.problems.append(f"{name}: failed")
        else:
            st.problems.append(f"{name}: {v.replace('_', ' ').lower()}")
    if not st.stages:  # no verdict line: fall back on the log's own markers
        for name, info in facts.stages.items():
            if info["status"] in ("failed", "degraded"):
                what = "finished, but with trouble" if info["status"] == "degraded" else "failed"
                st.problems.append(f"{STAGE_NAMES.get(name, name)}: {what} (see the run log)")
    if overall == "SKIPPED_OVERLAP":
        st.problems.append(OVERALL_WORDS[overall])
    if overall == "FAILED_GMAIL_AUTH" or facts.gmail_auth:
        st.problems.append("Gmail sign-in expired: run `uv run python auth_manual.py`")
    cause = rr.claude_auth_cause(verdict, run.path)
    if cause is not None:
        where = ", ".join(STAGE_NAMES.get(x, AUTH_WHERE.get(x, x)) for x in cause.stages) or "the run"
        lines = f"; {_plural(cause.count, 'error line')} in the log" if cause.count else ""
        st.problems.append(f"Claude sign-in failed (found in: {where}{lines}): {FIX_HINT}")
    if state == "stuck":
        st.problems.append(
            f"run looks stuck: the log is not finished and has had no new lines for {_fmt_age(age_min)} "
            f"(last activity {mtime:%a %d %b %H:%M})"
        )
    return st


# ------------------------------------------------------------------ text


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _names(names: list[str], cap: int = 5) -> str:
    shown = ", ".join(names[:cap])
    return shown + (f" +{len(names) - cap} more" if len(names) > cap else "")


def _replies_text(rep: dict) -> str:
    bits = []
    if rep["rejected"]:
        bits.append(_plural(rep["rejected"], "rejection"))
    for key, word in (("interview", "interview"), ("assessment", "assessment"), ("offer", "offer")):
        if rep[key]:
            bits.append(f"{_plural(len(rep[key]), word)} ({_names(rep[key])})")
    text = ", ".join(bits) or "no new replies"
    if rep.get("needs_look"):
        text += f"; {_plural(rep['needs_look'], 'mail')} flagged for a look"
    return text


ASIDE_WORDS = {
    "question": "answer needed",
    "signin": "sign-in needed",
    "captcha": "captcha wall",
    "email_draft": "email draft",
    "app_cap": "waiting out a site's application cap",
}


def _aside_text(aside: dict[str, int]) -> str:
    return ", ".join(f"{n} {ASIDE_WORDS[k]}" for k, n in sorted(aside.items(), key=lambda kv: -kv[1]))


def _set_aside(a: dict) -> tuple[dict[str, int], int]:
    """(parked jobs by reason without the may-have-been-sent ones, how many of those).
    Both views (the detail text and the --last line) count them this way.

    The rows know every park kind; a log with no database falls back on its counters."""
    aside = {k: n for k, n in a["set_aside"].items() if k != needs_you.SENT_CHECK}
    sent = a["set_aside"].get(needs_you.SENT_CHECK, a["may_have_been_sent"])
    if not a["set_aside"]:
        aside = {k: a[f] for k, f in (("captcha", "captcha_parked"), ("question", "address_parked")) if a.get(f)}
    return aside, sent


def render_text(st: RunStatus, extra_problems: list[str] | None = None) -> str:
    started = datetime.fromisoformat(st.started)
    head = f"Run {st.run_id} (started {started:%a %d %b %H:%M}): "
    if st.state == "finished":
        head += "finished" + (f" in {_fmt_age(st.duration_min)}" if st.duration_min is not None else "")
    elif st.state == "running":
        head += "still running"
    else:
        head += "looks stuck"
    lines = [head + f". Result: {st.overall_text}.", ""]

    what: list[str] = []
    if st.collected:
        total = sum(st.collected.values())
        per = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in st.collected.items())
        what.append(f"Collected: {_plural(total, 'new job')} ({per})")
    if st.enrich:
        e = st.enrich
        what.append(f"Enriched: {e['succeeded']} of {e['attempted']} read" + (f", {e['failed']} failed" if e["failed"] else ""))
    if st.prefilter:
        p = st.prefilter
        why = "; ".join(f"{REASON_WORDS.get(k, k.replace('_', ' '))} {v}" for k, v in p["reasons"].items())
        what.append(f"Filtered out before scoring: {p['dropped']}" + (f" ({why})" if why else ""))
    if st.triage:
        t = st.triage
        bits = []
        if t["scored"] is not None:
            bits.append(f"scored {t['scored']}")
        if t.get("closed"):
            bits.append(f"{t['closed']} closed (dead listing)")
        if t["failed"]:
            bits.append(f"{t['failed']} failed")
        if t["good_fits"] is not None:
            bits.append(f"{t['good_fits']} good fits among this run's new jobs")
        what.append("Triage: " + ", ".join(bits))
    if st.apply:
        a = st.apply
        aside, sent = _set_aside(a)
        bits = [f"{a['applied']} applied"]
        if a["emailed"] or a["email_drafted"]:
            bits.append(f"{a['emailed']} emailed, {a['email_drafted']} email drafts")
        bits.append(f"{sum(aside.values())} parked (set aside" + (f": {_aside_text(aside)})" if aside else ")"))
        bits.append(f"{a['failed']} failed")
        bits.append(f"{sent} may have been sent" + (" - check them" if sent else ""))
        if a["closed"]:
            bits.append(_plural(a["closed"], "dead listing"))
        what.append("Apply: " + ", ".join(bits))
    what += model_usage.lines(st.models)
    if what:
        lines.append("What happened")
        lines += [f"  {w}" for w in what]
        lines.append("")
    elif st.state == "finished" and not st.problems:
        lines += ["No stage counters in the log for this run.", ""]

    if st.replies is not None:
        prev = st.replies.get("since")
        head = f"Replies since the previous run ({prev})" if prev else "Replies up to this run (no earlier run to compare with)"
        lines += [f"{head}: {_replies_text(st.replies)}", ""]

    if st.needs_you:
        lines.append(f"Needs you now ({len(st.needs_you)})")
        for d in st.needs_you[:LIST_CAP]:
            label = f"#{d['job_id']} {d['company'] or '?'}" + (f" - {d['title']}" if d["title"] else "")
            lines.append(f"  {label}: {d['reason']}" + ("" if d["this_run"] else " [earlier run]"))
            lines.append(f"    {d['link']}")
        if len(st.needs_you) > LIST_CAP:
            lines.append(f"  ... and {len(st.needs_you) - LIST_CAP} more (use --json)")
        lines.append("")
    elif not any("database" in n for n in st.notes):
        lines += ["Nothing needs you.", ""]
    if st.also_stuck:
        lines.append(f"Also stuck this run, only you can fix it (not on the needs-you list) ({len(st.also_stuck)})")
        for d in st.also_stuck[:LIST_CAP]:
            label = f"#{d['job_id']} {d['company'] or '?'}" + (f" - {d['title']}" if d["title"] else "")
            lines.append(f"  {label}: {d['reason']}")
            lines.append(f"    {d['link']}")
        if len(st.also_stuck) > LIST_CAP:
            lines.append(f"  ... and {len(st.also_stuck) - LIST_CAP} more (use --json)")
        lines.append("")

    problems = st.problems + (extra_problems or [])
    if problems:
        lines.append("Problems")
        lines += [f"  ! {p}" for p in problems]
        lines.append("")
    else:
        lines += ["No problems found.", ""]
    lines += [f"({n})" for n in st.notes]
    return "\n".join(lines).rstrip()


def render_line(st: RunStatus) -> str:
    """One compact line per run for `--last N`."""
    started = datetime.fromisoformat(st.started)
    if st.overall:
        state = SHORT_OVERALL.get(st.overall, st.overall.replace("_", " ").lower())
    else:
        state = {"finished": "no verdict", "running": "running", "stuck": "stuck"}[st.state]
    new = sum(st.collected.values()) if st.collected else None
    fits = st.triage["good_fits"] if st.triage else None
    a = st.apply

    def n(v) -> str:
        return "-" if v is None else str(v)

    replies = None
    if st.replies is not None:
        replies = st.replies["rejected"] + sum(len(st.replies[k]) for k in ("interview", "assessment", "offer"))
    parked, sent = _set_aside(a) if a else ({}, None)
    mine = sum(1 for d in st.needs_you if d["this_run"])
    return (
        f"{st.run_id}  {started:%a %H:%M}  {state:<14} new {n(new)}  good-fits {n(fits)}  "
        f"applied {n(a['applied'] if a else None)}  parked {n(sum(parked.values()) if a else None)}  "
        f"failed {n(a['failed'] if a else None)}  may-have-been-sent {n(sent)}  "
        f"replies {n(replies)}  needs-you {mine}  problems {len(st.problems)}"
    )


# ------------------------------------------------------------------ entry


@dataclass
class StatusReport:
    runs: list[RunStatus]
    missed: list[str]
    message: str | None = None  # set when there is nothing to show
    schedule: str | None = None  # where the scheduled run times came from (None: not checked)
    schedule_known: bool = True

    def to_json(self) -> dict:
        out = {"runs": [r.to_json() for r in self.runs], "missed_runs": self.missed, "message": self.message,
               "schedule": self.schedule}
        if not self.schedule_known:
            out["missed_run_check"] = f"skipped: {self.schedule}"
        return out


_READ_CRONTAB = object()


def _attach_overlap_blocker(st: RunStatus, runs: list[RunLog], verdicts_path: Path, now: datetime) -> None:
    """A SKIPPED_OVERLAP run gave way to an unfinished one: say which, and whether it is stuck.

    Only other skipped-overlap runs are stepped over; the first run before them is the one that
    held the lock. It is blamed only if it never finished (an old killed run behind a finished one
    is not the reason)."""
    idx = next((i for i, r in enumerate(runs) if r.stamp == st.run_id), len(runs))
    for prev in reversed(runs[:idx]):
        other = build_status(prev, runs, verdicts_path=verdicts_path, session=None, now=now)
        if other.overall == "SKIPPED_OVERLAP":
            continue
        if other.state == "finished":
            break
        started = datetime.fromisoformat(other.started)
        st.skipped_for = {
            "run_id": other.run_id, "started": other.started, "state": other.state,
            "last_activity": other.last_activity,
        }
        st.problems = [x for x in st.problems if x != OVERALL_WORDS["SKIPPED_OVERLAP"]]  # said better below
        head = f"it was skipped because run {other.run_id} (started {started:%a %d %b %H:%M}) had not finished"
        if other.state == "stuck":
            last = datetime.fromisoformat(other.last_activity or other.started)
            idle = _fmt_age(max(0, int((now - last).total_seconds() // 60)))
            st.problems.append(
                f"{head}, and that run looks stuck: no new log lines for {idle} (last activity {last:%a %d %b %H:%M})"
            )
        else:
            st.problems.append(f"{head}; that run is still running")
        st.problems += [f"{other.run_id}: {x}" for x in other.problems if not x.startswith("run looks stuck")]
        return
    st.notes.append("the run it was skipped for has finished since (or is not in the logs)")


def status(
    *,
    run: str | None = None,
    last: int | None = None,
    log_dir: Path | None = None,
    db_path: Path | None = None,
    now: datetime | None = None,
    crontab_text: str | None | object = _READ_CRONTAB,
    env: dict | None = None,
) -> StatusReport:
    """Build the report. By default the schedule is read from `crontab -l`; tests pass text or None."""
    now = now or datetime.now()
    log_dir = log_dir or default_log_dir()
    verdicts_path = log_dir / "pipeline_verdicts.jsonl"
    runs = list_runs(log_dir)
    if not runs:
        return StatusReport([], [], f"No pipeline runs found in {log_dir}. Nothing has run yet.")
    if run is not None:
        target = resolve_run(run, runs)
        if target is None:
            latest = ", ".join(r.stamp for r in runs[-3:])
            raise UnknownRun(f"no run matching {run!r} in {log_dir} (latest: {latest})")
        picked = [target]
    elif last:
        picked = runs[-last:][::-1]
    else:
        picked = [runs[-1]]

    session = open_readonly_session(db_path or default_db_path())
    try:
        built = [
            build_status(r, runs, verdicts_path=verdicts_path, session=session, now=now)
            for r in picked
        ]
    finally:
        if session is not None:
            engine = session.get_bind()
            session.close()
            engine.dispose()  # type: ignore[union-attr]

    if run is None and not last and built[0].overall == "SKIPPED_OVERLAP":
        _attach_overlap_blocker(built[0], runs, verdicts_path, now)

    missed: list[str] = []
    source: str | None = None
    known = True
    if run is None:
        tab = read_crontab_safely() if crontab_text is _READ_CRONTAB else crontab_text
        slots = schedule_slots(env=env, crontab_text=tab, root=REPO)
        source, known = slots[1], slots[0] is not None
        missed = missed_run_problems(runs, verdicts_path, now, slots=slots)
    return StatusReport(built, missed, schedule=source, schedule_known=known)


def render(report: StatusReport, *, compact: bool = False) -> str:
    if report.message:
        return report.message
    if compact:
        body = "\n".join(render_line(r) for r in report.runs)
        return body + "".join(f"\n! {m}" for m in report.missed)
    return render_text(report.runs[0], report.missed)
