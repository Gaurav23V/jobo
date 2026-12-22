#!/usr/bin/env python3
"""Test `jobo status` (module4/run_status.py): the on-demand run summary.

Offline and synthetic: a temp SQLite database with invented companies in every
interesting status, temp run logs shaped like scripts/daily_pipeline.sh's, a temp
pipeline_verdicts.jsonl and fake crontab text. Covers the summary content, --run,
--last, the reply window, the needs-you list, the problem lines (failed stage, Gmail
and Claude sign-in, stuck run, missed scheduled run), graceful empty states, and that
the command writes nothing to the database and touches no network.

Also checks the old Telegram watchdog is gone and nothing in the repo sends it.

Times: jobs.first_seen_at and job_replies are stored in naive UTC (like production) while the logs
are naive local time, so the whole suite runs with TZ=Asia/Kolkata (and one section with a negative
offset): a window compared without conversion fails here.

Run: PYTHON_DOTENV_DISABLED=1 JOBO_PERSONAL_DIR=personal.example \\
     uv run python scripts/test_run_status.py
     (add --sample to print the synthetic report instead of running the checks)
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from click.testing import CliRunner  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import OperationalError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

import main as jobo_main  # noqa: E402
from db.models import Base, JobModel, JobReplyModel  # noqa: E402
from module4 import email_apply  # noqa: E402
from module4 import address_wall, application_caps, captcha_walls, google_forms, needs_you, sent_park  # noqa: E402
from module4 import run_report as rr  # noqa: E402
import db.database as database  # noqa: E402
import jobo_setup.doctor as doctor  # noqa: E402
from module4 import run_status as rs  # noqa: E402
from module4.outcome_taxonomy import classify_outcome  # noqa: E402

rs._on_macos = lambda: False  # the Linux schedule rules on every machine; test_macos_ready covers macOS

REAL_SQLITE_CONNECT = sqlite3.connect
REAL_READ_CRONTAB = rs.read_crontab_safely
results: list[tuple[str, bool, str]] = []
TMP_DIRS: list[Path] = []


def check(label: str, ok: bool, note: str = "") -> None:
    results.append((label, bool(ok), note))
    print(f"  {'PASS' if ok else 'FAIL'}  {label:72s} {note if not ok else ''}")


def guard_active() -> bool:
    """True inside scripts/run_isolated_regressions.py: its Guards.install() replaced sqlite3.connect with a
    guard that refuses every write and records a violation (failing the suite) for each attempt."""
    return "Guards.install" in getattr(sqlite3.connect, "__qualname__", "")


def tmpdir() -> Path:
    d = Path(tempfile.mkdtemp(prefix="jobo-status-"))
    TMP_DIRS.append(d)
    return d


def cleanup() -> None:
    for d in TMP_DIRS:
        shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ fixtures

NOW = datetime(2026, 12, 21, 11, 30)  # naive local, like the logs
LOCAL_OFFSET = timedelta(hours=5, minutes=30)  # the TZ the suite runs under (set_tz)


def set_tz(name: str, hours: int, minutes: int = 0) -> None:
    """Run the process in another time zone; fixtures convert with the explicit offset."""
    global LOCAL_OFFSET
    os.environ["TZ"] = name
    time.tzset()
    LOCAL_OFFSET = timedelta(hours=hours, minutes=minutes)


def utc_of(local: datetime) -> datetime:
    """Naive local time -> naive UTC, as the production writers store it (explicit, not rs._utc_naive)."""
    return local - LOCAL_OFFSET
RUN_A = "20261220_2200"  # the previous run
RUN_B = "20261221_1000"  # the latest run


def ts(dt: datetime) -> str:
    return dt.strftime("[%F %T]")


def epoch(dt: datetime) -> float:
    return time.mktime(dt.timetuple())


def set_mtime(path: Path, dt: datetime) -> None:
    os.utime(path, (epoch(dt), epoch(dt)))


def log_a() -> str:
    t = datetime(2026, 12, 20, 22, 0, 1)
    return "\n".join([
        f"{ts(t)} === collector starting ===",
        "Summary:", "  New jobs: 2",
        f"{ts(t + timedelta(minutes=1))} === collector OK ===",
        f"{ts(t + timedelta(minutes=50))} === run complete, failed=0 ===",
    ]) + "\n"


def log_b() -> str:
    t = datetime(2026, 12, 21, 10, 0, 1)

    def at(m: int) -> str:
        return ts(t + timedelta(minutes=m))

    return "\n".join([
        f"{at(0)} === collector starting ===",
        "Summary:", "  Emails processed: 4", "  Jobs extracted: 20", "  New jobs: 9", "  Duplicates skipped: 11",
        f"{at(1)} === collector OK ===",
        f"{at(1)} === jobfound starting ===",
        "Summary:", "  Feed entries: 30", "  Kept: 6", "  Dropped: 20", "    too_senior: 12",
        "  Inserted: 5", "  Duplicates: 1",
        f"{at(2)} === jobfound OK ===",
        f"{at(2)} === replies starting ===", f"{at(3)} === replies OK ===",
        f"{at(3)} === enrich starting ===",
        "Summary:", "  Attempted: 14", "  Succeeded: 12", "  Failed: 2",
        f"{at(10)} === enrich OK ===",
        f"{at(10)} === prefilter starting ===",
        "Prefilter:", "  Examined: 14", "  Dropped:  6", "    qa_testing: 4", "    internship: 2",
        "  Kept:     8", "  Per source (dropped / examined):", "    jobfound: 2 / 5",
        f"{at(11)} === prefilter OK ===",
        f"{at(11)} === triage starting ===",
        "Summary:", "  Attempted: 8", "  Phase 1 run: 8", "  Phase 1 skipped: 0", "  Failed: 1",
        f"{at(30)} === triage OK ===",
        f"{at(31)} === apply starting ===",
        *[f"{at(32 + i)} [{jid}] Applying (attempt 1/3) job_id={jid}" for i, jid in enumerate(
            (301, 302, 303, 304, 305, 306, 307, 308, 309, 311))],
        "Summary:", "  Attempted:          10", "  APPLICATIONS SENT:  1   <- real submissions",
        "  Closed (dead job):  1", "  Already applied:    0", "  Failed:             2",
        "  hCaptcha walls:     1 (module4/captcha_walls.py; parked, no attempt charged)",
        "  Address required:   1 (module4/address_wall.py; parked for G, no attempt charged)",
        "  May have been sent: 1 (module4/sent_park.py; model quota ran out mid-job)",
        f"{at(101)} !!! apply COMPLETED BUT DEGRADED - see the HEALTH lines above !!!",
        f"{at(101)} === run complete WITH PROBLEMS, failed=1 - read the stage lines above ===",
    ]) + "\n"


def verdicts(log_dir: Path) -> str:
    def rec(stamp: str, overall: str, stages: list[tuple[str, str]]) -> str:
        return json.dumps({
            "ts": "2026-12-21T05:00:00Z", "overall": overall,
            "stages": [{"stage": s, "verdict": v} for s, v in stages],
            "log": str(log_dir / f"run_{stamp}.log"),
        })

    ok = [(s, "OK") for s in ("collector", "jobfound", "replies", "enrich", "prefilter", "triage")]
    return "\n".join([
        rec(RUN_A, "OK", ok + [("apply", "OK")]),
        # directsdk_patch is a retired stage: old run records still carry it and must keep reading
        rec(RUN_B, "FAILED", ok + [("directsdk_patch", "OK"), ("apply", "DEGRADED")]),
    ]) + "\n"


def job(jid: int, company: str, status: str | None, *, applied=False, should_apply=True,
        first_seen: datetime | None = None, url: str | None = None) -> JobModel:
    """first_seen is naive UTC; the default is 10:05 LOCAL (inside the latest run), stored as UTC."""
    first_seen = first_seen or utc_of(datetime(2026, 12, 21, 10, 5))
    return JobModel(
        id=jid, company_name=company, job_title=f"Backend Engineer {jid}",
        job_url=url or f"https://jobs.example.com/{jid}", applied=applied, referred_json="[]",
        first_seen_at=first_seen, last_seen_at=first_seen, metadata_json="{}",
        should_apply=should_apply, module4_last_status=status, module4_attempts=1,
        module4_outcome=classify_outcome(applied=applied, last_status=status),
    )


def reply(mid: str, jid: int | None, category: str, recorded: datetime, *, review: int = 0, conf="high") -> JobReplyModel:
    return JobReplyModel(
        message_id=mid, job_id=jid, received_at=recorded, category=category, classifier="rules",
        class_confidence=conf, match_confidence="high", needs_review=review, recorded_at=recorded,
    )


def seed_db(path: Path) -> None:
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    cap_until = datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc)
    jobs = [
        job(301, "Acme Corp", "submitted", applied=True),
        job(302, "Initech", sent_park.status_for("the model ran out of usage after the agent clicked Submit")),
        job(303, "Globex", captcha_walls.status_for("careers-example.icims.com", "hCaptcha before sign-in")),
        job(304, "Hooli", address_wall.status_for("street address required"),
            url="https://www.linkedin.com/jobs/view/304/"),
        job(305, "Umbrella", google_forms.status_for("https://forms.example.com/f/abc123", "needs Google sign-in")),
        job(306, "Wingtip", "stuck:The apply page only offers Continue with Google sign-in; no email route"),
        job(307, "Stark Labs", application_caps.status_for("careers.example.net", cap_until, "cap reached")),
        job(308, "Wayne Corp", "stuck:the submit step timed out"),
        job(309, "Cyberdyne", "failed:agent produced no verdict"),
        job(311, "Soylent", "closed", should_apply=False),
        # parked in an earlier run, still waiting for a person
        job(310, "Tyrell", sent_park.status_for("quota ran out mid-job"),
            first_seen=utc_of(datetime(2026, 12, 19, 9, 0))),
        # a good fit first seen at 10:05 UTC: hours after the latest run ended in any zone east of UTC-5,
        # so compared WITHOUT conversion it would land inside the 10:00-11:41 window
        job(313, "Pied Piper", None, first_seen=datetime(2026, 12, 21, 10, 5)),
    ]
    prev_utc = utc_of(datetime(2026, 12, 20, 22, 0))
    replies = [
        reply("m1", 301, "rejected", prev_utc + timedelta(hours=1)),
        reply("m2", 301, "rejected", prev_utc + timedelta(hours=2)),  # same job and kind: one event
        reply("m3", 302, "interview", prev_utc + timedelta(hours=2)),
        reply("m4", 303, "assessment", prev_utc + timedelta(hours=3)),
        reply("m5", 304, "offer", prev_utc + timedelta(hours=4)),
        reply("m6", 305, "interview", prev_utc - timedelta(hours=1)),  # before the previous run
        reply("m7", 306, "interview", prev_utc + timedelta(hours=1), review=1, conf="low"),  # flagged
        reply("m8", 306, "received", prev_utc + timedelta(hours=1)),  # a confirmation: not listed
    ]
    with Session(engine) as s:
        s.add_all(jobs + replies)
        s.commit()
    engine.dispose()


def make_logs(root: Path, *, verdict_file=True) -> Path:
    log_dir = root / "logs"
    log_dir.mkdir()
    (log_dir / f"run_{RUN_A}.log").write_text(log_a())
    (log_dir / f"run_{RUN_B}.log").write_text(log_b())
    if verdict_file:
        (log_dir / "pipeline_verdicts.jsonl").write_text(verdicts(log_dir))
    set_mtime(log_dir / f"run_{RUN_A}.log", datetime(2026, 12, 20, 22, 50))
    set_mtime(log_dir / f"run_{RUN_B}.log", datetime(2026, 12, 21, 11, 41))
    return log_dir


def fixture() -> tuple[Path, Path, Path]:
    root = tmpdir()
    db = root / "jobs.db"
    seed_db(db)
    return root, make_logs(root), db


def run(log_dir: Path, db: Path, **kw):
    kw.setdefault("now", NOW)
    kw.setdefault("crontab_text", "")  # a readable, empty crontab: the default schedule
    kw.setdefault("env", {})
    return rs.status(log_dir=log_dir, db_path=db, **kw)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------------ sections


def section_latest() -> None:
    print("\n== latest run summary ==")
    _root, log_dir, db = fixture()
    rep = run(log_dir, db)
    txt = rs.render(rep)
    st = rep.runs[0]
    check("latest run is picked", st.run_id == RUN_B and len(rep.runs) == 1)
    check("header: id, start time, finished, result in words (no raw code)", f"Run {RUN_B}" in txt
          and "Mon 21 Dec 10:00" in txt and "finished in 101 min" in txt
          and "Result: finished, but a stage had a problem." in txt and "Verdict" not in txt
          and "FAILED" not in txt, txt.splitlines()[0])
    check("collected per source", st.collected == {"gmail_alerts": 9, "jobfound": 5}
          and "Collected: 14 new jobs (gmail alerts 9, jobfound 5)" in txt)
    check("enriched counts", "Enriched: 12 of 14 read, 2 failed" in txt)
    check("prefiltered out with top reasons", "Filtered out before scoring: 6 (QA/testing roles 4; internships 2)" in txt)
    check("good fits among the run's new jobs (funnel window)", "9 good fits" in txt and "scored 8" in txt, txt)
    a = st.apply or {}
    check("apply: applied / failed / may have been sent from the log counters",
          a.get("applied") == 1 and a.get("failed") == 2 and a.get("may_have_been_sent") == 1)
    check("apply: set aside counted from the rows, by reason",
          a.get("set_aside") == {"sent_check": 1, "captcha": 1, "question": 1, "signin": 2, "app_cap": 1},
          str(a.get("set_aside")))
    check("apply line in plain words, 'parked (set aside)' wording", "Apply: 1 applied, 5 parked (set aside: " in txt
          and "1 captcha wall" in txt and "), 2 failed" in txt and "1 may have been sent - check them" in txt
          and "1 dead listing" in txt and "set aside:" in txt and "HEALTH" not in txt, txt)
    check("no raw snake_case codes in the text", not re.search(r"\b[a-z]+_[a-z_]+\b", txt.replace("job_id", "")), txt)
    check("per-stage verdicts kept", {"stage": "apply", "verdict": "DEGRADED"} in st.stages)
    check("text stays short", len(txt.splitlines()) <= 40, f"{len(txt.splitlines())} lines")


def section_replies() -> None:
    print("\n== replies since the previous run ==")
    _root, log_dir, db = fixture()
    rep = run(log_dir, db).runs[0].replies or {}
    check("window opens at the previous run's start", rep.get("since") == RUN_A, str(rep))
    check("counts: 1 rejection (two mails about one job = one), 1 interview, 1 assessment, 1 offer",
          rep.get("rejected") == 1 and len(rep["interview"]) == 1 and len(rep["assessment"]) == 1
          and len(rep["offer"]) == 1, str(rep))
    check("companies for interviews, assessments and offers",
          rep["interview"] == ["Initech"] and rep["assessment"] == ["Globex"] and rep["offer"] == ["Hooli"])
    check("a reply recorded before the previous run is left out", "Umbrella" not in rep["interview"])
    check("flagged mails are counted, never listed as outcomes", rep["needs_look"] == 1)
    txt = rs.render(run(log_dir, db))
    check("reply line in text", "Replies since the previous run (20261220_2200): 1 rejection, "
          "1 interview (Initech), 1 assessment (Globex), 1 offer (Hooli); 1 mail flagged for a look" in txt, txt)
    older = run(log_dir, db, run=RUN_A).runs[0].replies or {}
    check("an older run's window ends when that run ended (and has no start without an earlier run)",
          older.get("since") is None and older["rejected"] == 0 and older["interview"] == ["Umbrella"]
          and older["offer"] == [], str(older))


def section_needs_you() -> None:
    print("\n== needs you ==")
    _root, log_dir, db = fixture()
    rep = run(log_dir, db)
    rows = rep.runs[0].needs_you
    kinds = [(r["job_id"], r["kind"]) for r in rows]
    check("the 'Continue with Google' stuck job (306) is a sign-in on the needs-you list, not a run-wide extra",
          rr.signature_for("stuck:The apply page only offers Continue with Google sign-in; no email route", "Wingtip")
          == "signin:oauth_only" and not rep.runs[0].also_stuck)
    check("needs-you rows come in list_needs order (question, captcha, signin, sent_check); wait-only cap and plain failures left out",
          kinds == [(304, "question"), (303, "captcha"), (305, "signin"), (306, "signin"),
                    (302, "sent_check"), (310, "sent_check")], str(kinds))
    by = {r["job_id"]: r for r in rows}
    check("each row has a reason", all(r["reason"] for r in rows))
    check("sent-park reason carries the detail", "ran out of usage" in by[302]["reason"])
    check("link is the job page, or the form for a Google Form park",
          by[302]["link"] == "https://jobs.example.com/302"
          and by[304]["link"] == "https://www.linkedin.com/jobs/view/304/"
          and by[305]["link"] == "https://forms.example.com/f/abc123")
    check("a park from an earlier run is marked", by[310]["this_run"] is False and by[302]["this_run"] is True)
    txt = rs.render(rep)
    check("an app cap is never listed as a need (it only waits)", 307 not in by)
    check("text shows reason + link and the earlier-run marker",
          "#302 Initech" in txt and "https://jobs.example.com/302" in txt and "[earlier run]" in txt, txt)
    clean = tmpdir()
    d2 = clean / "x.db"
    engine = create_engine(f"sqlite:///{d2}")
    Base.metadata.create_all(engine)
    engine.dispose()
    logs = make_logs(clean)
    out = rs.render(run(logs, d2))
    check("nothing parked: 'Nothing needs you.' and no empty section", "Nothing needs you." in out and "Needs you now (" not in out)


def section_one_definition() -> None:
    print("\n== one definition: jobo status and jobo needs list the same jobs ==")
    _root, log_dir, db = fixture()
    engine = create_engine(f"sqlite:///{db}")
    earlier = utc_of(datetime(2026, 12, 18, 9, 0))
    stuck_dob = "stuck:Fabrikam portal requires Date of Birth, which is not in the candidate facts"
    with Session(engine) as s:
        question = needs_you.need_for_outcome("stuck", "Northwind form requires \"Preferred pronouns\", which is not in the candidate facts")
        s.add_all([
            # EARLIER runs' needs: the new marker, an old stuck text the list reads as a question, an old captcha
            job(320, "Northwind", needs_you.status_for(question, "pronouns"), first_seen=earlier),
            job(321, "Fabrikam", stuck_dob, first_seen=earlier),
            job(322, "Contoso", "captcha_failed:An hCaptcha image challenge appeared on Submit", first_seen=earlier),
            # not needs: a cool-down and an email draft only wait; a dropped job is not waiting
            job(323, "Adatum", email_apply.draft_status("d-1", "jobs@example.com", "Application"), first_seen=earlier),
            job(324, "Litware", stuck_dob, should_apply=False, first_seen=earlier),
        ])
        # a photo form stuck THIS run (run-report files it under needs_g): a cause, not a listed need
        s.get(JobModel, 309).module4_last_status = "stuck:Woodgrove form requires a candidate photo upload, which is not in the candidate facts"
        s.get(JobModel, 309).module4_outcome = "stuck"
        s.commit()
        listed = [j.id for j, _ in needs_you.list_needs(s)]
    rep = run(log_dir, db)
    st = rep.runs[0]
    got = [r["job_id"] for r in st.needs_you]
    check("jobo status's needs-you section is exactly needs_you.list_needs (same ids, same order)", got == listed, f"{got} vs {listed}")
    check("jobs from EARLIER runs show, marked as such: needs_you: marker and legacy stuck/captcha_failed text",
          {320, 321, 322} <= set(got) and all(not r["this_run"] for r in st.needs_you if r["job_id"] in (320, 321, 322)), str(got))
    check("a dropped job and a cool-down are not needs", 324 not in got and 307 not in got)
    check("the cool-down is still counted as waiting for this run, not as a need",
          (st.apply or {}).get("set_aside", {}).get("app_cap") == 1)
    check("a photo form stuck this run is shown OUTSIDE the needs-you section (a cause, not a need)",
          [d["job_id"] for d in st.also_stuck] == [309] and 309 not in got, str(st.also_stuck))
    txt = rs.render(rep)
    head, _, rest = txt.partition("Needs you now (")
    section = rest.split("\n\n")[0]
    check("text: the extra is not inside the 'Needs you now' block", "#309" not in section and "#309" in txt
          and "not on the needs-you list" in txt, txt)
    check("text: an earlier run's need is in the block with its marker", "#320 Northwind" in section and "[earlier run]" in section, section)
    # the CLI side: `jobo needs --json` over the same database
    runner = CliRunner()
    orig_session = jobo_main._needs_session
    jobo_main._needs_session = lambda: Session(create_engine(f"sqlite:///{db}"))
    try:
        out = runner.invoke(jobo_main.cli, ["needs", "--json"])
    finally:
        jobo_main._needs_session = orig_session
    needs_ids = [d["job_id"] for d in json.loads(out.output)]
    check("`jobo needs --json` lists the same job ids, in the same order, as `jobo status`", out.exit_code == 0 and needs_ids == got,
          f"{needs_ids} vs {got}")
    engine.dispose()
    for name in ("PARK_KINDS", "_parked_kind", "WAIT_ONLY", "_reason_for"):
        check(f"no second needs-you predicate left in run_status ({name})", not hasattr(rs, name))


def section_problems() -> None:
    print("\n== problems ==")
    _root, log_dir, db = fixture()
    st = run(log_dir, db).runs[0]
    txt = rs.render(run(log_dir, db))
    check("a DEGRADED stage is a problem", any("apply: finished, but with trouble" in p and "HEALTH" not in p for p in st.problems), str(st.problems))
    check("an OK stage is not", not any("collector" in p for p in st.problems))

    # a FAILED stage + a skipped stage, in a fresh log dir
    root = tmpdir()
    ld = root / "logs"
    ld.mkdir()
    lg = ld / "run_20261221_1000.log"
    lg.write_text(f"{ts(datetime(2026, 12, 21, 10, 0, 1))} === collector starting ===\n"
                  f"{ts(datetime(2026, 12, 21, 10, 5, 0))} !!! collector FAILED (exit 1) !!!\n"
                  f"{ts(datetime(2026, 12, 21, 10, 6, 0))} === run complete WITH PROBLEMS, failed=1 ===\n")
    (ld / "pipeline_verdicts.jsonl").write_text(json.dumps({
        "ts": "2026-12-21T05:00:00Z", "overall": "FAILED", "log": str(lg),
        "stages": [{"stage": "collector", "verdict": "FAILED"}, {"stage": "triage", "verdict": "SKIPPED_BUDGET"},
                   {"stage": "enrich", "verdict": "OK"}, {"stage": "replies", "verdict": "DISABLED"}]}) + "\n")
    p = run(ld, root / "none.db").runs[0].problems
    check("FAILED stage named in plain words", "Gmail collector: failed" in p, str(p))
    check("a SKIPPED_* stage is reported (an old run's wording reads generically)", "triage: skipped (budget)" in p, str(p))
    check("a DISABLED stage is not a problem", not any("reply tracking" in x for x in p))

    # no verdict line at all: the log's own markers
    (ld / "pipeline_verdicts.jsonl").unlink()
    p = run(ld, root / "none.db").runs[0].problems
    check("without a verdict line a FAILED marker in the log still shows", "Gmail collector: failed (see the run log)" in p, str(p))

    # Gmail sign-in
    (ld / "pipeline_verdicts.jsonl").write_text(json.dumps({
        "ts": "2026-12-21T05:00:00Z", "overall": "FAILED_GMAIL_AUTH", "log": str(lg),
        "stages": [{"stage": "collector", "verdict": "FAILED"}]}) + "\n")
    p = run(ld, root / "none.db").runs[0].problems
    check("Gmail sign-in failure with the fix", any("Gmail sign-in expired" in x and "auth_manual.py" in x for x in p), str(p))

    # model (Claude) sign-in: verdict plus error lines in the log
    lg.write_text(f"{ts(datetime(2026, 12, 21, 10, 0, 1))} === triage starting ===\n"
                  "job_id=7: Failed to authenticate. API Error: 401 authentication_error\n"
                  "job_id=8: Failed to authenticate. API Error: 401 authentication_error\n"
                  f"{ts(datetime(2026, 12, 21, 10, 9, 0))} === run stopped: Claude can't authenticate (claude_auth). ===\n")
    (ld / "pipeline_verdicts.jsonl").write_text(json.dumps({
        "ts": "2026-12-21T05:00:00Z", "overall": "FAILED_CLAUDE_AUTH", "log": str(lg),
        "stages": [{"stage": "claude_auth", "verdict": "FAILED"}, {"stage": "triage", "verdict": "FAILED_CLAUDE_AUTH"}]}) + "\n")
    st = run(ld, root / "none.db").runs[0]
    auth = [x for x in st.problems if "Claude sign-in failed" in x]
    check("Claude sign-in failure: one line, error count, where, fix", len(auth) == 1 and "2 error lines in the log" in auth[0]
          and "triage" in auth[0] and "claude /login" in auth[0], str(st.problems))
    check("...in plain words: no 'gate', no '(s)'", "gate" not in auth[0] and "(s)" not in auth[0], auth[0])
    # verdict-only (the sign-in check before the run failed, no error line in the log): no '0 error lines'
    lg.write_text(f"{ts(datetime(2026, 12, 21, 10, 0, 1))} === claude_auth starting ===\n")
    (ld / "pipeline_verdicts.jsonl").write_text(json.dumps({
        "ts": "2026-12-21T05:00:00Z", "overall": "FAILED_CLAUDE_AUTH", "log": str(lg),
        "stages": [{"stage": "claude_auth", "verdict": "FAILED"}]}) + "\n")
    auth0 = [x for x in run(ld, root / "none.db").runs[0].problems if "Claude sign-in failed" in x]
    check("sign-in check failure without log lines: says where in words, no '0 error lines', no 'gate'",
          len(auth0) == 1 and "the sign-in check before the run" in auth0[0] and "error line" not in auth0[0]
          and "gate" not in auth0[0], str(auth0))
    check("its stage verdicts are not repeated as separate problems", len(st.problems) == 1, str(st.problems))
    check("overall FAILED_CLAUDE_AUTH explained in words", "Claude sign-in expired" in st.overall_text)

    # stuck vs still running
    (ld / "pipeline_verdicts.jsonl").unlink()
    open_log = f"{ts(datetime(2026, 12, 21, 10, 0, 1))} === apply starting ===\n[301] Applying (attempt 1/3)\n"
    lg.write_text(open_log)
    set_mtime(lg, NOW - timedelta(minutes=300))
    st = run(ld, root / "none.db").runs[0]
    check("stuck: log unfinished and silent > 240 min", st.state == "stuck"
          and any("looks stuck" in x and "5.0 h" in x for x in st.problems), str(st.problems))
    check("stuck header says so in words", "looks stuck" in rs.render(run(ld, root / "none.db")).splitlines()[0])
    set_mtime(lg, NOW - timedelta(minutes=20))
    st = run(ld, root / "none.db").runs[0]
    check("a fresh unfinished log is 'still running', not a problem",
          st.state == "running" and not st.problems and "still running" in rs.render(run(ld, root / "none.db")))
    set_mtime(lg, NOW - timedelta(minutes=241))
    check("the limit is 240 minutes", run(ld, root / "none.db").runs[0].state == "stuck")
    set_mtime(lg, NOW - timedelta(minutes=239))
    check("just under the limit is still running", run(ld, root / "none.db").runs[0].state == "running")
    check("problems section appears only when there is one", "Problems" in txt)


def section_missed() -> None:
    print("\n== missed scheduled runs ==")
    root = tmpdir()
    ld = root / "logs"
    ld.mkdir()
    for stamp in ("20261220_1000", "20261221_1000"):  # the 22:00 slot of the 20th has no run
        (ld / f"run_{stamp}.log").write_text(f"{ts(datetime.strptime(stamp, rs.STAMP_FMT))} === run complete, failed=0 ===\n")
    nowl = datetime(2026, 12, 21, 23, 0)
    rep = run(ld, root / "none.db", now=nowl)
    check("missed slots found: 22:00 on the 20th and 22:00 on the 21st", len(rep.missed) == 2
          and "22:00 slot on Sun 20 Dec" in rep.missed[0] and "22:00 slot on Mon 21 Dec" in rep.missed[1], str(rep.missed))
    check("missed runs print under Problems", "missed run: nothing started for the 22:00 slot" in rs.render(rep))
    rep = run(ld, root / "none.db", now=datetime(2026, 12, 21, 22, 20))
    check("a slot is not missed until 30 minutes have passed", len(rep.missed) == 1, str(rep.missed))
    rep = run(ld, root / "none.db", now=nowl, run=None, env={"JOBO_RUN_HOURS": "10"})
    check("JOBO_RUN_HOURS overrides the schedule", rep.missed == [], str(rep.missed))
    rep = run(ld, root / "none.db", now=nowl, env={"JOBO_RUN_HOURS": "10,22:00"})
    check("JOBO_RUN_HOURS accepts hours and HH:MM", len(rep.missed) == 2)
    cron = f"# 0 6 * * * {rs.REPO}/scripts/daily_pipeline.sh\n0 10 * * * {rs.REPO}/scripts/daily_pipeline.sh >> x 2>&1\n"
    rep = run(ld, root / "none.db", now=nowl, crontab_text=cron)
    check("schedule read from crontab lines (comments ignored)", rep.missed == [] and rep.schedule == "crontab", str(rep.missed))
    slots, src = rs.schedule_slots(env={}, crontab_text="0 10 * * * /other/scripts/daily_pipeline.sh\n", root=rs.REPO)
    check("crontab lines of another checkout are ignored (default used)", src == "default"
          and slots == [(10, 0, None), (22, 0, None)])
    for val in ("off", "OFF", "None", " none "):
        slots, src = rs.schedule_slots(env={"JOBO_RUN_HOURS": val}, crontab_text="")
        rep_off = run(ld, root / "none.db", now=nowl, env={"JOBO_RUN_HOURS": val})
        check(f"JOBO_RUN_HOURS={val.strip()!r} turns the missed-run check off (any case)", slots is None and src.startswith("off")
              and rep_off.missed == [] and rep_off.schedule_known is False
              and rep_off.to_json()["missed_run_check"].startswith("skipped: off"), f"{slots} {src}")
    for val in ("junk", "10,junk", "25", "10:75", "at ten"):
        slots, src = rs.schedule_slots(env={"JOBO_RUN_HOURS": val}, crontab_text="")
        rep_bad = run(ld, root / "none.db", now=nowl, env={"JOBO_RUN_HOURS": val})
        check(f"an unusable JOBO_RUN_HOURS={val!r} skips the check and says so in --json, no silent default",
              slots is None and src.startswith("unknown") and val in src and rep_bad.missed == []
              and "not understood" in rep_bad.to_json()["missed_run_check"], f"{slots} {src}")
    check("off in the text view says nothing", "missed" not in rs.render(rep_off))
    check("JOBO_RUN_HOURS='' (empty) is just unset", rs.schedule_slots(env={"JOBO_RUN_HOURS": " "}, crontab_text="")[1] == "default")
    # ---- weekday fields
    def cron_for(fields: str) -> str:
        return f"{fields} {rs.REPO}/scripts/daily_pipeline.sh >> x 2>&1\n"
    weekdays = rs._cron_slots(cron_for("0 10 * * 1-5") + cron_for("0 22 * * 1,2,3,4,5"), rs.REPO)
    check("cron day-of-week ranges and lists are read (Mon-Fri)", weekdays == [
        (10, 0, frozenset({0, 1, 2, 3, 4})), (22, 0, frozenset({0, 1, 2, 3, 4}))], str(weekdays))
    check("cron 0 and 7 are both Sunday, a single day works", rs._cron_slots(cron_for("0 9 * * 0,7"), rs.REPO) == [(9, 0, frozenset({6}))]
          and rs._cron_slots(cron_for("30 9 * * 3"), rs.REPO) == [(9, 30, frozenset({2}))])
    check("hour lists and ranges are read", [h for h, _m, _d in rs._cron_slots(cron_for("0 6-8,20 * * *"), rs.REPO)] == [6, 7, 8, 20])
    wk = tmpdir() / "logs"
    wk.mkdir()
    for stamp in ("20261218_1000", "20261218_2200", "20261219_1000"):  # Fri, Fri, Sat; then a quiet weekend
        (wk / f"run_{stamp}.log").write_text("[2026-12-18 10:00:00] === run complete, failed=0 ===\n")
    mon_morning = datetime(2026, 12, 21, 7, 0)  # Monday before the 10:00 slot
    cron_wk = cron_for("0 10 * * 1-5") + cron_for("0 22 * * 1-5")
    rep = run(wk, root / "none.db", now=mon_morning, crontab_text=cron_wk)
    check("weekday-only cron: the quiet weekend is not flagged", rep.missed == [], str(rep.missed))
    rep = run(wk, root / "none.db", now=mon_morning, crontab_text=cron_for("0 10 * * *") + cron_for("0 22 * * *"))
    check("the same quiet weekend IS flagged for a daily cron (Sat 22:00, Sun 10:00 and 22:00)", len(rep.missed) == 3, str(rep.missed))
    rep = run(wk, root / "none.db", now=datetime(2026, 12, 21, 12, 0), crontab_text=cron_wk)
    check("weekday-only cron: a missing Monday 10:00 run is flagged", len(rep.missed) == 1 and "10:00 slot on Mon 21 Dec" in rep.missed[0], str(rep.missed))
    # ---- unknown schedule: skip, never assume 10:00 and 22:00
    for label, bad in (("a step (*/5)", f"*/5 * * * * {rs.REPO}/scripts/daily_pipeline.sh\n"),
                       ("@reboot", f"@reboot {rs.REPO}/scripts/daily_pipeline.sh\n"),
                       ("a day-of-month field", cron_for("0 10 1 * *")),
                       ("a weekday name", cron_for("0 10 * * mon-fri")),
                       ("every hour", cron_for("0 * * * *")),
                       ("a good line next to a bad one", cron_for("0 10 * * *") + cron_for("*/10 * * * *"))):
        slots, src = rs.schedule_slots(env={}, crontab_text=bad, root=rs.REPO)
        rep = run(ld, root / "none.db", now=nowl, crontab_text=bad)
        check(f"unparseable crontab line ({label}): schedule unknown, missed-run check skipped",
              slots is None and src.startswith("unknown") and rep.missed == [] and rep.schedule_known is False, f"{slots} {src} {rep.missed}")
    rep = run(ld, root / "none.db", now=nowl, crontab_text=f"*/5 * * * * {rs.REPO}/scripts/daily_pipeline.sh\n")
    check("unknown schedule: the text view says nothing about it, --json does",
          "missed" not in rs.render(rep) and "schedule unknown" not in rs.render(rep)
          and rep.to_json()["missed_run_check"].startswith("skipped: unknown (a daily_pipeline.sh crontab line"),
          str(rep.to_json().get("missed_run_check")))
    check("an unparseable line of ANOTHER checkout does not matter",
          rs.schedule_slots(env={}, crontab_text="*/5 * * * * /other/scripts/daily_pipeline.sh\n", root=rs.REPO)[1] == "default")
    rep = run(ld, root / "none.db", now=nowl, crontab_text=f"*/5 * * * * {rs.REPO}/scripts/daily_pipeline.sh\n", env={"JOBO_RUN_HOURS": "10,22"})
    check("JOBO_RUN_HOURS still wins over an unparseable crontab", len(rep.missed) == 2 and rep.schedule_known)
    rep = run(ld, root / "none.db", now=nowl, crontab_text=None)
    check("crontab unreadable (None): schedule unknown, nothing flagged", rep.missed == [] and rep.schedule_known is False)
    late = tmpdir() / "logs"
    late.mkdir()
    for stamp in ("20261220_1000", "20261220_2200", "20261221_1115"):  # last one starts 75 min late
        (late / f"run_{stamp}.log").write_text("[2026-12-21 10:00:00] === run complete, failed=0 ===\n")
    rep = run(late, root / "none.db", now=datetime(2026, 12, 21, 12, 0))
    check("a late start inside the grace window is not missed", rep.missed == [], str(rep.missed))
    (late / "run_20261221_1115.log").rename(late / "run_20261221_1135.log")  # now 95 min late
    rep = run(late, root / "none.db", now=datetime(2026, 12, 21, 12, 0))
    check("a start after the grace window does not cover the slot", len(rep.missed) == 1 and "10:00 slot on Mon 21 Dec" in rep.missed[0], str(rep.missed))
    only = tmpdir() / "logs"
    only.mkdir()
    (only / "run_20261221_1000.log").write_text("[2026-12-21 10:00:00] === run complete, failed=0 ===\n")
    rep = run(only, root / "none.db", now=nowl)
    check("slots before the oldest known run are never 'missed'", len(rep.missed) == 1 and "22:00 slot on Mon 21 Dec" in rep.missed[0], str(rep.missed))
    rep = run(ld, root / "none.db", now=nowl, run="20261220_1000")
    check("--run does not add missed-run warnings", rep.missed == [])
    # a verdict line naming a log that was pruned still counts as a run for that slot
    (ld / "pipeline_verdicts.jsonl").write_text(json.dumps({
        "ts": "x", "overall": "SKIPPED_OVERLAP", "stages": [], "log": str(ld / "run_20261220_2200.log")}) + "\n")
    rep = run(ld, root / "none.db", now=nowl)
    check("a verdict line counts as a run for its slot", len(rep.missed) == 1 and "21 Dec" in rep.missed[0], str(rep.missed))


def section_selection() -> None:
    print("\n== --run / --last ==")
    _root, log_dir, db = fixture()
    for arg, label in ((RUN_A, "stamp"), (f"run_{RUN_A}.log", "file name"), (str(log_dir / f"run_{RUN_A}.log"), "log path"),
                       ("20261220", "unique stamp prefix")):
        check(f"--run accepts a {label}", run(log_dir, db, run=arg).runs[0].run_id == RUN_A)
    try:
        run(log_dir, db, run="20250101_0000")
        check("--run with an unknown id is an error", False)
    except rs.UnknownRun as exc:
        check("--run with an unknown id is an error naming the latest runs", RUN_B in str(exc), str(exc))
    try:
        rs.resolve_run("2026", rs.list_runs(log_dir))
        amb = None
    except rs.AmbiguousRun as exc:
        amb = str(exc)
    check("--run 2026 (a prefix matching two runs) is 'ambiguous' and lists them",
          amb is not None and "ambiguous" in amb and RUN_A in amb and RUN_B in amb, str(amb))
    try:
        run(log_dir, db, run="202612")
        check("ambiguous --run through status() is an error", False)
    except rs.UnknownRun as exc:
        check("ambiguous --run through status() is an error (a LookupError the CLI turns into one line)", "ambiguous" in str(exc))
    a = run(log_dir, db, run=RUN_A).runs[0]
    check("an older run shows its own verdict and collected count", a.overall == "OK" and a.collected == {"gmail_alerts": 2})
    rep = run(log_dir, db, last=2)
    check("--last 2: two runs, newest first", [r.run_id for r in rep.runs] == [RUN_B, RUN_A])
    lines = rs.render(rep, compact=True).splitlines()
    check("--last 2: one compact line per run", len(lines) == 2 and lines[0].startswith(RUN_B) and lines[1].startswith(RUN_A), str(lines))
    check("compact line carries counts, result as a word", "new 14" in lines[0] and "applied 1" in lines[0]
          and "needs-you 5" in lines[0] and "problems 1" in lines[0] and "had problems" in lines[0]
          and "FAILED" not in lines[0], lines[0])
    detail = rs.render(run(log_dir, db))
    m_detail = re.search(r"(\d+) parked \(set aside.*?(\d+) may have been sent", detail)
    m_line = re.search(r"parked (\d+)\s+failed \d+\s+may-have-been-sent (\d+)", lines[0])
    check("--last counts parked and may-have-been-sent the same way as the detail view",
          m_detail and m_line and m_detail.groups() == m_line.groups() == ("5", "1"),
          f"{m_detail and m_detail.groups()} vs {m_line and m_line.groups()}")
    check("--last 99 is capped by what exists", len(run(log_dir, db, last=60).runs) == 2)
    rep = run(log_dir, db, last=2, now=datetime(2026, 12, 21, 23, 0))
    check("--last adds missed-run lines after the runs", rs.render(rep, compact=True).splitlines()[-1].startswith("! missed run"))


def section_empty() -> None:
    print("\n== graceful empty states ==")
    root = tmpdir()
    rep = run(root / "no-such-dir", root / "none.db")
    check("no log dir: a short message, not a traceback", rep.message and "No pipeline runs found" in rs.render(rep))
    (root / "empty").mkdir()
    rep = run(root / "empty", root / "none.db", last=5)
    check("empty log dir with --last: same message", rep.message and "Nothing has run yet" in rs.render(rep, compact=True))
    check("no runs, no missed-run guess", rep.missed == [])
    check("empty state in JSON too", rep.to_json()["runs"] == [] and rep.to_json()["message"])
    (root / "logs").mkdir()
    (root / "logs" / "run_20261221_1000.log").write_text("[2026-12-21 10:00:00] === run complete, failed=0 ===\n")
    missing_db = root / "missing" / "jobs.db"
    rep = run(root / "logs", missing_db)
    txt = rs.render(rep)
    check("missing DB: log-based summary plus one note", "Run 20261221_1000" in txt and "jobs database not found" in txt, txt)
    check("missing DB is not created (nor its folder)", not missing_db.exists() and not missing_db.parent.exists())
    check("no verdict file: says so", "no verdict line was recorded" in txt and "Result: finished (no verdict line was recorded)" in txt)
    # a database with no tables / an unmigrated jobs table: degrade, no traceback
    bare = root / "bare.db"
    sqlite3.connect(bare).close()
    rep = run(root / "logs", bare)
    check("DB without tables: a note instead of a crash", any("could not be read" in n for n in rep.runs[0].notes), str(rep.runs[0].notes))
    old = root / "old.db"
    con = sqlite3.connect(old)
    con.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, job_url TEXT, should_apply BOOLEAN, first_seen_at DATETIME)")
    con.commit()
    con.close()
    rep = run(root / "logs", old)
    check("an old-schema DB degrades the same way", any("could not be read" in n for n in rep.runs[0].notes))
    (root / "logs" / "run_notes.log").write_text("x")
    (root / "logs" / "cron.log").write_text("x")
    check("other files in the log dir are ignored", [r.stamp for r in rs.list_runs(root / "logs")] == ["20261221_1000"])
    unreadable = root / "logs2"
    unreadable.mkdir()
    (unreadable / "run_20261221_1000.log").write_text("")
    check("an empty log does not crash", run(unreadable, missing_db).runs[0].run_id == "20261221_1000")


def section_cli() -> None:
    print("\n== the command (jobo status) ==")
    _root, log_dir, db = fixture()
    orig = rs.read_crontab_safely
    rs.read_crontab_safely = lambda: None  # the real one runs `crontab -l`
    runner = CliRunner()
    env = {"JOBO_DB_PATH": str(db)}
    try:
        out = runner.invoke(jobo_main.cli, ["status", "--log-dir", str(log_dir)], env=env)
        check("jobo status exits 0 and prints the latest run", out.exit_code == 0 and f"Run {RUN_B}" in out.output, repr(out.exception))
        out_run = runner.invoke(jobo_main.cli, ["status", "--run", RUN_A, "--log-dir", str(log_dir)], env=env)
        check("jobo status --run selects a run", out_run.exit_code == 0 and f"Run {RUN_A}" in out_run.output)
        out_last = runner.invoke(jobo_main.cli, ["status", "--last", "2", "--log-dir", str(log_dir)], env=env)
        check("jobo status --last 2 prints two lines", out_last.exit_code == 0
              and sum(1 for ln in out_last.output.splitlines() if ln.startswith("2026")) == 2, out_last.output)
        out_js = runner.invoke(jobo_main.cli, ["status", "--json", "--log-dir", str(log_dir)], env=env)
        data = json.loads(out_js.output)
        check("jobo status --json: latest run and its needs-you list", data["runs"][0]["run_id"] == RUN_B
              and len(data["runs"][0]["needs_you"]) == 6, str(data["runs"][0]["needs_you"])[:200])
        check("jobo status --json: crontab unreadable -> missed-run check skipped, said so",
              data["missed_runs"] == [] and data["missed_run_check"] == "skipped: unknown (crontab could not be read)",
              str(data.get("missed_run_check")))
        amb = runner.invoke(jobo_main.cli, ["status", "--run", "202612", "--log-dir", str(log_dir)], env=env)
        check("ambiguous --run: exit 1, says 'ambiguous' and lists the runs", amb.exit_code == 1 and "ambiguous" in amb.output
              and RUN_A in amb.output and RUN_B in amb.output and "Traceback" not in amb.output, amb.output)
        bad = runner.invoke(jobo_main.cli, ["status", "--run", "19990101_0000", "--log-dir", str(log_dir)], env=env)
        check("unknown --run: exit 1 with a one-line error", bad.exit_code == 1 and "no run matching" in bad.output
              and "Traceback" not in bad.output)
        both = runner.invoke(jobo_main.cli, ["status", "--run", RUN_A, "--last", "2", "--log-dir", str(log_dir)], env=env)
        check("--run with --last is a usage error", both.exit_code == 2)
        none = runner.invoke(jobo_main.cli, ["status", "--log-dir", str(_root / "nope")], env=env)
        check("no runs: exit 0 and a message", none.exit_code == 0 and "No pipeline runs found" in none.output)
    finally:
        rs.read_crontab_safely = orig
    cmds = {c for c in jobo_main.cli.commands}
    check("status is registered next to the other commands", "status" in cmds and {"run-report", "funnel", "doctor"} <= cmds)


class SpyLog:
    def __init__(self) -> None:
        self.calls: list[str] = []


def spy(owner, name: str, log: SpyLog, label: str | None = None):
    """Replace owner.name with a function that records the call and raises (restore with the returned fn)."""
    orig = getattr(owner, name)

    def boom(*a, **k):
        log.calls.append(label or name)
        raise RuntimeError(f"{label or name} must not be called by jobo status")

    setattr(owner, name, boom)
    return lambda: setattr(owner, name, orig)


def cli_all(log_dir: Path, db: Path) -> list:
    runner = CliRunner()
    return [runner.invoke(jobo_main.cli, [*args, "--log-dir", str(log_dir)], env={"JOBO_DB_PATH": str(db)})
            for args in (["status"], ["status", "--last", "2"], ["status", "--run", RUN_A], ["status", "--json"])]


def section_readonly() -> None:
    orig_tab = rs.read_crontab_safely
    rs.read_crontab_safely = lambda: ""
    try:
        _readonly_body()
    finally:  # a crash inside must not leave the stub behind for the next section
        rs.read_crontab_safely = orig_tab


def _readonly_body() -> None:
    """One layer per check, so removing any single layer fails a test of its own."""
    print("\n== read-only and local (each layer on its own) ==")
    root, log_dir, db = fixture()
    before = (sha(db), db.stat().st_mtime_ns)
    before_files = sorted(p.name for p in db.parent.iterdir())
    guarded = guard_active()

    # layer 1: the connection is opened mode=ro, so SQLite itself refuses writes.
    # Proven twice: by the URI status really hands to sqlite3.connect, and (only OUTSIDE the isolated
    # harness, whose guard refuses every write and records a violation for each attempt) by trying to write.
    uris: list[str] = []

    def recording_connect(database_arg, *a, **k):
        uris.append(str(database_arg))
        return REAL_SQLITE_CONNECT_NOW(database_arg, *a, **k)

    REAL_SQLITE_CONNECT_NOW = sqlite3.connect
    sqlite3.connect = recording_connect
    try:
        session = rs.open_readonly_session(db)
        assert session is not None
        n_jobs = session.execute(text("SELECT count(*) FROM jobs")).scalar()
        wrote = False
        if not guarded:
            for stmt in ("UPDATE jobs SET company_name = 'x'", "DELETE FROM jobs", "DROP TABLE jobs", "CREATE TABLE t (a INT)"):
                try:
                    session.execute(text(stmt))
                    session.commit()
                    wrote = True
                except (OperationalError, sqlite3.DatabaseError):  # not an OperationalError under every guard
                    session.rollback()
        engine = session.get_bind()
        session.close()
        engine.dispose()  # type: ignore[union-attr]
    finally:
        sqlite3.connect = REAL_SQLITE_CONNECT_NOW
    check("layer 1 (mode=ro): the database is opened with a mode=ro URI", bool(uris) and all("mode=ro" in u for u in uris)
          and n_jobs == 12, f"{uris} {n_jobs}")
    if guarded:
        check("layer 1: (under the isolated harness guard no write is attempted; the guard itself refuses them)", True)
    else:
        check("layer 1 (mode=ro): UPDATE, DELETE, DROP and CREATE are all refused by SQLite", not wrote and sha(db) == before[0])

    # layer 2: no ledger writer is ever called (spies raise; a swallowed error would still be recorded)
    log = SpyLog()
    restores = [spy(rr, n, log, f"run_report.{n}") for n in ("build_report", "upsert_run", "ledger_set", "_recount")]
    try:
        outs = cli_all(log_dir, db)
    finally:
        for r in restores:
            r()
    check("layer 2: run_report.build_report / upsert_run / ledger_set are never called", log.calls == [], str(log.calls))
    check("layer 2: the four command forms still work", all(o.exit_code == 0 for o in outs), repr([o.exception for o in outs]))

    # layer 3: no init_db / migration / table creation
    log = SpyLog()
    restores = [spy(database, "init_db", log, "init_db"), spy(Base.metadata, "create_all", log, "create_all")]
    try:
        outs = cli_all(log_dir, db)
        old = tmpdir() / "old-schema.db"
        con = sqlite3.connect(old)
        con.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, job_url TEXT, should_apply BOOLEAN, first_seen_at DATETIME)")
        con.commit()
        con.close()
        old_hash = sha(old)
        run(log_dir, old)
    finally:
        for r in restores:
            r()
    check("layer 3: init_db and create_all are never called", log.calls == [], str(log.calls))
    check("layer 3: an old-schema database is left exactly as it was (no migration)", sha(old) == old_hash)

    # layer 4: a missing database is never created
    ghost = root / "ghost" / "jobs.db"
    check("layer 4: open_readonly_session on a missing file is None, nothing created", rs.open_readonly_session(ghost) is None and not ghost.parent.exists())
    rep = run(log_dir, ghost)
    check("layer 4: status on a missing database says so and creates nothing", not ghost.parent.exists()
          and any("not found" in n for n in rep.runs[0].notes))

    # layer 5: no network
    calls: list[str] = []

    def blocked(name):
        def f(*a, **k):
            calls.append(name)
            raise OSError(f"network blocked in test: {name}")
        return f

    patches = [(socket.socket, "connect", blocked("socket.connect")), (socket.socket, "connect_ex", blocked("socket.connect_ex")),
               (socket, "create_connection", blocked("create_connection")), (socket, "getaddrinfo", blocked("getaddrinfo")),
               (urllib.request, "urlopen", blocked("urlopen"))]
    saved = [(o, n, getattr(o, n)) for o, n, _ in patches]
    for o, n, f in patches:
        setattr(o, n, f)
    try:
        outs = cli_all(log_dir, db)
    finally:
        for o, n, f in saved:
            setattr(o, n, f)
    check("layer 5: all four command forms work with the network blocked", all(o.exit_code == 0 for o in outs), repr([o.exception for o in outs]))
    check("layer 5: no network call was attempted", calls == [], str(calls))
    src = Path(rs.__file__).read_text()
    check("layer 5: the module imports nothing that can reach the network or run a program",
          not re.search(r"^\s*(?:import|from)\s+(?:urllib\.request|requests|httpx|http\.client|smtplib|socket|subprocess|googleapiclient)\b", src, re.M))

    # outcome: nothing on disk changed
    check("database file byte-identical afterwards", sha(db) == before[0])
    check("database mtime unchanged", db.stat().st_mtime_ns == before[1])
    check("no journal / new file next to the database", sorted(p.name for p in db.parent.iterdir()) == before_files)
    con = sqlite3.connect(db)
    ledger = [con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("failure_ledger_runs", "failure_ledger")]
    con.close()
    check("failure ledger tables still empty (run-report would have filled them)", ledger == [0, 0], str(ledger))
    check("the log files are not modified", (log_dir / f"run_{RUN_B}.log").read_text() == log_b())


def section_harness_compat() -> None:
    """scripts/run_isolated_regressions.py opens disk databases through an authorizer that allows
    reads and table_info-style PRAGMAs but denies any PRAGMA that sets a value. status must work under it."""
    print("\n== compatible with the isolated harness's SQLite authorizer ==")
    _root, log_dir, db = fixture()
    violations: list[str] = []
    real_connect = sqlite3.connect
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
               sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT, sqlite3.SQLITE_RECURSIVE}

    def harness_connect(database_arg, *args, **kwargs):  # same rules as run_isolated_regressions.py
        conn = real_connect(database_arg, *args, **kwargs)

        def authorize(action, first, second, dbname, trigger):
            if action in allowed:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_PRAGMA and (
                second is None or first in {"table_info", "table_xinfo", "index_info", "index_list", "foreign_key_list"}
            ):
                return sqlite3.SQLITE_OK
            violations.append(f"{action} {first} {second}")
            return sqlite3.SQLITE_DENY

        conn.set_authorizer(authorize)
        return conn

    sqlite3.connect = harness_connect
    try:
        rep = run(log_dir, db)
    finally:
        sqlite3.connect = real_connect
    st = rep.runs[0]
    check("status runs under the harness authorizer with no refused operation", violations == [], str(violations))
    check("...and still produced the database-backed sections", st.needs_you and st.replies is not None
          and not any("could not be read" in n for n in st.notes), str(st.notes))
    # the harness rule really bites: a PRAGMA with a value is refused (so re-adding query_only would fail)
    sqlite3.connect = harness_connect
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            conn.execute("PRAGMA query_only = ON")
            bit = False
        except sqlite3.DatabaseError:
            bit = True
        conn.close()
    finally:
        sqlite3.connect = real_connect
    check("(the authorizer copy refuses `PRAGMA query_only = ON`, as the real harness does)", bit)
    check("the module sets no PRAGMA", "PRAGMA" not in "\n".join(
        ln for ln in Path(rs.__file__).read_text().splitlines() if not ln.lstrip().startswith(("#", '"""'))
        and "PRAGMA" in ln and "query_only" in ln))


