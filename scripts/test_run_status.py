#!/usr/bin/env python3
"""Test `jobo status` (module4/run_status.py): the on-demand run summary.

Offline and synthetic: a temp SQLite database with invented companies in every
interesting status, temp run logs shaped like scripts/daily_pipeline.sh's, a temp
pipeline_verdicts.jsonl and fake crontab text. Covers the summary content, --run,
--last, the reply window, the needs-you list, the problem lines (failed stage, Gmail
and Claude sign-in, stuck run, missed scheduled run), graceful empty states, and that
the command writes nothing to the database and touches no network.

Also checks the old Telegram watchdog is gone and nothing in the repo sends it.

Run: JOBO_ATTACH_CANARY=0 JOBO_PERSONAL_DIR=personal.example \\
     uv run python scripts/test_run_status.py
     (add --sample to print the synthetic report instead of running the checks)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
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
from module4 import address_wall, application_caps, captcha_walls, google_forms, sent_park  # noqa: E402
from module4 import run_report as rr  # noqa: E402
from module4 import run_status as rs  # noqa: E402
from module4.outcome_taxonomy import classify_outcome  # noqa: E402

results: list[tuple[str, bool, str]] = []
TMP_DIRS: list[Path] = []


def check(label: str, ok: bool, note: str = "") -> None:
    results.append((label, bool(ok), note))
    print(f"  {'PASS' if ok else 'FAIL'}  {label:72s} {note if not ok else ''}")


def tmpdir() -> Path:
    d = Path(tempfile.mkdtemp(prefix="jobo-status-"))
    TMP_DIRS.append(d)
    return d


def cleanup() -> None:
    for d in TMP_DIRS:
        shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ fixtures

NOW = datetime(2026, 12, 21, 11, 30)  # naive local, like the logs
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
        "Prefilter:", "  Examined: 14", "  Dropped:  6", "    location_us_only: 4", "    internship: 2",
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
        rec(RUN_B, "FAILED", ok + [("directsdk_patch", "OK"), ("apply", "DEGRADED")]),
    ]) + "\n"


def job(jid: int, company: str, status: str | None, *, applied=False, should_apply=True,
        first_seen=datetime(2026, 12, 21, 10, 5), url: str | None = None) -> JobModel:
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
            first_seen=datetime(2026, 12, 19, 9, 0)),
    ]
    prev_utc = rs._utc_naive(datetime(2026, 12, 20, 22, 0))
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
    kw.setdefault("crontab_text", None)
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
    check("header: id, start time, finished, verdict", f"Run {RUN_B}" in txt and "Mon 21 Dec 10:00" in txt
          and "finished in 101 min" in txt and "Verdict: FAILED" in txt, txt.splitlines()[0])
    check("collected per source", st.collected == {"gmail_alerts": 9, "jobfound": 5}
          and "Collected: 14 new jobs (gmail alerts 9, jobfound 5)" in txt)
    check("enriched counts", "Enriched: 12 of 14 read, 2 failed" in txt)
    check("prefiltered out with top reasons", "Filtered out before scoring: 6 (location_us_only 4; internship 2)" in txt)
    check("good fits among the run's new jobs (funnel window)", "9 good fits" in txt and "scored 8" in txt, txt)
    a = st.apply or {}
    check("apply: applied / failed / may have been sent from the log counters",
          a.get("applied") == 1 and a.get("failed") == 2 and a.get("may_have_been_sent") == 1)
    check("apply: set aside counted from the rows, by reason",
          a.get("set_aside") == {"may_have_been_sent": 1, "captcha_wall": 1, "needs_address": 1,
                                 "needs_google_signin": 1, "app_cap": 1}, str(a.get("set_aside")))
    check("apply line in plain words", "Apply: 1 applied, 4 set aside (" in txt and "1 captcha wall" in txt
          and "2 failed" in txt and "1 may have been sent - check these" in txt and "1 dead listing" in txt, txt)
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
    check("signature rule used for the needs_g row is the real one",
          rr.signature_for("stuck:The apply page only offers Continue with Google sign-in; no email route", "Wingtip")
          == "signin:oauth_only")
    check("parked and needs_g rows listed, most urgent first, wait-only cap and plain failures left out",
          kinds == [(302, "may_have_been_sent"), (310, "may_have_been_sent"), (304, "needs_address"),
                    (305, "needs_google_signin"), (303, "captcha_wall"), (306, "signin:oauth_only")], str(kinds))
    by = {r["job_id"]: r for r in rows}
    check("each row has a reason", all(r["reason"] for r in rows))
    check("sent-park reason carries the detail", "ran out of usage" in by[302]["reason"])
    check("link is the job page, or the form for a Google Form park",
          by[302]["link"] == "https://jobs.example.com/302"
          and by[304]["link"] == "https://www.linkedin.com/jobs/view/304/"
          and by[305]["link"] == "https://forms.example.com/f/abc123")
    check("a park from an earlier run is marked", by[310]["this_run"] is False and by[302]["this_run"] is True)
    txt = rs.render(rep)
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


def section_problems() -> None:
    print("\n== problems ==")
    _root, log_dir, db = fixture()
    st = run(log_dir, db).runs[0]
    txt = rs.render(run(log_dir, db))
    check("a DEGRADED stage is a problem", any("apply: finished but went badly" in p for p in st.problems), str(st.problems))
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
    check("a SKIPPED_* stage is reported", any(x.startswith("triage: skipped (budget)") for x in p), str(p))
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
    check("Claude sign-in failure: one line, error count, where, fix", len(auth) == 1 and "2 error line(s)" in auth[0]
          and "triage" in auth[0] and "claude /login" in auth[0], str(st.problems))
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
    check("stuck header says STUCK", "STUCK" in rs.render(run(ld, root / "none.db")).splitlines()[0])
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
    check("schedule read from crontab lines (comments ignored)", rep.missed == [], str(rep.missed))
    cron2 = f"*/5 * * * * {rs.REPO}/scripts/daily_pipeline.sh\n30 6 * * * {rs.REPO}/scripts/daily_pipeline.sh\n"
    slots, src = rs.schedule_slots(env={}, crontab_text=cron2, root=rs.REPO)
    check("crontab: simple lines used, fancy lines skipped", slots == [(6, 30)] and src == "crontab", f"{slots} {src}")
    slots, src = rs.schedule_slots(env={}, crontab_text="0 10 * * * /other/scripts/daily_pipeline.sh\n", root=rs.REPO)
    check("crontab lines of another checkout are ignored (default used)", src == "default" and slots == [(10, 0), (22, 0)])
    slots, src = rs.schedule_slots(env={"JOBO_RUN_HOURS": "junk"}, crontab_text=None)
    check("an unusable JOBO_RUN_HOURS falls back to the default", src == "default")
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
    check("--run 2026 (ambiguous prefix) is not guessed", rs.resolve_run("2026", rs.list_runs(log_dir)) is None)
    a = run(log_dir, db, run=RUN_A).runs[0]
    check("an older run shows its own verdict and collected count", a.overall == "OK" and a.collected == {"gmail_alerts": 2})
    rep = run(log_dir, db, last=2)
    check("--last 2: two runs, newest first", [r.run_id for r in rep.runs] == [RUN_B, RUN_A])
    lines = rs.render(rep, compact=True).splitlines()
    check("--last 2: one compact line per run", len(lines) == 2 and lines[0].startswith(RUN_B) and lines[1].startswith(RUN_A), str(lines))
    check("compact line carries counts", "new 14" in lines[0] and "applied 1" in lines[0] and "needs-you 5" in lines[0]
          and "problems 1" in lines[0] and "FAILED" in lines[0], lines[0])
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
    check("no verdict file: says so", "no verdict line was recorded" in txt and "Verdict: none" in txt)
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
        check("jobo status --json parses", data["runs"][0]["run_id"] == RUN_B and len(data["runs"][0]["needs_you"]) == 6
              and data["missed_runs"] == [] or isinstance(data["missed_runs"], list))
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


def section_readonly() -> None:
    print("\n== read-only and local ==")
    _root, log_dir, db = fixture()
    before = (sha(db), db.stat().st_mtime_ns)
    before_files = sorted(p.name for p in db.parent.iterdir())
    con = sqlite3.connect(db)
    ledger_before = con.execute("SELECT count(*) FROM failure_ledger_runs").fetchone()[0]
    con.close()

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
    orig = rs.read_crontab_safely
    rs.read_crontab_safely = lambda: None
    try:
        runner = CliRunner()
        for args in (["status"], ["status", "--last", "2"], ["status", "--run", RUN_A], ["status", "--json"]):
            out = runner.invoke(jobo_main.cli, [*args, "--log-dir", str(log_dir)], env={"JOBO_DB_PATH": str(db)})
            check(f"jobo {' '.join(args)}: ok with the network blocked", out.exit_code == 0, repr(out.exception))
    finally:
        rs.read_crontab_safely = orig
        for o, n, f in saved:
            setattr(o, n, f)
    check("no network call was attempted", calls == [], str(calls))
    check("database file byte-identical afterwards", sha(db) == before[0])
    check("database mtime unchanged", db.stat().st_mtime_ns == before[1])
    check("no journal / new file next to the database", sorted(p.name for p in db.parent.iterdir()) == before_files)
    con = sqlite3.connect(db)
    ledger_after = con.execute("SELECT count(*) FROM failure_ledger_runs").fetchone()[0]
    ledger_entries = con.execute("SELECT count(*) FROM failure_ledger").fetchone()[0]
    con.close()
    check("failure ledger not touched (run-report would have filled it)", ledger_before == ledger_after == 0 and ledger_entries == 0)
    session = rs.open_readonly_session(db)
    try:
        session.execute(text("UPDATE jobs SET company_name = 'x'"))
        session.commit()
        wrote = True
    except OperationalError:
        wrote = False
    session.close()
    session.get_bind().dispose()
    check("the session itself refuses writes", not wrote and sha(db) == before[0])
    check("the log files are not modified either", (log_dir / f"run_{RUN_B}.log").read_text() == log_b())
    src = Path(rs.__file__).read_text()
    check("module imports nothing that can reach the network or run a program",
          not re.search(r"^\s*(?:import|from)\s+(?:urllib\.request|requests|httpx|http\.client|smtplib|socket|subprocess|googleapiclient)\b", src, re.M))
    check("module never calls the ledger writers", not re.search(r"upsert_run|ledger_set|init_db|create_all|\.commit\(|build_report", src))
    # the read-only helper never creates a missing database
    ghost = _root / "ghost" / "jobs.db"
    check("open_readonly_session on a missing file is None, nothing created", rs.open_readonly_session(ghost) is None and not ghost.parent.exists())


def section_watchdog_gone() -> None:
    print("\n== the Telegram watchdog is gone ==")
    check("scripts/run_watchdog.py is deleted", not (REPO / "scripts" / "run_watchdog.py").exists())
    skip_dirs = {".git", ".venv", "personal", "data", "node_modules", "__pycache__", ".privacy", ".ruff_cache", ".pytest_cache"}
    me = Path(__file__).resolve()
    pattern = re.compile(r"telegram|watchdog|api\.telegram|TELEGRAM_", re.I)
    hits: list[str] = []
    for dirpath, dirnames, filenames in os.walk(REPO):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fn in filenames:
            if fn.startswith(".env") and fn != ".env.example":
                continue  # a local secrets file is never read
            p = Path(dirpath) / fn
            if p.resolve() == me or p.stat().st_size > 2_000_000:
                continue
            try:
                body = p.read_text(errors="ignore")
            except OSError:
                continue
            if pattern.search(body):
                hits.append(str(p.relative_to(REPO)))
    check("no file outside personal/ mentions telegram or a watchdog", not hits, ", ".join(hits))
    check("no cron line or wizard step installs anything but daily_pipeline.sh",
          all("daily_pipeline.sh" in line for line in __import__("jobo_setup.wizard", fromlist=["x"]).cron_lines(REPO)))


def main() -> int:
    if "--sample" in sys.argv:
        _root, log_dir, db = fixture()
        print(rs.render(run(log_dir, db)))
        print("\n--- --last 2 ---")
        print(rs.render(run(log_dir, db, last=2, now=datetime(2026, 12, 21, 23, 0)), compact=True))
        cleanup()
        return 0
    try:
        section_latest()
        section_replies()
        section_needs_you()
        section_problems()
        section_missed()
        section_selection()
        section_empty()
        section_cli()
        section_readonly()
        section_watchdog_gone()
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
