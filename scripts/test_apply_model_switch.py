#!/usr/bin/env python3
"""A model that runs out of usage: the apply stage switches models and keeps going.

jobo has no usage thresholds. This drives the real opencode driver and the real apply runner
with the opencode process replaced by recorded/synthetic `--format json` streams (the helpers
of test_opencode_driver.py): no model, browser, network or opencode process.

  1. what counts as a usage limit, and when it resets
  2. a limit before the agent did anything: the job re-runs on the other model; later jobs
     start there; after the reset they start on OpenKodo again. The same in reverse
  3. a limit after the agent acted: never re-run, parked; the stage goes on
  4. both models out: no more jobs started, nothing charged, `jobo apply` exits 6
  5. the application email, the resume repair call, the columns and the block file

Run: uv run python scripts/test_apply_model_switch.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))
os.environ.pop("JOBO_MODEL_BLOCK_SEC", None)

import test_opencode_driver as d  # noqa: E402  (temp state dirs, stub bw, the replaying process)
from click.testing import CliRunner  # noqa: E402
from sqlalchemy import create_engine, inspect, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import db.database as database  # noqa: E402
import main as jobo_main  # noqa: E402
from db.models import Base, JobModel  # noqa: E402
from module3 import llm  # noqa: E402
from module3 import runner as triage_runner  # noqa: E402
from module4 import email_apply, preflight, query, runner, sent_park  # noqa: E402
from module4 import opencode_driver as od  # noqa: E402
from module4.outcome_taxonomy import classify_outcome  # noqa: E402
from policy import model_limits as ml  # noqa: E402

check, PRIMARY, FALLBACK = d.check, d.PRIMARY, d.FALLBACK
STATE = Path(os.environ["JOBO_OPENCODE_STATE_DIR"])
NORMAL = d.fixture("normal")
OK_RUN = {"lines": NORMAL, "result": d.FINISH_OK, "state": d.STATE_OK, "result_at": d.finish_index(NORMAL)}


def error_line(kind: str, message: str = "usage limit reached", **error) -> str:
    return json.dumps({"type": "error", "error": {"type": kind, "message": message, **error}})


def go_limit(seconds: int = 2289) -> list[str]:
    """OpenCode Go's limit as really emitted: the retry-after header inside the body STRING."""
    body = {"type": "error", "status": 429, "code": "GoUsageLimitError",
            "message": "OpenCode Go usage limit reached (5-hour, resets in 39m).",
            "headers": {"retry-after": str(seconds)}}
    return [error_line("provider.go-limit", "OpenCode Go 5 hour usage limit reached.",
                       response={"body": json.dumps(body)})]


def quota_limit(reset: str = "") -> list[str]:
    return [error_line("provider.quota", "You've hit your session limit" + (f" · resets {reset}" if reset else ""),
                       status=429)]


def short_429(message: str = "Concurrency limit reached for this API key", code: str = "concurrency_limit",
              retry_after_ms: int = 1000) -> list[str]:
    """OpenCode's short-429 retry events (provider.rate-limit + provider body + retryAfterMs)."""
    err = {"type": "provider.rate-limit", "message": message, "status": 429,
           "retryAfterMs": retry_after_ms,
           "response": {"body": json.dumps({"error": {"message": message, "type": "rate_limit_error",
                                                         "code": code}})}}
    return [json.dumps({"type": "retry", "error": err})] * 3


def reset_files() -> None:
    for name in (ml.BLOCKED_FILE, ml.EVENTS_FILE):
        (STATE / name).unlink(missing_ok=True)