def section_timezone() -> None:
    print("\n== time zones: UTC-stored columns vs local-time logs ==")
    original = (os.environ.get("TZ"), LOCAL_OFFSET)
    try:
        for name, h, m in (("Asia/Kolkata", 5, 30), ("America/New_York", -5, 0), ("Pacific/Auckland", 13, 0)):
            set_tz(name, h, m)
            _root, log_dir, db = fixture()
            rep = run(log_dir, db)
            st = rep.runs[0]
            check(f"{name}: good fits = the 9 jobs first seen in the run (stored UTC), not the one at 10:05 UTC",
                  st.triage and st.triage["good_fits"] == 9, str(st.triage))
            check(f"{name}: previous-run reply window converted too", (st.replies or {}).get("rejected") == 1
                  and (st.replies or {}).get("offer") == ["Hooli"], str(st.replies))
            check(f"{name}: older run does not count the later jobs", (run(log_dir, db, run=RUN_A).runs[0].triage or {}).get("good_fits", 0) in (0, None))
        # explicit edge: a job first seen 1 minute before the run's first log line, in UTC terms
        set_tz("Asia/Kolkata", 5, 30)
        _root, log_dir, db = fixture()
        engine = create_engine(f"sqlite:///{db}")
        with Session(engine) as s2:
            s2.add_all([job(320, "Edge Early", None, first_seen=utc_of(datetime(2026, 12, 21, 9, 59))),
                        job(321, "Edge In", None, first_seen=utc_of(datetime(2026, 12, 21, 10, 0, 30)))])
            s2.commit()
        engine.dispose()
        fits = run(log_dir, db).runs[0].triage["good_fits"]
        check("window edges: 09:59 local is out, 10:00:30 local is in (9 + 1)", fits == 10, str(fits))
        # the converter itself, against an explicit offset
        check("_utc_naive agrees with the explicit offset", rs._utc_naive(datetime(2026, 12, 21, 10, 0)) == datetime(2026, 12, 21, 4, 30))
    finally:
        if original[0] is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original[0]
        time.tzset()
        globals()["LOCAL_OFFSET"] = original[1]
    set_tz("Asia/Kolkata", 5, 30)


