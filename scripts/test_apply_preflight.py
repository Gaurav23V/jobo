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
  [7] Bitwarden unusable (locked, not logged in, no bw, a crashing check): a WARNING with the
      plain reason, the stage starts anyway and returns what it returns when Bitwarden is fine
      (jobs without a password field still run; one that hits a password field goes on the
      needs-you list at that point, uncharged); the real `bw` is never run (stub vault only)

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

import logging  # noqa: E402
from datetime import datetime  # noqa: E402

from click.testing import CliRunner  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from db.models import Base, JobModel  # noqa: E402
import bw_test_support  # noqa: E402  (stub bw only; a tripwire aborts on the real one)
from module4.outcome_taxonomy import classify_outcome  # noqa: E402
from module4 import agent_driver, apply_queue, bitwarden, browser_session, opencode_driver as od, parallel, runner  # noqa: E402

bw_test_support.guard_environment()

TMP = Path(tempfile.mkdtemp(prefix="jobo-apply-preflight-"))
os.environ["JOBO_OPENKODO_ENV_FILE"] = str(TMP / "hermes.env")
(TMP / "hermes.env").write_text("OPENKODO_API_KEY=ok-preflight-SENTINEL\n")
os.environ["JOBO_OPENCODE_DB_PATH"] = str(TMP / "opencode.db")
import sqlite3  # noqa: E402

_con = sqlite3.connect(TMP / "opencode.db")
_con.execute("CREATE TABLE credential (id text PRIMARY KEY, integration_id text, label text NOT NULL, "
             "value text NOT NULL, connector_id text, method_id text, active integer, "
             "time_created integer NOT NULL, time_updated integer NOT NULL)")
_con.commit()
_con.close()
from policy import model_limits, openkodo  # noqa: E402

openkodo.reset_cache()
results: list[tuple[str, bool]] = []
PRIMARY = od.DEFAULT_MODEL
PBASE, FBASE = model_limits.block_key(od.DEFAULT_MODEL), model_limits.block_key(od.DEFAULT_FALLBACK_MODEL)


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
                module3_fit_score=4, module3_cover_pdf_path=str(resume),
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
    if args[:1] == ("--standalone",):
        args = args[1:]
    if args[:2] == ("auth", "list"):
        return 0, '[{"id": "openkodo", "name": "OpenKodo", "connections": [{"type": "credential"}]},' \
                  ' {"id": "opencode", "name": "OpenCode", "connections": [{"type": "oauth"}]}]'
    if args[:1] == ("models",):
        return 0, f"{PBASE}\n{FBASE}\n"
    return 2, ""


BROKEN = {
    "binary missing": {"JOBO_OPENCODE_BIN": "/nonexistent/opencode"},
    "a removed runner (hermes)": {"JOBO_APPLY_RUNNER": "hermes", "JOBO_OPENCODE_BIN": ""},
}


def t1_runner_refuses() -> None:
    print("[1] run_module4 refuses to start")
    for label, kv in BROKEN.items():
        Session = make_db("single_" + label[:6].replace(" ", ""), 3)
        with env(**kv), patch.object(browser_session, "ensure_browser_running", side_effect=_boom), \
                patch.object(od, "run_apply_agent", side_effect=_boom), Session() as s:
            try:
                result = runner.run_module4(s)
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
    q = apply_queue.ApplyQueue("preflight_worker", path=TMP / "queue.sqlite")
    q.create_run([(1, "Employer 1")])
    w = parallel.Worker("li", parallel.ROLE_LINKEDIN, q, form_workers=1, poll_sec=0.01)
    q.register_worker("li", w.role, None, None)
    with env(**BROKEN["binary missing"]), \
            patch.object(browser_session, "ensure_browser_running", side_effect=_boom), Session() as s:
        runner.run_module4(s, worker=w)
    check("worker raised the run's stop flag", bool(q.stop_reason()), str(q.stop_reason()))
    check("worker claimed nothing", all(r["state"] == "pending" for r in q.rows()), str(q.counts()))


