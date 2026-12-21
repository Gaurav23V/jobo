#!/usr/bin/env python3
"""The apply stage does not start when the apply agent cannot run, and nobody is charged.

OpenCode is the only apply runner. Before any browser or agent work, `apply_preflight`
(module4/runner.py) asks `opencode_driver.preflight_problem()`: the runner setting, the opencode
binary, the sign-in for the model's provider, the model being offered. A problem means:

  [1] run_module4: no browser, no agent, nothing attempted, the reason on the result and an
      `ABORTED:` line, health FAILED, every job keeps its attempts
  [2] a parallel worker raises the run's stop flag and claims nothing
  [3] run_parallel refuses before it creates a queue or starts a worker
  [4] `jobo apply` with JOBO_APPLY_RUNNER=hermes is a usage error (exit 2) before any work
  [5] a healthy opencode (stubbed: no process is started) passes, and the job is applied
  [6] --dry-run skips the preflight like it skips the agent (nothing to charge there)

No real opencode, no browser, no network, no model.

Run: PYTHON_DOTENV_DISABLED=1 JOBO_PERSONAL_DIR=personal.example uv run python scripts/test_apply_preflight.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from datetime import datetime  # noqa: E402

from click.testing import CliRunner  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from db.models import Base, JobModel  # noqa: E402
from module4.outcome_taxonomy import classify_outcome  # noqa: E402
from module4 import agent_driver, apply_queue, browser_session, budget_guard, opencode_driver as od, parallel, runner  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="jobo-apply-preflight-"))
results: list[tuple[str, bool]] = []
PRIMARY = od.DEFAULT_MODEL


def check(label: str, ok: bool, note: str = "") -> None:
    results.append((label, bool(ok)))
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  [{note}]" if note and not ok else ""))


@contextmanager
def env(**kv):
    merged = {"JOBO_APPLY_RUNNER": "", "JOBO_APPLY_MODEL": "", "JOBO_APPLY_FALLBACK_MODEL": "", **kv}
    with patch.dict(os.environ, merged):
        yield


def make_db(tag: str, n: int):
    engine = create_engine(f"sqlite:///{TMP / f'jobs_{tag}.db'}", connect_args={"timeout": 30})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    resume = TMP / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 stub")
    with Session() as s:
        for i in range(1, n + 1):
            s.add(JobModel(
                id=i, company_name=f"Employer {i}", job_title="Engineer",
                job_url=f"https://www.linkedin.com/jobs/view/{i}/", should_apply=True, applied=False,
                module3_fit_score=4, module3_resume_pdf_path=str(resume), module3_cover_pdf_path=str(resume),
                module4_attempts=0, module4_last_status=None, referred_json="[]", metadata_json="{}",
                module2_attempted=True, module2_enriched_at=datetime.now(),
                module4_outcome=classify_outcome(applied=False, last_status=None),
            ))
        s.commit()
    return Session


def _boom(*a, **k):
    raise AssertionError("must not be reached when the apply agent cannot run")


def stub_binary() -> str:
    path = TMP / "bin" / "opencode"
    path.parent.mkdir(exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return str(path)


def healthy_cli(binary, *args):
    """What a signed-in opencode answers, without starting a process."""
    if args[:2] == ("auth", "list"):
        return 0, '[{"id": "claude-agent", "name": "Claude Agent", "connections": [{"type": "credential"}]},' \
                  ' {"id": "opencode", "name": "OpenCode", "connections": [{"type": "oauth"}]}]'
    if args[:1] == ("models",):
        return 0, f"{PRIMARY}\n{od.DEFAULT_FALLBACK_MODEL}\n"
    return 2, ""


BROKEN = {
    "binary missing": {"JOBO_OPENCODE_BIN": "/nonexistent/opencode"},
    "a removed runner (hermes)": {"JOBO_APPLY_RUNNER": "hermes", "JOBO_OPENCODE_BIN": ""},
}


def t1_runner_refuses() -> None:
    print("[1] run_module4 refuses to start")
    budget = lambda: budget_guard.decide(None, 1.0)  # noqa: E731
    for label, kv in BROKEN.items():
        Session = make_db("single_" + label[:6].replace(" ", ""), 3)
        with env(**kv), patch.object(browser_session, "ensure_browser_running", side_effect=_boom), \
                patch.object(od, "run_apply_agent", side_effect=_boom), Session() as s:
            try:
                result = runner.run_module4(s, budget_check=budget)
                raised = ""
            except AssertionError as e:
                result, raised = None, str(e)
        check(f"{label}: no browser and no agent", not raised, raised)
        if result is None:
            continue
        check(f"{label}: nothing attempted or submitted", result.attempted == 0 and result.submitted == 0)
        check(f"{label}: reason recorded and an ABORTED line",
              bool(result.apply_unusable) and any(d.startswith("ABORTED") for d in result.details), result.apply_unusable)
        check(f"{label}: says nobody was charged", "no job was charged" in result.apply_unusable)
        v = runner.health_verdict(result)
        check(f"{label}: health FAILED with the reason", v.label == "FAILED" and not v.healthy
              and any(result.apply_unusable[:40] in r for r in v.reasons), str(v))
        with Session() as s:
            rows = list(s.query(JobModel))
        check(f"{label}: no job charged an attempt",
              all((j.module4_attempts or 0) == 0 and not j.module4_last_status for j in rows))

    kv = BROKEN["binary missing"]
    check("the hermes message names the last Hermes commit",
          "df19a5c" in (_preflight_text(BROKEN["a removed runner (hermes)"]) or ""))
    check("a missing binary says how to install and sign in",
          "opencode auth login" in (_preflight_text(kv) or ""))


def _preflight_text(kv) -> str:
    with env(**kv):
        r = runner.Module4Result()
        runner.apply_preflight(r)
        return r.apply_unusable


def t2_worker_stops_the_run() -> None:
    print("[2] a parallel worker raises the stop flag and claims nothing")
    Session = make_db("worker", 3)
    budget = lambda: budget_guard.decide(None, 1.0)  # noqa: E731
    q = apply_queue.ApplyQueue("preflight_worker", path=TMP / "queue.sqlite")
    q.create_run([(1, "Employer 1")])
    w = parallel.Worker("li", parallel.ROLE_LINKEDIN, q, form_workers=1, poll_sec=0.01)
    q.register_worker("li", w.role, None, None)
    with env(**BROKEN["binary missing"]), \
            patch.object(browser_session, "ensure_browser_running", side_effect=_boom), Session() as s:
        runner.run_module4(s, worker=w, budget_check=budget)
    check("worker raised the run's stop flag", bool(q.stop_reason()), str(q.stop_reason()))
    check("worker claimed nothing", all(r["state"] == "pending" for r in q.rows()), str(q.counts()))


def t3_parallel_refuses() -> None:
    print("[3] run_parallel refuses before starting workers")
    Session = make_db("parallel", 3)
    with env(**BROKEN["binary missing"]), \
            patch.object(parallel.subprocess, "Popen", side_effect=_boom), \
            patch.object(parallel.apply_queue.ApplyQueue, "create_run", side_effect=_boom), Session() as s:
        try:
            result = parallel.run_parallel(s, form_workers=3, budget_check=lambda: budget_guard.decide(None, 1.0))
            raised = ""
        except AssertionError as e:
            result, raised = None, str(e)
    check("no queue and no worker process", not raised, raised)
    check("reason recorded", result is not None and "opencode binary was not found" in result.apply_unusable)


def t4_cli_refuses() -> None:
    print("[4] `jobo apply` with a removed runner is a usage error before any work")
    import main

    with env(JOBO_APPLY_RUNNER="hermes"), \
            patch.object(main, "init_db", side_effect=_boom), patch.object(main, "run_module4", side_effect=_boom), \
            patch("policy.personal.require_real", return_value=None):
        res = CliRunner().invoke(main.cli, ["apply", "--limit", "1"])
    out = res.output
    check("exit code 2 (usage error)", res.exit_code == 2, f"{res.exit_code} {out[-200:]}")
    check("the message names JOBO_APPLY_RUNNER, the last Hermes commit and the fix",
          "JOBO_APPLY_RUNNER" in out and "df19a5c" in out and "Unset JOBO_APPLY_RUNNER" in out, out[-300:])
    check("no AssertionError from init_db/run_module4: nothing ran", not isinstance(res.exception, AssertionError))


def t5_healthy_passes() -> None:
    print("[5] a healthy opencode starts the stage and the job is applied")
    Session = make_db("healthy", 1)
    seen = []

    def fake_agent(**kw):
        seen.append(kw["job_id"])
        return agent_driver.ApplyOutcome("closed", "posting closed", model="m")

    from module4 import preflight

    with ExitStack() as st:
        st.enter_context(env(JOBO_OPENCODE_BIN=stub_binary()))
        st.enter_context(patch.object(od, "_cli", side_effect=healthy_cli))
        st.enter_context(patch.object(runner.browser_session, "ensure_browser_running", return_value="http://cdp"))
        st.enter_context(patch.object(runner.browser_session, "ensure_healthy", return_value="http://cdp"))
        st.enter_context(patch.object(runner.browser_session, "close_extra_tabs"))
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
        st.enter_context(patch.object(od, "run_apply_agent", side_effect=fake_agent))
        s = st.enter_context(Session())
        r0 = runner.Module4Result()
        check("apply_preflight: True, nothing recorded", runner.apply_preflight(r0) is True
              and not r0.apply_unusable and not r0.details)
        result = runner.run_module4(s, budget_check=lambda: budget_guard.decide(None, 1.0))
    check("the stage ran the job", seen == [1] and result.attempted == 1 and not result.apply_unusable, str(result.details))
    check("health does not say the agent was unusable", all("did not start" not in r for r in runner.health_verdict(result).reasons))


def t6_dry_run_skips() -> None:
    print("[6] --dry-run does not run the preflight")
    Session = make_db("dry", 1)
    called = []
    with env(**BROKEN["binary missing"]), patch.object(runner.opencode_driver, "preflight_problem",
                                                       side_effect=lambda: called.append(1)), \
            patch.object(runner.browser_session, "ensure_browser_running", side_effect=RuntimeError("stop here")), \
            Session() as s:
        result = runner.run_module4(s, dry_run=True, budget_check=lambda: budget_guard.decide(None, 1.0))
    check("preflight_problem was not asked", not called)
    check("the stage went on to the browser (and stopped there in this test)",
          not result.apply_unusable and any("browser startup failed" in d for d in result.details), str(result.details))


def main_() -> int:
    for t in (t1_runner_refuses, t2_worker_stops_the_run, t3_parallel_refuses, t4_cli_refuses,
              t5_healthy_passes, t6_dry_run_skips):
        t()
    failed = [label for label, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    for label in failed:
        print(f"  FAILED: {label}")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main_())
    finally:
        import shutil

        shutil.rmtree(TMP, ignore_errors=True)