def section_overlap() -> None:
    print("\n== a SKIPPED_OVERLAP run names the run it gave way to ==")
    root = tmpdir()
    ld = root / "logs"
    ld.mkdir()
    holder = ld / "run_20261221_0600.log"
    holder.write_text(f"{ts(datetime(2026, 12, 21, 6, 0, 1))} === apply starting ===\n[301] Applying (attempt 1/3)\n")
    stub = ld / "run_20261221_1000.log"
    stub.write_text(f"{ts(datetime(2026, 12, 21, 10, 0, 1))} Another pipeline instance is already running (pid 4242 holds /tmp/x). Skipping this slot.\n")
    (ld / "pipeline_verdicts.jsonl").write_text(json.dumps({
        "ts": "2026-12-21T04:30:00Z", "overall": "SKIPPED_OVERLAP", "stages": [], "log": str(stub)}) + "\n")
    set_mtime(stub, datetime(2026, 12, 21, 10, 0, 2))
    set_mtime(holder, NOW - timedelta(minutes=300))
    rep = run(ld, root / "none.db")
    st = rep.runs[0]
    txt = rs.render(rep)
    check("latest is the stub, with its own verdict", st.run_id == "20261221_1000" and st.overall == "SKIPPED_OVERLAP")
    check("it names the unfinished run it skipped for", st.skipped_for and st.skipped_for["run_id"] == "20261221_0600"
          and st.skipped_for["state"] == "stuck", str(st.skipped_for))
    problem_lines = [ln for ln in txt.splitlines() if ln.startswith("  !")]
    check("default view: ONE line: skipped because run ... had not finished and that run looks stuck",
          len(problem_lines) == 1 and "skipped because run 20261221_0600" in problem_lines[0]
          and "looks stuck" in problem_lines[0] and "5.0 h" in problem_lines[0] and txt.count("stuck") == 1, txt)
    check("JSON carries it", rep.to_json()["runs"][0]["skipped_for"]["run_id"] == "20261221_0600")
    set_mtime(holder, NOW - timedelta(minutes=20))
    rep = run(ld, root / "none.db")
    txt = rs.render(rep)
    check("a holder that is still running: named, no stuck warning", rep.runs[0].skipped_for["state"] == "running"
          and "skipped because run 20261221_0600" in txt and "still running" in txt and "looks stuck" not in txt, txt)
    holder.write_text(holder.read_text() + f"{ts(datetime(2026, 12, 21, 9, 0, 0))} === run complete, failed=0 ===\n")
    rep = run(ld, root / "none.db")
    check("a holder that has finished since: no skipped_for, a note instead", rep.runs[0].skipped_for is None
          and any("finished since" in n for n in rep.runs[0].notes))
    holder.write_text(f"{ts(datetime(2026, 12, 21, 6, 0, 1))} === apply starting ===\n")
    set_mtime(holder, NOW - timedelta(minutes=300))
    check("--run on the stub does not go looking", run(ld, root / "none.db", run="20261221_1000").runs[0].skipped_for is None)
    check("--last does not either (one line per run)", all(r.skipped_for is None for r in run(ld, root / "none.db", last=2).runs))

    # two stubs in a row behind a stuck holder: both are stepped over, the holder is blamed
    stub2 = ld / "run_20261221_1100.log"
    stub2.write_text(f"{ts(datetime(2026, 12, 21, 11, 0, 1))} Another pipeline instance is already running (pid 4242). Skipping this slot.\n")
    with (ld / "pipeline_verdicts.jsonl").open("a") as f:
        f.write(json.dumps({"ts": "x", "overall": "SKIPPED_OVERLAP", "stages": [], "log": str(stub2)}) + "\n")
    set_mtime(stub2, datetime(2026, 12, 21, 11, 0, 2))
    rep = run(ld, root / "none.db", now=datetime(2026, 12, 21, 11, 10))
    check("a second skipped run in a row is stepped over; the stuck holder is still blamed",
          rep.runs[0].run_id == "20261221_1100" and (rep.runs[0].skipped_for or {}).get("run_id") == "20261221_0600", str(rep.runs[0].skipped_for))

    # no stale blame: an old killed run, then a finished real run, then the stub
    root2 = tmpdir()
    ld2 = root2 / "logs"
    ld2.mkdir()
    old = ld2 / "run_20261130_1000.log"  # killed weeks ago, never finished
    old.write_text(f"{ts(datetime(2026, 11, 30, 10, 0, 1))} === apply starting ===\n")
    set_mtime(old, datetime(2026, 11, 30, 10, 30))
    real = ld2 / "run_20261221_0600.log"
    real.write_text(f"{ts(datetime(2026, 12, 21, 6, 0, 1))} === run complete, failed=0 ===\n")
    stub3 = ld2 / "run_20261221_1000.log"
    stub3.write_text(f"{ts(datetime(2026, 12, 21, 10, 0, 1))} Another pipeline instance is already running (pid 1). Skipping this slot.\n")
    (ld2 / "pipeline_verdicts.jsonl").write_text("\n".join(json.dumps(r) for r in (
        {"ts": "x", "overall": "OK", "stages": [], "log": str(real)},
        {"ts": "x", "overall": "SKIPPED_OVERLAP", "stages": [], "log": str(stub3)})) + "\n")
    set_mtime(real, datetime(2026, 12, 21, 6, 50))
    set_mtime(stub3, datetime(2026, 12, 21, 10, 0, 2))
    rep = run(ld2, root2 / "none.db")
    txt3 = rs.render(rep)
    check("no stale blame: the first run before the stub finished, so the old killed run is not blamed",
          rep.runs[0].skipped_for is None and "20261130" not in txt3 and "looks stuck" not in txt3
          and any("finished since" in n for n in rep.runs[0].notes), txt3)
    # a stub whose predecessor is a finished (old-style) SKIPPED_BUDGET run (not an overlap stub) also stops the walk
    (ld2 / "pipeline_verdicts.jsonl").write_text("\n".join(json.dumps(r) for r in (
        {"ts": "x", "overall": "SKIPPED_BUDGET", "stages": [], "log": str(real)},
        {"ts": "x", "overall": "SKIPPED_OVERLAP", "stages": [], "log": str(stub3)})) + "\n")
    check("the walk stops at any finished non-overlap run", run(ld2, root2 / "none.db").runs[0].skipped_for is None)