def t3_parallel_refuses() -> None:
    print("[3] run_parallel refuses before starting workers")
    Session = make_db("parallel", 3)
    with env(**BROKEN["binary missing"]), \
            patch.object(parallel.subprocess, "Popen", side_effect=_boom), \
            patch.object(parallel.apply_queue.ApplyQueue, "create_run", side_effect=_boom), Session() as s:
        try:
            result = parallel.run_parallel(s, form_workers=3)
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


VAULT_OK = bitwarden.VaultCheck(True, "ready", "Bitwarden is unlocked and the standard job-site password item exists")
VAULT_LOCKED = bitwarden.VaultCheck(False, "locked", bitwarden.LOCKED)


def t5_healthy_passes() -> None:
    print("[5] a healthy opencode starts the stage and the job is applied")
    with patch.object(bitwarden, "check_vault", return_value=VAULT_OK) as probe:
        _healthy_stage("healthy")
    check("Bitwarden was asked by each preflight (the direct call and run_module4's)", probe.call_count == 2,
          str(probe.call_count))


def _healthy_stage(tag: str) -> tuple[bool, "runner.Module4Result", "runner.Module4Result"]:
    Session = make_db(tag, 1)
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
        check(f"[{tag}] apply_preflight: True, nothing recorded", runner.apply_preflight(r0) is True
              and not r0.apply_unusable and not r0.details)
        result = runner.run_module4(s)
    check(f"[{tag}] the stage ran the job", seen == [1] and result.attempted == 1 and not result.apply_unusable, str(result.details))
    check(f"[{tag}] health does not say the agent was unusable",
          all("did not start" not in r for r in runner.health_verdict(result).reasons))
    return seen == [1], r0, result


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


def _preflight(check_vault, *, kv=None):
    """(return value, result, warnings logged by runner) with opencode healthy and Bitwarden as given."""
    handler = _Capture()
    runner.logger.addHandler(handler)
    try:
        with env(**{"JOBO_OPENCODE_BIN": stub_binary(), **(kv or {})}), patch.object(od, "_cli", side_effect=healthy_cli), \
                patch.object(bitwarden, "check_vault", **check_vault):
            r = runner.Module4Result()
            ok = runner.apply_preflight(r)
    finally:
        runner.logger.removeHandler(handler)
    return ok, r, [rec.getMessage() for rec in handler.records if rec.levelno == logging.WARNING]


def t7_bitwarden_warns_only() -> None:
    print("[7] Bitwarden unusable: a warning, the stage still starts")
    ok0, r0, w0 = _preflight({"return_value": VAULT_OK})
    check("Bitwarden fine: True, no warning", ok0 is True and not [w for w in w0 if "Bitwarden" in w], str(w0))
    for label, vc in (("locked", VAULT_LOCKED),
                      ("not logged in", bitwarden.VaultCheck(False, "not_logged_in", bitwarden.NOT_LOGGED_IN)),
                      ("bw missing", bitwarden.VaultCheck(False, "not_installed", bitwarden.NOT_INSTALLED)),
                      ("no standard item", bitwarden.VaultCheck(False, "no_standard_item", bitwarden.NO_STANDARD)),
                      ("unsafe session file", bitwarden.VaultCheck(False, "unsafe_session", bitwarden.UNSAFE_SESSION))):
        ok, r, warns = _preflight({"return_value": vc})
        mine = [w for w in warns if vc.detail in w]
        check(f"{label}: the stage goes on (True) exactly as when Bitwarden is fine",
              ok is True and vars(r) == vars(r0), f"{ok} {vars(r)}")
        check(f"{label}: one warning with the plain reason and what happens to password jobs",
              len(mine) == 1 and "needs-you list" in mine[0], str(warns))
        check(f"{label}: nothing recorded as unusable, no ABORTED line", not r.apply_unusable and not r.details)
    ok, r, warns = _preflight({"side_effect": RuntimeError("secret-looking: hunter2-sentinel")})
    check("a crashing check is a warning too, never a stop", ok is True and not r.apply_unusable
          and any("Bitwarden check failed" in w for w in warns), str(warns))
    check("... and the exception text is not logged", not any("hunter2-sentinel" in w for w in warns), str(warns))

    # an unusable opencode still wins: that stops the stage, Bitwarden is not consulted
    ok, r, _ = _preflight({"side_effect": AssertionError("not asked")}, kv=BROKEN["binary missing"])
    check("a broken opencode still refuses to start (Bitwarden irrelevant)", ok is False and bool(r.apply_unusable))

    # against the stub vault (the real check_vault code path; the stub is the only bw that can run)
    vault = bw_test_support.Vault([], state="locked")
    try:
        handler = _Capture()
        runner.logger.addHandler(handler)
        with env(JOBO_OPENCODE_BIN=stub_binary()), patch.object(od, "_cli", side_effect=healthy_cli), \
                patch.dict(os.environ, vault.env(session=False)):
            r = runner.Module4Result()
            ok = runner.apply_preflight(r)
        runner.logger.removeHandler(handler)
        warns = [rec.getMessage() for rec in handler.records if rec.levelno == logging.WARNING]
        check("stub vault, locked: True and the warning says Bitwarden is locked",
              ok is True and any(bitwarden.LOCKED in w for w in warns), str(warns))
        check("... only the stub bw was run (argv log has status calls)", bool(vault.argv_log()))
    finally:
        runner.logger.removeHandler(handler)

    # a whole stage with Bitwarden locked runs its job exactly like one with Bitwarden fine
    with patch.object(bitwarden, "check_vault", return_value=VAULT_LOCKED):
        ran, _, result = _healthy_stage("locked")
    check("run_module4 with a locked vault still applies to the job", ran and result.attempted == 1)