def time_passes(model: str) -> None:
    """The block's reset time is now in the past (as if it had been waited out)."""
    path = STATE / ml.BLOCKED_FILE
    data = json.loads(path.read_text())
    data["models"][ml.block_key(model)]["until"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    path.write_text(json.dumps(data))


def left(model: str) -> float:
    until = ml.blocked_until(model)
    return (until - datetime.now(timezone.utc)).total_seconds() if until else 0.0


# --- 1 ------------------------------------------------------------------------------


def test_classification_and_reset() -> None:
    print("\n[1] what is a usage limit, and when it resets")
    for kind in ("provider.quota", "provider.go-limit", "provider.free-limit"):
        report = od.RunReport(model=PRIMARY)
        od.apply_event(report, json.loads(error_line(kind, "refused")))  # by its type, whatever it says
        check(f"{kind} is a usage limit", report.limit_hit, report.error_type)
    for kind in ("provider.quota", "provider.go-limit", "provider.free-limit", "provider.auth",
                 "provider.internal", "provider.transport"):
        report = od.RunReport(model=PRIMARY)
        od.apply_event(report, json.loads(error_line(kind, "refused")))
        check(f"{kind} error is unavailable (a limit for the driver)", report.limit_hit, report.error_type)
    report = od.RunReport(model=PRIMARY)
    od.apply_event(report, json.loads(json.dumps({"type": "error", "error": {
        "type": "provider.rate-limit", "message": "Rate limit reached", "retryAfterMs": 300000}})))
    check("a long rate-limit error (retry-after > 60 s) is unavailable", report.limit_hit, report.error_type)
    report = od.RunReport(model=PRIMARY)
    od.apply_event(report, json.loads(json.dumps({"type": "error", "error": {
        "type": "provider.rate-limit", "message": "Concurrency limit reached", "status": 429,
        "retryAfterMs": 1000,
        "response": {"body": json.dumps({"error": {"code": "concurrency_limit"}})}}})))
    check("a short rate-limit error is busy, not a usage limit",
          report.rate_busy and not report.limit_hit, report.error_type)
    for kind in ("provider.unknown", "provider.no-route"):
        report = od.RunReport(model=PRIMARY)
        od.apply_event(report, json.loads(error_line(kind, "something broke")))
        check(f"a {kind} error is not a limit", not report.limit_hit)
    report = od.RunReport(model=PRIMARY)
    ev = {"type": "retry", "error": {"type": "provider.rate-limit", "message": "Rate limit reached",
                                     "retryAfterMs": 300000}}
    for _ in range(3):
        od.apply_event(report, ev)
    check("three long rate-limit retries are unavailable with the reset time (never waited out)",
          report.limit_hit and report.limit_until is not None and report.error_type == "provider.rate-limit",
          report.error_type)
    report = od.RunReport(model=PRIMARY)
    od.apply_event(report, ev)
    check("one long rate-limit retry is a limit at once (OpenCode would wait the long retry-after)",
          report.limit_hit, report.error_type)
    report = od.RunReport(model=PRIMARY)
    ev_short = {"type": "retry", "error": {"type": "provider.rate-limit", "message": "Concurrency limit reached",
                                           "status": 429, "retryAfterMs": 1000,
                                           "response": {"body": json.dumps({"error": {"code": "concurrency_limit"}})}}}
    for _ in range(3):
        od.apply_event(report, ev_short)
    check("three short 429 retries are busy (not a usage limit, no block)",
          report.rate_busy and not report.limit_hit and report.rate_busy_retry_after == 1.0,
          f"{report.rate_busy} {report.limit_reason}")
    report = od.RunReport(model=PRIMARY)
    ev2 = {"type": "retry", "error": {"type": "provider.rate-limit",
                                      "message": "You've hit your weekly limit · resets 5pm"}}
    for _ in range(3):
        od.apply_event(report, ev2)
    check("a persistent retry that says the account is out IS a limit (opencode would retry forever)",
          report.limit_hit and report.limit_until is not None, report.limit_reason)

    now = datetime(2026, 12, 22, 6, 0, tzinfo=timezone.utc)  # 11:30 in Asia/Kolkata
    ist = ZoneInfo("Asia/Kolkata")

    def at(error=None, message=""):
        return ml.reset_from_error(error, now) if error is not None else ml.parse_reset_text(message, now)

    body = json.dumps({"headers": {"retry-after": "2289"}, "message": "resets in 1m"})
    check("retry-after in the body string wins", at({"response": {"body": body}}) == now + timedelta(seconds=2289))
    check("retry-after among the response headers", at({"response": {"headers": {"Retry-After": "60"}}})
          == now + timedelta(seconds=60))
    check("retryAfterMs", at({"retryAfterMs": 41000}) == now + timedelta(seconds=41))
    check("\"resets in 39m\" in the body's message",
          at({"response": {"body": json.dumps({"message": "limit (5-hour, resets in 39m)."})}}) == now + timedelta(minutes=39))
    check("\"resets in 2h 5m\"", at(message="resets in 2h 5m") == now + timedelta(hours=2, minutes=5))
    check("\"resets 3:20am (Asia/Kolkata)\" is the next 3:20 there",
          at(message="You've hit your session limit · resets 3:20am (Asia/Kolkata)")
          == datetime(2026, 12, 23, 3, 20, tzinfo=ist))
    check("\"resets 5pm (Asia/Kolkata)\" is today", at(message="resets 5pm (Asia/Kolkata)")
          == datetime(2026, 12, 22, 17, 0, tzinfo=ist))
    check("\"resets Dec 24, 5pm (Asia/Kolkata)\"", at(message="resets Dec 24, 5pm (Asia/Kolkata)")
          == datetime(2026, 12, 24, 17, 0, tzinfo=ist))
    check("a wall time that only just passed is due now, not in 24 hours",
          at(message="resets 11:28am (Asia/Kolkata)") == now + timedelta(seconds=ml.MIN_BLOCK_SEC))
    for words in ("You've reached your Sonnet limit · resets 5pm", "You've hit your monthly spend limit",
                  "You've reached your Fable limit for this week", "You've hit your org's monthly spend limit",
                  "You've hit your org\u2019s monthly usage limit", "You've hit your channel's monthly spend limit"):
        check(f"a subscription limit: {words[:45]}", ml.find_usage_limit(words) is not None
              and ml.is_limit_notice(words))
    check("\"reached your limit of applications\" on a site is not the subscription",
          ml.find_usage_limit("You have reached your limit of 3 applications") is None)

    for garbage in ({}, {"retryAfterMs": "soon"}, {"retryAfterMs": -5}, {"response": {"body": "<html>"}},
                    {"message": "resets whenever"}, {"message": "resets 99pm"}):
        check(f"unreadable reset {json.dumps(garbage)[:45]} -> none", at(garbage) is None, str(at(garbage)))

    reset_files()
    with patch.dict(os.environ, {"JOBO_MODEL_BLOCK_SEC": "500"}):
        ml.record_limit(PRIMARY, "no reset named", stage="apply", until=None)
    check("no reset time -> the configured cool-down", 490 < left(PRIMARY) <= 501, str(left(PRIMARY)))
    ml.record_limit(PRIMARY, "again, from a call already running", stage="triage")
    check("a second report of the same outage adds no second switch event", len(ml.read_events()) == 1,
          str(ml.read_events()))
    reset_files()
    ml.record_limit(PRIMARY, "weekly limit", stage="apply", until=datetime.now(timezone.utc) + timedelta(hours=30))
    ml.record_limit(PRIMARY, "a second report that names no reset", stage="triage", until=None)
    check("a cool-down never shortens a block known to run longer", left(PRIMARY) > 29 * 3600, str(left(PRIMARY)))
    reset_files()


# --- 2 ------------------------------------------------------------------------------


def test_switch_and_switch_back() -> None:
    print("\n[2] a limit before anything was done: the other model, and back after the reset")
    reset_files()
    spawner = d.Spawner({"lines": quota_limit("3:20am (Asia/Kolkata)"), "state": d.NO_ACTIONS}, OK_RUN)
    out = d.run_job(spawner, job_id=89001)
    check("the same job re-runs on DeepSeek at once", spawner.models == [PRIMARY, FALLBACK], str(spawner.models))
    check("... and its verdict is the job's", out.status == "submitted" and out.model == FALLBACK
          and not out.usage_limit and not out.may_have_been_sent, str(out))
    wall = ml.blocked_until(PRIMARY).astimezone(ZoneInfo("Asia/Kolkata"))
    check("OpenKodo is blocked until the reset time its message named", (wall.hour, wall.minute) == (3, 20), str(wall))
    check("the run cut off by the limit is killed, not waited for", spawner.procs[0].killed)
    spawner = d.Spawner(OK_RUN)
    d.run_job(spawner, job_id=89002)
    check("later jobs start directly on DeepSeek", spawner.models == [FALLBACK], str(spawner.models))
    time_passes(PRIMARY)
    spawner = d.Spawner(OK_RUN)
    out = d.run_job(spawner, job_id=89003)
    check("after the reset time the next job is back on OpenKodo by itself",
          spawner.models == [PRIMARY] and out.model == PRIMARY, str(spawner.models))

    # the reverse: a job on DeepSeek hits DeepSeek's limit after OpenKodo's block has expired
    reset_files()
    ml.record_limit(PRIMARY, "session limit", stage="triage")

    class PrimaryComesBack(d.Spawner):
        def make(self, env, script):
            if not self.procs:
                time_passes(PRIMARY)
            return super().make(env, script)

    spawner = PrimaryComesBack({"lines": go_limit(), "state": d.NO_ACTIONS}, OK_RUN)
    out = d.run_job(spawner, job_id=89004)
    check("DeepSeek's own limit switches back to OpenKodo the same way",
          spawner.models == [FALLBACK, PRIMARY] and out.status == "submitted" and out.model == PRIMARY,
          f"{spawner.models} {out.detail}")
    check("... and DeepSeek is blocked until its retry-after", 2200 < left(FALLBACK) <= 2290, str(left(FALLBACK)))

    reset_files()
    spawner = d.Spawner({"lines": [json.dumps({"type": "step_start"}), json.dumps(
        {"type": "text", "part": {"text": "You've hit your session limit · resets 3:20am (Asia/Kolkata)"}})],
        "state": d.NO_ACTIONS}, OK_RUN)
    d.run_job(spawner, job_id=89005)
    check("a limit that arrives as the whole answer (no error event) switches too",
          spawner.models == [PRIMARY, FALLBACK] and ml.blocked_until(PRIMARY) is not None, str(spawner.models))
    reset_files()
    spawner = d.Spawner({"lines": [json.dumps({"type": "text", "part": {
        "text": "The form says: application usage limit reached for this employer."}})], "state": d.NO_ACTIONS})
    out = d.run_job(spawner, job_id=89006)
    check("an answer that only quotes such words is not a limit",
          spawner.models == [PRIMARY] and ml.blocked_until(PRIMARY) is None and not out.usage_limit, out.detail)
    reset_files()
    blocker = {"reason": "Bitwarden is locked", "host": "x.example"}
    spawner = d.Spawner({"lines": quota_limit(), "state": {**d.NO_ACTIONS, "bitwarden_blocker": blocker}},
                        {"lines": go_limit(), "state": {**d.NO_ACTIONS, "bitwarden_blocker": blocker}})
    out = d.run_job(spawner, job_id=89007)
    check("a run cut off by a limit stays \"the limit\", not a needs-you password park",
          out.usage_limit and "needs an account password" not in out.detail, out.detail)
    reset_files()


# --- 3 and 4: through the apply runner ------------------------------------------------


def make_session(tag: str, jobs: int):
    pdf = d.TMP / "switch.pdf"
    pdf.write_bytes(b"%PDF-fake resume")
    engine = create_engine(f"sqlite:///{d.TMP / f'{tag}.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    for i in range(1, jobs + 1):
        session.add(JobModel(
            id=i, company_name=f"Co{i}", job_title="SWE", job_url=f"https://www.linkedin.com/jobs/view/{i}/",
            applied=False, referred_json="[]", metadata_json="{}", module2_attempted=True,
            module2_enriched_at=datetime.now(), should_apply=True, module3_fit_score=5 if i == 1 else 4,
            module3_cover_pdf_path=str(pdf), module4_attempts=0,
            module4_outcome=classify_outcome(applied=False, last_status=None)))
    session.commit()
    return session


def apply_stage(session, spawner):
    """The real runner and the real driver; only the browser, the opencode process and the
    pacing are replaced."""
    with ExitStack() as st:
        st.enter_context(patch.dict(os.environ, {"JOBO_OPENCODE_BIN": sys.executable}))
        st.enter_context(patch.object(od, "spawn", spawner))
        st.enter_context(patch.object(od, "preflight_problem", return_value=None))
        st.enter_context(patch.object(runner, "_warn_if_vault_unusable"))
        st.enter_context(patch.object(d.agent_driver, "_dump_debug_transcript"))
        st.enter_context(patch.object(d.agent_driver, "_check_resume_rule", lambda outcome, job_id: outcome))
        st.enter_context(patch.object(runner.browser_session, "ensure_browser_running", return_value="http://127.0.0.1:1"))
        st.enter_context(patch.object(runner.browser_session, "ensure_healthy", return_value="http://127.0.0.1:1"))
        st.enter_context(patch.object(runner.browser_session, "close_extra_tabs"))
        st.enter_context(patch.object(runner.browser_session, "forget_tabs"))
        st.enter_context(patch.object(runner.linkedin_session, "check_session",
                                      return_value=runner.linkedin_session.SessionState("signed_in", "ok")))
        st.enter_context(patch.object(runner.google_forms, "page_urls", return_value=[]))
        st.enter_context(patch.object(runner.preflight, "check_job_open",
                                      return_value=preflight.PreflightResult(closed=False, reason="open", checked=True)))
        st.enter_context(patch.object(runner.circuit_breaker, "is_tripped", return_value=None))
        st.enter_context(patch.object(runner.circuit_breaker, "record_failure"))
        st.enter_context(patch.object(runner.submission_audit, "write_audit_record"))
        st.enter_context(patch.object(runner.constants, "apply_delay_seconds", return_value=0))
        st.enter_context(patch.object(runner.constants, "delay_jitter_seconds", return_value=0))
        st.enter_context(patch.object(runner.constants, "max_jobs_per_run", return_value=0))
        return runner.run_module4(session)


def test_acted_then_limit() -> None:
    print("\n[3] a limit after the agent acted: never re-run, parked, the stage goes on")
    for n, (model_lines, started, other) in enumerate(((quota_limit(), PRIMARY, FALLBACK),
                                                       (go_limit(), FALLBACK, PRIMARY))):
        what = ml.short_name(started)
        reset_files()

        class Spawner(d.Spawner):
            def make(self, env, script):
                # the job starts on DeepSeek because OpenKodo is out; OpenKodo is back while it runs
                if started == FALLBACK and not self.procs:
                    time_passes(PRIMARY)
                return super().make(env, script)

        if started == FALLBACK:
            ml.record_limit(PRIMARY, "session limit", stage="apply")
        session = make_session(f"acted{n}", 2)
        spawner = Spawner({"lines": model_lines, "state": d.acted(click_button=1)}, OK_RUN)
        result = apply_stage(session, spawner)
        first, second = session.get(JobModel, 1), session.get(JobModel, 2)
        check(f"{what}: one run for the job that acted, the next job runs on the other model",
              spawner.models == [started, other], str(spawner.models))
        check(f"{what}: it is parked as may_have_been_sent, uncharged, not applied",
              sent_park.is_parked(first.module4_last_status) and not first.module4_attempts and not first.applied
              and result.sent_parked == 1, str(first.module4_last_status))
        check(f"{what}: the other job was applied and its model recorded",
              second.applied and second.module4_model == other, str(second.module4_model))
        check(f"{what}: the parked job records the model that acted", first.module4_model == started)
        check(f"{what}: run counts per model, a healthy run",
              result.model_counts == {PRIMARY: 1, FALLBACK: 1} and not result.infra_failures
              and runner.health_verdict(result).healthy and not result.models_out,
              f"{result.model_counts} {runner.health_verdict(result)}")
        check(f"{what}: a later run does not queue it again (no double submission)",
              1 not in [j.id for j in query.list_jobs_to_apply(session)])
        session.close()
    reset_files()

    # the park is committed before anything else is written about the job
    session = make_session("crash", 1)
    with patch.object(runner.persist, "record_model", side_effect=RuntimeError("database is locked")):
        try:
            apply_stage(session, d.Spawner({"lines": quota_limit(), "state": d.acted(click_button=1)}))
        except RuntimeError:
            pass
    session.rollback()
    check("a crash right after the agent run still leaves the acted job parked",
          sent_park.is_parked(session.get(JobModel, 1).module4_last_status),
          str(session.get(JobModel, 1).module4_last_status))
    session.close()
    reset_files()


def test_both_out() -> None:
    print("\n[4] both models out: stop starting jobs, leave them queued, charge nothing")
    reset_files()
    session = make_session("out", 3)
    spawner = d.Spawner({"lines": quota_limit(), "state": d.NO_ACTIONS}, {"lines": go_limit(), "state": d.NO_ACTIONS})
    result = apply_stage(session, spawner)
    check("both were tried on the first job, no other job got an agent", spawner.models == [PRIMARY, FALLBACK],
          str(spawner.models))
    jobs = [session.get(JobModel, i) for i in (1, 2, 3)]
    check("nothing is charged, parked, applied or recorded as run",
          all(not j.module4_attempts and not j.module4_last_status and not j.applied and not j.module4_model
              for j in jobs), str([(j.module4_attempts, j.module4_last_status, j.module4_model) for j in jobs]))
    check("all three are still queued", sorted(j.id for j in query.list_jobs_to_apply(session)) == [1, 2, 3])
    check("the result says who is back when",
          result.models_out.startswith("Both models are out of usage (OpenKodo until ")
          and "DeepSeek until " in result.models_out and result.attempted == 0 and not result.model_counts,
          f"{result.models_out} attempted={result.attempted}")
    check("... and is not an unhealthy run", runner.health_verdict(result).healthy and not result.infra_failures)

    spawner = d.Spawner(OK_RUN)
    again = apply_stage(session, spawner)
    check("the next run while both are out starts no agent at all", not spawner.models and bool(again.models_out),
          str(spawner.models))
    time_passes(PRIMARY)
    spawner = d.Spawner(OK_RUN, OK_RUN, OK_RUN)
    again = apply_stage(session, spawner)
    check("once OpenKodo is back every queued job runs on it", spawner.models == [PRIMARY] * 3 and again.submitted == 3,
          f"{spawner.models} {again.submitted}")
    session.close()

    from module4 import parallel  # the coordinator starts no worker (and no browser) when both are out

    reset_files()
    ml.record_limit(PRIMARY, "a", stage="apply")
    ml.record_limit(FALLBACK, "b", stage="apply")
    session = make_session("par", 2)
    with patch.object(od, "preflight_problem", return_value=None), \
            patch.object(parallel, "_spawn", side_effect=AssertionError("no worker may start"), create=True), \
            patch.object(parallel.subprocess, "Popen", side_effect=AssertionError("no worker may start")):
        result = parallel.run_parallel(session, form_workers=2)
    check("parallel: no worker starts, the jobs stay queued", bool(result.models_out) and result.attempted == 0,
          str(result.details))
    session.close()

    with patch.object(jobo_main, "init_db"), patch.object(jobo_main, "get_session", return_value=None), \
            patch("policy.personal.require_real"), patch.object(jobo_main, "run_module4", return_value=result), \
            patch.object(jobo_main.logging, "basicConfig"):  # not onto CliRunner's soon-closed stream
        out = CliRunner().invoke(jobo_main.cli, ["apply", "--form-workers", "0"])
    check("`jobo apply` says so and exits 6 (not a failure code)",
          out.exit_code == triage_runner.MODELS_OUT_EXIT == 6 and "MODELS OUT OF USAGE" in out.output,
          f"{out.exit_code} {out.output[-300:]}")
    reset_files()


# --- 4b: every unavailable answer type switches to the backup, never after an action ------


def test_unavailable_types_switch() -> None:
    print("\n[4b] 401/403/402/429/500/transport answers: switch to the backup, never after an action")
    kinds = (
        ("401 auth", [error_line("provider.auth", "invalid key", status=401)]),
        ("403 auth", [error_line("provider.auth", "forbidden", status=403)]),
        ("402 quota", [error_line("provider.quota", "payment required", status=402)]),
        ("429 rate-limit (long)", [json.dumps({"type": "retry", "error": {"type": "provider.rate-limit",
                                                                   "message": "slow down", "retryAfterMs": 300000}})] * 3),
        ("500 internal", [json.dumps({"type": "retry", "error": {"type": "provider.internal",
                                                                 "message": "server error", "retryAfterMs": 10000}})] * 3),
        ("connection refused", [json.dumps({"type": "retry", "error": {"type": "provider.transport",
                                                                      "message": "connection refused"}})] * 3),
    )
    for i, (label, lines) in enumerate(kinds):
        reset_files()
        spawner = d.Spawner({"lines": lines, "state": d.NO_ACTIONS}, OK_RUN)
        out = d.run_job(spawner, job_id=89100 + i)
        check(f"{label}: nothing done -> re-runs on the backup, submitted, not charged as a failure",
              spawner.models == [PRIMARY, FALLBACK] and out.status == "submitted" and out.model == FALLBACK
              and not out.usage_limit and not out.may_have_been_sent, str(spawner.models))
        check(f"{label}: primary base key blocked in the shared file",
              ml.blocked_until(ml.block_key(PRIMARY)) is not None)
        reset_files()
        spawner = d.Spawner({"lines": lines, "state": d.acted(click_button=1)})
        out = d.run_job(spawner, job_id=89200 + i)
        check(f"{label}: after an action -> never re-run, parked may_have_been_sent, uncharged",
              spawner.models == [PRIMARY] and out.may_have_been_sent and out.usage_limit
              and "may already have been sent" in out.detail, out.detail[:100])
        reset_files()


# --- 4c: a missing OpenKodo key is "primary unavailable": switch to the backup, uncharged ---


def test_missing_key_switches() -> None:
    print("\n[4c] missing OpenKodo key: the job re-runs on the backup without starting OpenCode")
    from policy import openkodo

    reset_files()
    old = os.environ.get("JOBO_OPENKODO_ENV_FILE")
    os.environ["JOBO_OPENKODO_ENV_FILE"] = str(d.TMP / "missing-openkodo.env")
    openkodo.reset_cache()
    try:
        spawner = d.Spawner(OK_RUN)  # the primary never starts opencode: only the backup spawns
        out = d.run_job(spawner, job_id=89300)
    finally:
        if old is None:
            os.environ.pop("JOBO_OPENKODO_ENV_FILE", None)
        else:
            os.environ["JOBO_OPENKODO_ENV_FILE"] = old
        openkodo.reset_cache()
    check("missing key: OpenCode never started for the primary, the backup answered",
          spawner.models == [FALLBACK] and out.status == "submitted" and out.model == FALLBACK
          and not out.may_have_been_sent and not out.usage_limit, str(spawner.models))
    check("missing key: primary base key blocked, block reason names no key value",
          ml.blocked_until(ml.block_key(PRIMARY)) is not None
          and "OPENKODO_API_KEY" in (STATE / ml.BLOCKED_FILE).read_text())
    reset_files()


# --- 5 ------------------------------------------------------------------------------


def test_other_model_calls() -> None:
    print("\n[5] the application email, a missing cover letter, columns, block file")
    reset_files()
    job = SimpleNamespace(id=7, company_name="Acme", job_title="SWE", location="", job_url="https://x.example/1",
                          metadata_json="{}", module3_fit_reasoning="",
                          module3_cover_pdf_path=None)
    draft = email_apply.EmailDraft(subject="Application", body=f"Hello.\n{d.personal.full_name()}")
    ml.record_limit(PRIMARY, "session limit", stage="apply")
    with patch.object(llm.opencode_triage, "generate_structured", return_value=draft) as fallback:
        got = email_apply.compose(job, email_apply.parse_mailto("mailto:jobs@example.org"))
    check("the application email is written by DeepSeek while OpenKodo is out",
          got.subject == "Application" and fallback.call_args.kwargs["model"] == FALLBACK)

    session = make_session("email", 1)
    row = session.get(JobModel, 1)
    result = runner.Module4Result(attempted=1)
    outcome = d.agent_driver.ApplyOutcome("email_apply", "apply by email", email_mailto="mailto:jobs@example.org")
    with patch.object(email_apply, "apply_by_email", side_effect=llm.ModelsOutOfUsage("Both models are out")):
        runner._apply_by_email(session, row, outcome, result, "https://x.example")
    check("no model to write the email: nothing sent, nothing charged, still queued",
          not row.module4_attempts and not row.applied and result.attempted == 0 and result.failed == 0,
          f"{row.module4_attempts} {result}")
    session.close()

    # triage stopped with both models out after scoring: no cover letter yet, which is not the job's fault
    reset_files()
    session = make_session("noletter", 2)
    session.get(JobModel, 1).module3_cover_pdf_path = None
    session.commit()
    check("a job with no cover letter yet goes last, so it takes no slot of a capped run",
          [j.id for j in query.list_jobs_to_apply(session, limit=1)] == [2])
    spawner = d.Spawner()
    session.get(JobModel, 2).should_apply = False
    session.commit()
    for _ in range(3):
        apply_stage(session, spawner)
    never = session.get(JobModel, 1)
    check("a job whose cover letter triage never wrote stays queued, uncharged, with no agent run",
          not never.module4_attempts and not never.module4_last_status and never.should_apply and not spawner.procs,
          f"{never.module4_attempts} {never.module4_last_status} {never.should_apply}")
    session.close()

    engine = create_engine(f"sqlite:///{d.TMP / 'old.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE jobs (id INTEGER PRIMARY KEY)"))
    with patch.object(database, "engine", engine):
        for _ in range(2):
            database._ensure_jobs_module3_columns()
            database._ensure_jobs_module4_columns()
    columns = {c["name"] for c in inspect(engine).get_columns("jobs")}
    check("an old database gets module3_model and module4_model, and migrating twice is fine",
          {"module3_model", "module4_model"} <= columns, str(columns))

    # two writers at once (parallel apply lanes, triage threads): no block is ever lost
    reset_files()
    lost: list[str] = []

    def hammer(model: str) -> None:
        for _ in range(150):
            ml.block_model(model, "x", seconds=600)
            other = [m for m in ("m1", "m2", "m3", "m4") if m != model]
            seen = ml._read_blocked()
            if model not in seen:
                lost.append(model)
            del other

    for name in ("m1", "m2", "m3", "m4"):
        ml.block_model(name, "x", seconds=600)
    threads = [threading.Thread(target=hammer, args=(m,)) for m in ("m1", "m2", "m3", "m4")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("concurrent writers lose no block", not lost and set(ml._read_blocked()) == {"m1", "m2", "m3", "m4"},
          f"{len(lost)} lost, {sorted(ml._read_blocked())}")
    check("no temp file is left behind", not list(STATE.glob("*.tmp")))
    reset_files()


def test_short_429_busy() -> None:
    print("\n[4d] short 429 (concurrency_limit / short retry-after): wait and retry, never a usage block")
    reset_files()
    busy = short_429()
    sleeps: list[float] = []
    with patch("module4.opencode_driver.time.sleep", side_effect=lambda s: sleeps.append(s)):
        spawner = d.Spawner({"lines": busy, "state": d.NO_ACTIONS}, OK_RUN)
        out = d.run_job(spawner, job_id=89400)
    check("short 429 once: the same model is retried after a short wait and succeeds, nothing blocked",
          spawner.models == [PRIMARY, PRIMARY] and out.status == "submitted" and out.model == PRIMARY
          and len(sleeps) == 1 and 1.0 <= sleeps[0] <= 10.0
          and ml.blocked_until(ml.block_key(PRIMARY)) is None,
          f"{spawner.models} {out.status} sleeps={sleeps}")

    reset_files()
    sleeps.clear()
    with patch("module4.opencode_driver.time.sleep", side_effect=lambda s: sleeps.append(s)):
        spawner = d.Spawner(*[{"lines": busy, "state": d.NO_ACTIONS} for _ in range(11)], OK_RUN)
        out = d.run_job(spawner, job_id=89401)
    check("persistent short 429: 11 tries on the primary with patient growing waits (minutes), then the backup for this job, nothing blocked",
          spawner.models == [PRIMARY] * 11 + [FALLBACK] and out.status == "submitted" and out.model == FALLBACK
          and len(sleeps) == 10 and all(a < b for a, b in zip(sleeps[:4], sleeps[1:5]))
          and sum(sleeps) >= 180 and max(sleeps) <= 31
          and ml.blocked_until(ml.block_key(PRIMARY)) is None
          and ml.blocked_until(ml.block_key(FALLBACK)) is None,
          f"{spawner.models} sleeps={sleeps}")

    reset_files()
    sleeps.clear()
    with patch("module4.opencode_driver.time.sleep", side_effect=lambda s: sleeps.append(s)):
        spawner = d.Spawner({"lines": busy, "state": d.acted(click_button=1)})
        out = d.run_job(spawner, job_id=89402)
    check("short 429 after an action: never re-run, parked may_have_been_sent, uncharged, nothing blocked",
          spawner.models == [PRIMARY] and out.may_have_been_sent and out.usage_limit
          and "busy" in out.detail.lower() and "may already have been sent" in out.detail
          and ml.blocked_until(ml.block_key(PRIMARY)) is None, out.detail[:120])

    reset_files()
    sleeps.clear()
    with patch("module4.opencode_driver.time.sleep", side_effect=lambda s: sleeps.append(s)):
        spawner = d.Spawner(*[{"lines": busy, "state": d.NO_ACTIONS} for _ in range(22)])
        out = d.run_job(spawner, job_id=89403)
    check("both models busy on short 429: stuck, uncharged, nothing blocked",
          spawner.models == [PRIMARY] * 11 + [FALLBACK] * 11 and out.status == "stuck"
          and out.usage_limit and not out.may_have_been_sent
          and len(sleeps) == 20 and sum(sleeps) >= 360
          and ml.blocked_until(ml.block_key(PRIMARY)) is None
          and ml.blocked_until(ml.block_key(FALLBACK)) is None,
          f"{spawner.models} {out.status} {out.detail[:80]}")
    reset_files()


def main() -> int:
    try:
        for fn in (test_classification_and_reset, test_switch_and_switch_back, test_acted_then_limit, test_both_out,
                   test_unavailable_types_switch, test_missing_key_switches, test_other_model_calls,
                   test_short_429_busy):
            fn()
    finally:
        d.agent_driver._JOB = d.agent_driver._JobContext()
        d.shutil.rmtree(d.TMP, ignore_errors=True)
        d.bw_test_support.cleanup()
    print("\n" + d.summary_line())
    return 1 if d.FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