def section_models() -> None:
    print("\n== which model ran the jobs, when jobo switched, both models out ==")
    root = tmpdir()
    ld = root / "logs"
    ld.mkdir()
    lg = ld / "run_20261221_1000.log"
    at = lambda h, m: datetime(2026, 12, 21, h, m, 0)  # noqa: E731 - naive local, like the log
    lg.write_text("\n".join([
        f"{ts(at(10, 0))} === triage starting ===",
        "  Scored by: claude/sonnet x4, opencode-go/deepseek-v4.1-flash x2",
        f"{ts(at(10, 5))} === triage OK ===",
        f"{ts(at(10, 6))} === apply starting ===",
        "  Models:             claude-agent/sonnet x1, opencode-go/deepseek-v4.1-flash x3",
        "  MODELS OUT OF USAGE: Both models are out of usage (Sonnet until 15:00, DeepSeek until 11:30); the stage "
        "stopped, the jobs it did not reach stay queued, nothing was charged",
        f"{ts(at(10, 20))} !!! apply STOPPED: both models are out of usage - jobs left queued for the next run !!!",
        f"{ts(at(10, 21))} === run complete, failed=0, but both models ran out of usage ===",
    ]) + "\n")
    (ld / "pipeline_verdicts.jsonl").write_text(json.dumps({
        "ts": "x", "overall": "STOPPED_MODELS_OUT", "log": str(lg),
        "stages": [{"stage": "triage", "verdict": "OK"}, {"stage": "apply", "verdict": "MODELS_OUT"}]}) + "\n")

    def event(model, h, m, until_h, until_m, stage):
        aware = lambda d: d.astimezone(timezone.utc).isoformat()  # noqa: E731
        return json.dumps({"at": aware(at(h, m)), "kind": "limit", "model": model, "stage": stage,
                           "until": aware(at(until_h, until_m)), "detail": "x"})

    state = root / "state"
    state.mkdir()
    (state / "model_events.jsonl").write_text("\n".join([
        event("claude-agent/sonnet", 6, 0, 7, 0, "apply"),       # over before the run: not shown
        event("claude-agent/sonnet", 10, 2, 15, 0, "triage"),
        event("claude-agent/sonnet", 10, 3, 15, 0, "triage"),    # a second worker: one line
        event("opencode-go/deepseek-v4.1-flash", 10, 18, 11, 30, "apply"),
        "not json",
    ]) + "\n")
    old = os.environ.get("JOBO_OPENCODE_STATE_DIR")
    os.environ["JOBO_OPENCODE_STATE_DIR"] = str(state)
    try:
        report = run(ld, root / "none.db")
        st = report.runs[0]
        out = rs.render(report)
    finally:
        if old is None:
            os.environ.pop("JOBO_OPENCODE_STATE_DIR", None)
        else:
            os.environ["JOBO_OPENCODE_STATE_DIR"] = old
    check("jobs per model, per stage, by plain name",
          "Models (jobs each ran): triage Sonnet 4, DeepSeek 2; apply DeepSeek 3, Sonnet 1" in out, out)
    check("when jobo switched, and until when (one line per stretch)",
          "Sonnet ran out of usage at 10:02 (triage): switched to DeepSeek until 15:00" in out
          and out.count("Sonnet ran out of usage") == 1 and "at 06:00" not in out, out)
    check("DeepSeek running out while Sonnet is still out does not claim a switch back to Sonnet",
          "DeepSeek ran out of usage at 10:18 (apply), until 11:30; Sonnet was out too, so no model was left" in out
          and "switched to Sonnet" not in out, out)
    only = {"jobs": {}, "out": {}, "started": datetime(2026, 12, 21, 10, 0).astimezone().isoformat(), "switches": [
        {"model": "opencode-go/deepseek-v4.1-flash", "stage": "apply",
         "at": datetime(2026, 12, 21, 10, 18).astimezone().isoformat(),
         "until": datetime(2026, 12, 21, 11, 30).astimezone().isoformat()}]}
    from module4 import model_usage
    said = model_usage.lines(only, now=datetime(2026, 12, 21, 10, 30))
    check("... and with Sonnet available, DeepSeek's limit switches to Sonnet, then back",
          said == ["DeepSeek ran out of usage at 10:18 (apply): switched to Sonnet until 11:30, then back to DeepSeek"],
          str(said))
    both = [p for p in st.problems if "Both models are out of usage (Sonnet until 15:00, DeepSeek until 11:30)" in p]
    check("both out is one problem line that says the jobs stay queued",
          len(both) == 1 and both[0].startswith("apply: stopped") and "stay queued" in both[0]
          and not any("models out" in p for p in st.problems), str(st.problems))
    check("the run's result says so in words", "both models were out of usage" in st.overall_text, st.overall_text)
    check("--json carries the counts", st.to_json()["models"]["jobs"]["apply"]["opencode-go/deepseek-v4.1-flash"] == 3)
    check("--last line calls it models out", "models out" in rs.render_line(st), rs.render_line(st))
    check("no budget or quota wording", not re.search("budget|quota", out, re.I), out)

    # the verdict alone (the log's summary lines lost) still names the problem
    lg.write_text(f"{ts(at(10, 0))} === apply starting ===\n{ts(at(10, 1))} === run complete, failed=0 ===\n")
    p = run(ld, root / "none.db").runs[0].problems
    check("a MODELS_OUT verdict with no summary line is still a problem",
          "apply: stopped, both models were out of usage; jobs are left queued" in p, str(p))