def t6_dry_run_skips() -> None:
    print("[6] --dry-run does not run the preflight")
    Session = make_db("dry", 1)
    called = []
    with env(**BROKEN["binary missing"]), patch.object(runner.opencode_driver, "preflight_problem",
                                                       side_effect=lambda: called.append(1)), \
            patch.object(runner.browser_session, "ensure_browser_running", side_effect=RuntimeError("stop here")), \
            Session() as s:
        result = runner.run_module4(s, dry_run=True)
    check("preflight_problem was not asked", not called)
    check("the stage went on to the browser (and stopped there in this test)",
          not result.apply_unusable and any("browser startup failed" in d for d in result.details), str(result.details))


def t8_missing_key_uses_fallback() -> None:
    print("[8] missing OpenKodo key: preflight reports it and allows the usable fallback")
    import logging

    class Capture(logging.Handler):
        def __init__(self):
            super().__init__(logging.WARNING)
            self.lines = []

        def emit(self, record):
            self.lines.append(record.getMessage())

    openkodo.reset_cache()
    cap = Capture()
    od.logger.addHandler(cap)
    try:
        with env(JOBO_OPENCODE_BIN=stub_binary(), JOBO_OPENKODO_ENV_FILE=str(TMP / "missing.env")), \
                patch.object(od, "_cli", side_effect=healthy_cli):
            got = od.preflight_problem()
    finally:
        od.logger.removeHandler(cap)
    check("missing key + usable fallback: no stop, warning names the key problem and the fallback",
          got is None and any("OPENKODO_API_KEY" in x and "fallback" in x for x in cap.lines),
          f"{got} {cap.lines}")
    with env(JOBO_OPENCODE_BIN=stub_binary(), JOBO_OPENKODO_ENV_FILE=str(TMP / "missing.env")), \
            patch.object(od, "_cli", side_effect=lambda b, *a: (0, "[]") if a[:3] == ("--standalone", "auth", "list") else (0, "")), \
            patch.object(bitwarden, "check_vault", return_value=VAULT_OK):
        r = runner.Module4Result()
        ok = runner.apply_preflight(r)
    check("missing key + unusable fallback: the stage does not start, reason names the key",
          ok is False and "OPENKODO_API_KEY" in r.apply_unusable and "no job was charged" in r.apply_unusable,
          r.apply_unusable)
    openkodo.reset_cache()


def main() -> int:
    for t in (t1_runner_refuses, t2_worker_stops_the_run, t3_parallel_refuses, t4_cli_refuses,
              t5_healthy_passes, t6_dry_run_skips, t7_bitwarden_warns_only, t8_missing_key_uses_fallback):
        t()
    failed = [label for label, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    for label in failed:
        print(f"  FAILED: {label}")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        import shutil

        shutil.rmtree(TMP, ignore_errors=True)
        bw_test_support.cleanup()