def section_robustness() -> None:
    print("\n== junk in pipeline_verdicts.jsonl, crontab timeout ==")
    _root, log_dir, db = fixture()
    vf = log_dir / "pipeline_verdicts.jsonl"
    good = vf.read_text()
    vf.write_text("null\n[1, 2]\n5\n\"text\"\ntrue\n{not json\n\n" + good + "null\n")
    check("find_verdict skips non-object lines and still finds the run's verdict",
          (rr.find_verdict(log_dir / f"run_{RUN_B}.log", vf) or {}).get("overall") == "FAILED")
    check("find_verdict: only junk -> None, no crash", (vf.write_text("null\n[]\n7\n") or True)
          and rr.find_verdict(log_dir / f"run_{RUN_B}.log", vf) is None)
    vf.write_text("null\n[1]\n42\n" + good)
    rep = run(log_dir, db, now=datetime(2026, 12, 21, 23, 0))
    check("status survives non-object verdict lines (latest run, missed-run scan)", rep.runs[0].overall == "FAILED"
          and len(rep.missed) == 1, str(rep.missed))
    check("_verdict_starts skips them", len(rs._verdict_starts(vf)) == 2)

    # crontab -l: bounded, and a timeout means 'schedule unknown'
    seen: dict = {}
    real_run, real_which = doctor.subprocess.run, doctor.shutil.which

    def fake_run(cmd, **kw):
        seen["cmd"], seen["timeout"] = cmd, kw.get("timeout", "absent")
        raise doctor.subprocess.TimeoutExpired(cmd, kw.get("timeout"))

    doctor.subprocess.run = fake_run
    doctor.shutil.which = lambda name: "/usr/bin/crontab"
    try:
        got = rs.read_crontab_safely()
        rep = rs.status(log_dir=log_dir, db_path=db, now=datetime(2026, 12, 21, 23, 0), crontab_text=rs.read_crontab_safely())
        seen_status = dict(seen)
        try:
            doctor.read_crontab()
        except doctor.subprocess.TimeoutExpired:
            pass
    finally:
        doctor.subprocess.run, doctor.shutil.which = real_run, real_which
    check("crontab -l is run read-only with a 5 second timeout", seen_status["cmd"] == ["crontab", "-l"] and seen_status["timeout"] == 5, str(seen_status))
    check("a crontab timeout gives None, not an exception", got is None)
    check("a crontab timeout: schedule unknown, missed-run check skipped", rep.schedule_known is False and rep.missed == [])
    check("the doctor's own call is unchanged (no timeout)", seen["timeout"] is None, str(seen))

    def fake_oserror(cmd, **kw):
        raise PermissionError("no crontab for you")

    doctor.subprocess.run, doctor.shutil.which = fake_oserror, lambda name: "/usr/bin/crontab"
    try:
        got = rs.read_crontab_safely()
    finally:
        doctor.subprocess.run, doctor.shutil.which = real_run, real_which
    check("an OS error reading the crontab gives None too", got is None)


def git_index_files(repo: Path) -> list[str] | None:
    """Paths in the repo's git index (what `git ls-files` prints), read straight from the index file so
    no program is run (the isolated harness refuses subprocesses). None when it cannot be read
    (no .git, a v4 index): the caller then walks the tree."""
    try:
        dot = repo / ".git"
        if dot.is_file():  # a worktree: ".git" holds "gitdir: <path>"
            gitdir = Path(dot.read_text().split(":", 1)[1].strip())
            gitdir = gitdir if gitdir.is_absolute() else (repo / gitdir)
        else:
            gitdir = dot
        data = (gitdir / "index").read_bytes()
        sig, version, count = struct.unpack(">4sII", data[:12])
        if sig != b"DIRC" or version not in (2, 3):
            return None
        out, off = [], 12
        for _ in range(count):
            flags = struct.unpack(">H", data[off + 60:off + 62])[0]
            start = off + 62 + (2 if version >= 3 and flags & 0x4000 else 0)
            length = flags & 0xFFF
            end = start + length if length < 0xFFF else data.index(b"\0", start)
            out.append(data[start:end].decode("utf-8", "surrogateescape"))
            off += ((start - off) + (end - start) + 8) & ~7  # entry + 1..8 NULs, padded to 8 bytes
        return out
    except (OSError, ValueError, IndexError, struct.error):
        return None


def section_watchdog_gone() -> None:
    print("\n== the Telegram watchdog is gone ==")
    check("scripts/run_watchdog.py is deleted", not (REPO / "scripts" / "run_watchdog.py").exists())
    me = Path(__file__).resolve()
    pattern = re.compile(rb"telegram|watchdog|api\.telegram|TELEGRAM_", re.I)
    tracked = git_index_files(REPO)
    if tracked is not None and not guard_active():
        try:  # cross-check the index reader against git itself (a program run: not under the harness)
            listed = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True, timeout=30)
            if listed.returncode == 0:
                check("the git-index reader lists exactly what `git ls-files` lists", sorted(tracked) == sorted(listed.stdout.splitlines()),
                      f"{len(tracked)} vs {len(listed.stdout.splitlines())}")
        except (OSError, subprocess.SubprocessError):
            pass
    if tracked is not None:
        # Only git-tracked files: local junk (data/, logs, backups, .env) can neither hide a hit nor cause a false one.
        files = [REPO / p for p in tracked if not p.startswith("personal/")]
        how = "git-tracked files"
    else:  # no git metadata (a source tarball): walk, skipping the top-level .git, .venv, personal/ and data/
        files, how = [], "a directory walk"
        for dirpath, dirnames, filenames in os.walk(REPO):
            here = Path(dirpath)
            dirnames[:] = [d for d in dirnames if d not in ("__pycache__", ".ruff_cache", ".pytest_cache")
                           and not (here == REPO and d in (".git", ".venv", "personal", "data"))]
            files += [here / fn for fn in filenames if not (fn.startswith(".env") and fn != ".env.example")]
    hits, scanned = [], 0
    for p in files:
        if p.resolve() == me:
            continue  # this file talks about them
        try:
            body = p.read_bytes()
        except OSError:
            continue  # tracked but deleted in this checkout
        scanned += 1
        if pattern.search(body):
            hits.append(str(p.relative_to(REPO)))
    check(f"the scan really covered the repo ({how}: more than 200 files)", scanned > 200, f"{scanned} via {how}")
    check("no tracked file outside personal/ mentions telegram or a watchdog", not hits, ", ".join(hits))
    check("no cron line or wizard step installs anything but daily_pipeline.sh",
          all("daily_pipeline.sh" in line for line in __import__("jobo_setup.wizard", fromlist=["x"]).cron_lines(REPO)))


CHILD = r'''
import importlib.util, json, sys, traceback
from pathlib import Path
repo, root, port = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
spec = importlib.util.spec_from_file_location("run_isolated_regressions", repo / "scripts" / "run_isolated_regressions.py")
harness = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = harness
spec.loader.exec_module(harness)
guards = harness.Guards(root, port, root / "headless-chromium")
guards.install()   # the real guard: audit hook, URL/socket/subprocess/write refusals, SQLite authorizer
sys.path.insert(0, str(repo))
code = 1
try:
    spec2 = importlib.util.spec_from_file_location("isolated_test_run_status", repo / "scripts" / "test_run_status.py")
    module = importlib.util.module_from_spec(spec2)
    sys.modules[spec2.name] = module
    spec2.loader.exec_module(module)
    code = int(module.main() or 0)
except BaseException:
    traceback.print_exc()
print("HARNESS_GUARD_VIOLATIONS " + json.dumps(guards.violations), flush=True)
sys.exit(1 if guards.violations else code)
'''


def section_real_guards() -> None:
    """Run this whole suite in a child process under the REAL Guards class from
    scripts/run_isolated_regressions.py (what `run_regression_tests.sh` does per suite). The full runner
    needs Linux /proc and a system Chromium; Guards itself works on macOS, so use it directly."""
    print("\n== the whole suite under the real isolated-harness Guards ==")
    if guard_active():
        check("(already running under the harness Guards: no nested run)", True)
        return
    spec = importlib.util.spec_from_file_location("run_isolated_regressions_outer", REPO / "scripts" / "run_isolated_regressions.py")
    harness = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    sys.modules[spec.name] = harness  # type: ignore[union-attr]
    spec.loader.exec_module(harness)  # type: ignore[union-attr]
    root = tmpdir()
    env = harness.environment(root, 45871, "/usr/bin/true")  # allowlisted env, sandboxed HOME/TMPDIR; launches nothing
    env["PYTHON_DOTENV_DISABLED"] = "1"
    proc = subprocess.run([sys.executable, "-c", CHILD, str(REPO), str(root), "45871"], env=env, cwd=REPO,
                          capture_output=True, text=True, timeout=600)
    out = proc.stdout + proc.stderr
    violations = re.findall(r"HARNESS_GUARD_VIOLATIONS (\[.*\])", out)
    counts = re.findall(r"(\d+)/(\d+) passed", out)
    check("real Guards: the suite exits 0", proc.returncode == 0, out[-600:])
    check("real Guards: no guard violation recorded", violations == ["[]"], str(violations) + out[-300:])
    check("real Guards: the nested run passed every check", bool(counts) and counts[-1][0] == counts[-1][1] and int(counts[-1][1]) > 100,
          str(counts[-1:]))


def main() -> int:
    set_tz("Asia/Kolkata", 5, 30)
    if "--sample" in sys.argv:
        _root, log_dir, db = fixture()
        print(rs.render(run(log_dir, db)))
        print("\n--- --last 2 ---")
        print(rs.render(run(log_dir, db, last=2, now=datetime(2026, 12, 21, 23, 0)), compact=True))
        cleanup()
        return 0
    try:
        for fn in (section_latest, section_replies, section_needs_you, section_one_definition, section_problems, section_missed, section_selection, section_empty, section_cli, section_readonly, section_harness_compat, section_timezone, section_overlap, section_models, section_robustness, section_watchdog_gone, section_real_guards):
            try:
                fn()
            except Exception as exc:  # a crash is a failure, not an early exit
                import traceback
                check(f"{fn.__name__} ran to the end", False, "".join(traceback.format_exception_only(type(exc), exc)).strip()[:200])
            finally:  # a section that crashed mid-patch must not leak its stubs into the next one
                sqlite3.connect = REAL_SQLITE_CONNECT
                rs.read_crontab_safely = REAL_READ_CRONTAB
    finally:
        cleanup()
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} passed")
    if passed != len(results):
        print("\nFailures:")
        for label, ok, note in results:
            if not ok:
                print(f"  {label}: {note}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
