#!/usr/bin/env python
"""The "needs you" list: jobs jobo cannot finish without the person it applies for.

A job that stops on something only a person can give (a question the candidate
facts cannot truthfully answer, a captcha or bot wall, a sign-in jobo cannot do,
an application that may already have gone out) used to be filed five different
ways: dropped for good, retried and charged, or parked under a marker only one
script knew. Now one module (module4/needs_you.py) decides, and a listed job is
never queued, never retried, never charged an attempt, until `jobo needs
answer|skip|applied|check` clears it. Covers:

  [1] classification: every wall lists under the right kind, every thing that must
      stay off the list stays off, blockers.permanent_reason drops none of the listed
  [2] the apply queue and `jobo apply --plan`: listed jobs are left out and explained;
      --job-id / --force still reach them
  [3] runner, fresh verdicts: listed, uncharged, should_apply kept, no circuit-breaker
      failure; the old writers (address, gate-host captcha) and the old drops keep theirs
  [4] runner, stored statuses: legacy text is held (never charged, never dropped), even
      with a tripped circuit breaker; a listed job is never given to an agent; named jobs are
  [5] answers: saved to the private candidate facts, reused by the agent prompt and the
      made-up-value guards, replaced on the same label, refused for the example person
  [6] the CLI: list (text, JSON), answer / skip / applied / check, refusing anything off the list
  [7] run report signature, daily pipeline stage, parallel workers' named ids

Offline: temporary SQLite DB, a temporary copy of personal.example, no browser, no
network, no model, no subprocesses.
"""
from __future__ import annotations

import atexit
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import sys
import tempfile
from contextlib import ExitStack
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

TMP = Path(tempfile.mkdtemp(prefix="jobo-needs-"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
os.environ["JOBO_DB_PATH"] = str(TMP / "needs.db")  # read at import of db.database
PERSONAL = TMP / "personal"
shutil.copytree(REPO / "personal.example", PERSONAL)
os.environ["JOBO_PERSONAL_DIR"] = str(PERSONAL)
os.environ["JOBO_ATTACH_CANARY"] = "0"
os.environ.pop("JOBO_EMAIL_APPLY", None)

from click.testing import CliRunner  # noqa: E402

import main as jobo_main  # noqa: E402
from db import database  # noqa: E402
from db.models import JobModel  # noqa: E402
from module4 import (  # noqa: E402
    address_wall, agent_driver, blockers, budget_guard, captcha_walls, google_forms, identity_walls,
    needs_you, plan, preflight, prompts_tools, query, runner, sent_park,
)
from module4.run_report import _RULE_BUCKET, signature_for  # noqa: E402
from module5 import match as module5_match  # noqa: E402
from module5.query import applied_rows  # noqa: E402
from policy import made_up_values, personal  # noqa: E402

FAKE_PDF = TMP / "resume.pdf"
FAKE_PDF.write_bytes(b"%PDF-fake")
FACTS = PERSONAL / "candidate_facts.md"
EXAMPLE_FACTS = REPO / "personal.example" / "candidate_facts.md"

PASS = 0
FAIL = 0


def check(label: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


# ---- synthetic walls (no real employer or person) --------------------------------

Q_PRONOUNS = 'Northwind Greenhouse form requires "Preferred pronouns", which is not in the candidate facts'
Q_DOB = "Fabrikam portal requires Date of Birth, which is not in the candidate facts; will not invent one"
Q_PERCENT = "Contoso form requires mandatory 10th/12th percentage fields not present in candidate facts"
Q_NO_TRUE = "Tailspin form requires a work-location dropdown and no option is true for the candidate (US/Canada only)"
Q_POSTAL = ("Northwind AI's Greenhouse form requires a Zip Code/Postal Code field to submit, which is not in the "
            "candidate facts and the hard rules forbid inventing")
Q_ESSAY = 'Litware application requires "Describe a time you led a migration at a regulated bank", which is not in the candidate facts'
SIGNIN_PW = "needs an account password: careers.fabrikam.example"
SIGNIN_OAUTH = "Contoso careers only offers Continue with Google sign-in"
SIGNIN_ACCOUNT = "Account for Adatum already exists and the password reset email never arrived"
SIGNIN_WALL = "No account could be created: Create Account does nothing on the Workday tenant"
SIGNIN_CODE = "The verification code email is undeliverable, so the OTP step cannot finish"
SIGNIN_GOOGLE = "The Google Form at docs.google.com/forms/d/e/1FAIpQLSf_ExampleExampleExample0/viewform requires sign-in with a Google account"
CAPTCHA_FAILED = "An hCaptcha image challenge appeared on Submit; could not solve it"
BOT_WALL = "Cloudflare bot protection blocks the page with a verification loop"
GATE_WALL = "hCaptcha image challenge on the sign-in gate at fabrikam.icims.com"
# Stays off the list:
EASY_APPLY_INVISIBLE = "LinkedIn Easy Apply: only an invisible reCAPTCHA Enterprise frame, Next did not advance"
PHOTO = "Woodgrove form requires a candidate photo upload, which is not in the candidate facts"
ORG_ONLY = "The Google Form can only be viewed by users in the owner's organisation"
BUDGET = f"ran out of step budget ({agent_driver.AGENT_STEPS_ESCALATED} model steps) on the Workday step 6"
NO_WEB_FORM = "No web form: apply by email only (mailto:jobs@example.com)"
SIGNED_OUT = "LinkedIn requires sign-in; the session is signed out"
ORDINARY = "The Workday Next button would not advance after three tries"
INFRA = "Browser session unresponsive at CDP layer"
KNOCKOUT_AND_WALL = ("Work authorization pre-screen auto-rejected the candidate at once; the form also requires "
                     "Pronouns, which is not in the candidate facts")


def make_session():
    database.init_db()
    s = database.get_session()
    s.query(JobModel).delete()
    s.commit()
    return s


def add_job(session, jid, *, last_status=None, attempts=0, should_apply=True, url=None, company=None, applied=False):
    session.add(JobModel(
        id=jid, company_name=company or f"Co{jid}", job_title="Backend Engineer",
        job_url=url or f"https://www.linkedin.com/jobs/view/{jid}/",
        applied=applied, referred_json="[]", metadata_json="{}",
        module2_attempted=True, module2_enriched_at=datetime.now(),
        should_apply=should_apply, module3_fit_score=4,
        module3_resume_pdf_path=str(FAKE_PDF), module3_cover_pdf_path=str(FAKE_PDF),
        module4_attempts=attempts, module4_last_status=last_status,
    ))
    session.commit()


def row(jid):
    s = database.get_session()
    try:
        s.expire_all()
        j = s.get(JobModel, jid)
        return None if j is None else {
            "status": j.module4_last_status, "attempts": j.module4_attempts, "should_apply": j.should_apply,
            "applied": j.applied, "closed": j.module4_closed_at, "submitted_at": j.module4_submitted_at,
            "outcome": j.module4_outcome,
        }
    finally:
        s.close()


def run_with(session, outcomes: dict, **kw):
    """run_module4 with every external dependency faked. outcomes: job_id -> ApplyOutcome."""
    spawned: list[int] = []
    prompts: dict[int, str] = {}
    breaker_failures: list = []

    def fake_agent(*, job_id, user_prompt="", **_):
        spawned.append(job_id)
        prompts[job_id] = user_prompt
        return outcomes[job_id]

    open_pf = preflight.PreflightResult(closed=False, reason="open", checked=True)
    with ExitStack() as st:
        st.enter_context(patch.object(runner.browser_session, "ensure_browser_running", return_value="http://cdp"))
        st.enter_context(patch.object(runner.browser_session, "ensure_healthy", return_value="http://cdp"))
        st.enter_context(patch.object(runner.browser_session, "close_extra_tabs"))
        st.enter_context(patch.object(
            runner.linkedin_session, "check_session",
            return_value=runner.linkedin_session.SessionState("signed_in", "test")))
        st.enter_context(patch.object(runner.preflight, "check_job_open", return_value=open_pf))
        st.enter_context(patch.object(runner.circuit_breaker, "is_tripped", return_value=kw.pop("tripped", None)))
        st.enter_context(patch.object(runner.circuit_breaker, "record_failure",
                                      side_effect=lambda *a, **k: breaker_failures.append(a)))
        st.enter_context(patch.object(runner.submission_audit, "write_audit_record"))
        st.enter_context(patch.object(runner.google_forms, "page_urls", return_value=[]))
        st.enter_context(patch.object(runner.google_forms, "browser_signed_in", return_value=False))
        st.enter_context(patch.object(runner.agent_driver, "run_apply_agent", side_effect=fake_agent))
        st.enter_context(patch.object(runner.constants, "apply_delay_seconds", return_value=0))
        st.enter_context(patch.object(runner.constants, "delay_jitter_seconds", return_value=0))
        st.enter_context(patch.object(runner.constants, "max_jobs_per_run", return_value=0))
        result = runner.run_module4(session, budget_check=lambda: budget_guard.decide(None, 1.0), **kw)
    result.spawned, result.prompts, result.breaker_failures = spawned, prompts, breaker_failures
    return result


Outcome = agent_driver.ApplyOutcome


# =============================================================================
def test_classification():
    print("\n[1] classification: what is listed, what is not")
    listed = [
        ("a missing fact", Q_PRONOUNS, needs_you.QUESTION), ("date of birth", Q_DOB, needs_you.QUESTION),
        ("a mandatory field not in the facts", Q_PERCENT, needs_you.QUESTION),
        ("a question with no true option", Q_NO_TRUE, needs_you.QUESTION),
        ("a postal code", Q_POSTAL, needs_you.QUESTION), ("an essay the facts cannot answer", Q_ESSAY, needs_you.QUESTION),
        ("the agent's own 'needs an account password'", SIGNIN_PW, needs_you.SIGNIN),
        ("sign-in only via Google", SIGNIN_OAUTH, needs_you.SIGNIN),
        ("existing account that cannot be recovered", SIGNIN_ACCOUNT, needs_you.SIGNIN),
        ("an account wall", SIGNIN_WALL, needs_you.SIGNIN), ("an undeliverable code", SIGNIN_CODE, needs_you.SIGNIN),
        ("a Google Form behind Google sign-in", SIGNIN_GOOGLE, needs_you.SIGNIN),
        ("a bot wall", BOT_WALL, needs_you.CAPTCHA),
    ]
    for label, detail, kind in listed:
        n = needs_you.need_for_outcome("stuck", detail)
        check(f"stuck, {label} -> {kind}", n is not None and n.kind == kind, repr(n))
        check(f"  ... and permanent_reason drops none of it ({label})", blockers.permanent_reason("stuck", detail) is None,
              repr(blockers.permanent_reason("stuck", detail)))
    n = needs_you.need_for_outcome("captcha_failed", CAPTCHA_FAILED)
    check("captcha_failed -> captcha", n is not None and n.kind == needs_you.CAPTCHA)
    check("  ... not dropped", blockers.permanent_reason("captcha_failed", CAPTCHA_FAILED) is None)
    n = needs_you.need_for_outcome("captcha_wall", "hCaptcha challenge at jobs.example.org")
    check("captcha_wall without a gate host -> captcha", n is not None and n.kind == needs_you.CAPTCHA)

    off = [
        ("stuck", EASY_APPLY_INVISIBLE, "an Easy Apply invisible reCAPTCHA stays an ordinary retry"),
        ("captcha_failed", EASY_APPLY_INVISIBLE, "... as captcha_failed too"),
        ("stuck", PHOTO, "a photo is the GHO-60 policy skip"),
        ("stuck", ORG_ONLY, "a Google Form limited to one organisation is dropped"),
        ("stuck", BUDGET, "an exhausted escalated budget is dropped"),
        ("stuck", NO_WEB_FORM, "no web form while email apply is off is dropped"),
        ("stuck", SIGNED_OUT, "a signed-out LinkedIn is the browser's state"),
        ("stuck", ORDINARY, "an ordinary stuck failure"),
        ("stuck", INFRA, "infrastructure"),
        ("stuck", identity_walls.status_for("jobs.apple.com").partition(":")[2], "an identity-wall URL drop"),
        ("stuck", "jobs.apple.com requires Apple ID sign-in (trusted device); not attempted", "the agent's own verdict at an identity-wall site"),
        ("closed", Q_DOB, "a closed status is never read for a wall"),
        ("submitted", "", "a submission"),
        ("stuck", "", "an empty detail"),
    ]
    with patch.dict(os.environ, {"JOBO_EMAIL_APPLY": "off"}):
        for st, detail, why in off:
            check(f"not listed: {why}", needs_you.need_for_outcome(st, detail) is None)
        check("photo still ends as a drop (GHO-60 path)", blockers.permanent_reason("stuck", PHOTO) is not None)
        check("org-only form still a drop", "organisation" in (blockers.permanent_reason("stuck", ORG_ONLY) or ""))
        check("escalated budget still a drop", blockers.permanent_reason("stuck", BUDGET) is not None)
        check("no web form (email off) still a drop", blockers.permanent_reason("stuck", NO_WEB_FORM) == "no web application form")
        check("photo wins over a missing fact in the same detail",
              needs_you.need_for_outcome("stuck", PHOTO + "; also requires Date of Birth") is None)

    print("  -- stored statuses")
    cases = {
        "needs_you": needs_you.status_for(needs_you.need_for_outcome("stuck", Q_PRONOUNS), Q_PRONOUNS),
        "needs_address": address_wall.status_for(Q_POSTAL),
        "captcha gate park": captcha_walls.status_for("fabrikam.icims.com", GATE_WALL),
        "google park": google_forms.status_for("https://docs.google.com/forms/d/e/1FAIpQLSf_ExampleExampleExample0/viewform", SIGNIN_GOOGLE),
        "may_have_been_sent": sent_park.status_for("model ran out of usage after a click"),
        "legacy stuck": f"stuck:{Q_DOB}", "legacy captcha_failed": f"captcha_failed:{CAPTCHA_FAILED}",
        "legacy stuck google": f"stuck:{SIGNIN_GOOGLE}",
    }
    kinds = {"needs_you": "question", "needs_address": "question", "captcha gate park": "captcha", "google park": "signin",
             "may_have_been_sent": "sent_check", "legacy stuck": "question", "legacy captcha_failed": "captcha",
             "legacy stuck google": "signin"}
    for name, st in cases.items():
        n = needs_you.need_for_status(st, "https://www.linkedin.com/jobs/view/1/")
        check(f"stored '{name}' is listed as {kinds[name]}", n is not None and n.kind == kinds[name], repr(n))
        check(f"  ... is_listed agrees ({name})", needs_you.is_listed(st))
    for name, st in {
        "app_cap": "app_cap:amazon.jobs until 2099-01-01T00:00Z | maximum number of job applications",
        "paused": "paused:workday | paused site", "email_draft": "email_draft: r-1 | to jobs@example.com",
        "closed": f"closed:{Q_DOB}", "skipped": f"skipped: G decision (GHO-60): photo upload required; last attempt: stuck:{Q_DOB}",
        "answered": f"answered: Date of birth ({date.today()}) | your answer is saved in the candidate facts; queued once more",
        "blocked_employer": f"blocked_employer:{Q_DOB}", "plain stuck": f"stuck:{ORDINARY}", "submitted": "submitted", "none": None, "empty": "",
        "linkedin signed out": f"linkedin_signed_out:{SIGNED_OUT}",
    }.items():
        check(f"stored '{name}' is not listed", needs_you.need_for_status(st) is None)
    check("a stored 'needs_you:' with an unknown kind is not listed", needs_you.need_for_status("needs_you:bogus | - | x") is None)
    check("an 'answered:' status is never dropped by permanent_reason even with wall words in it",
          blockers.permanent_reason_from_last_status(f"answered: x | {Q_PRONOUNS}") is None)

    print("  -- the need itself")
    need = needs_you.need_for_outcome("stuck", Q_PRONOUNS, "https://www.linkedin.com/jobs/view/1/")
    check("question label is the quoted text", need.question == "Preferred pronouns", repr(need.question))
    check("reason and needed are plain words and name the question",
          "Preferred pronouns" in need.reason and "Preferred pronouns" in need.needed
          and "reused on every form" in need.needed)
    check("link defaults to the job page", need.link == "https://www.linkedin.com/jobs/view/1/")
    gn = needs_you.need_for_status(cases["google park"], "https://www.linkedin.com/jobs/view/1/")
    check("a Google park links to the form", gn.link and gn.link.startswith("https://docs.google.com/forms/"), str(gn.link))
    for d, want in ((Q_DOB, "Date of birth"), (Q_POSTAL, "Street address / postal code"), (Q_ESSAY, "Describe a time you led a migration at a regulated bank")):
        got = needs_you.need_for_outcome("stuck", d).question
        check(f"question extracted: {want[:40]}", got == want, repr(got))
    check("no question found -> None, the CLI then asks for --label",
          needs_you.need_for_outcome("stuck", "Form has a mandatory field that is not in the candidate facts").question is None)
    st = needs_you.status_for(need, Q_PRONOUNS + " | with a pipe")
    check("status_for round-trips kind and question", needs_you.need_for_status(st).question == "Preferred pronouns"
          and needs_you.need_for_status(st).kind == "question" and len(st) <= 600)
    check("a question with a pipe in it cannot break the format",
          needs_you.need_for_status(needs_you.status_for(needs_you._make("question", "d", question="a | b"), "d")).question == "a / b")


# =============================================================================
def test_queue_and_plan():
    print("\n[2] apply queue and --plan")
    s = make_session()
    try:
        add_job(s, 1)  # fresh, queued
        add_job(s, 2, attempts=1, last_status=f"stuck:{ORDINARY}")  # ordinary retry, queued
        add_job(s, 3, last_status=needs_you.status_for(needs_you.need_for_outcome("stuck", Q_PRONOUNS), Q_PRONOUNS))
        add_job(s, 4, last_status=address_wall.status_for(Q_POSTAL))
        add_job(s, 5, last_status=captcha_walls.status_for("fabrikam.icims.com", GATE_WALL))
        add_job(s, 6, last_status=google_forms.status_for("https://docs.google.com/forms/d/e/1FAIpQLSf_ExampleExampleExample0/viewform", SIGNIN_GOOGLE))
        add_job(s, 7, last_status=sent_park.status_for("quota ran out after a click"))
        add_job(s, 8, attempts=2, last_status=f"stuck:{Q_DOB}")  # legacy text, charged twice
        add_job(s, 9, attempts=1, last_status=f"captcha_failed:{CAPTCHA_FAILED}")
        add_job(s, 10, attempts=1, last_status=f"answered: Date of birth ({date.today()}) | queued once more")
        queued = {j.id for j in query.list_jobs_to_apply(s)}
        check("only the unlisted jobs are queued", queued == {1, 2, 10}, str(sorted(queued)))
        check("--job-id reaches a listed job", {j.id for j in query.list_jobs_to_apply(s, job_id=3)} == {3})
        check("--force reaches every listed job", {3, 4, 5, 6, 7, 8, 9} <= {j.id for j in query.list_jobs_to_apply(s, force=True)})
        check("list_needs: all seven, by kind then id",
              [(j.id, n.kind) for j, n in needs_you.list_needs(s)] ==
              [(3, "question"), (4, "question"), (8, "question"), (5, "captcha"), (9, "captcha"), (6, "signin"), (7, "sent_check")],
              str([(j.id, n.kind) for j, n in needs_you.list_needs(s)]))
        rows = {r.job_id: r for r in plan.build_plan(s)}
        check("plan lists every listed job as NOT QUEUED: NEEDS YOU",
              all(not rows[i].queued and rows[i].verdict.startswith("NOT QUEUED: NEEDS YOU") for i in (3, 4, 5, 6, 7, 8, 9)),
              str({i: rows[i].verdict for i in rows}))
        check("plan reasons are plain", "Preferred pronouns" in rows[3].verdict and "captcha" in rows[5].verdict
              and "may already have been sent" in rows[7].verdict, rows[7].verdict)
        check("queued jobs still say apply", rows[1].verdict == "apply" and rows[10].verdict == "apply")
        named = plan.build_plan(s, job_id=3)
        check("plan --job-id: it runs only because it is named",
              named[0].queued and named[0].verdict.startswith("NEEDS YOU (question): it runs only because"), named[0].verdict)
        check("plan render shows the reason on a named row", "needs you:" in plan.render(named))
        s.query(JobModel).filter(JobModel.id == 3).update({JobModel.module4_closed_at: datetime.now()})
        s.commit()
        check("a closed listing is not on the list", 3 not in [j.id for j, _ in needs_you.list_needs(s)])
        s.query(JobModel).filter(JobModel.id == 4).update({JobModel.applied: True})
        s.query(JobModel).filter(JobModel.id == 5).update({JobModel.should_apply: False})
        s.commit()
        check("an applied job and a dropped job are not on the list",
              {j.id for j, _ in needs_you.list_needs(s)} == {6, 7, 8, 9})
    finally:
        s.close()


# =============================================================================
def test_runner_fresh():
    print("\n[3] runner: a fresh verdict that needs you is listed, not charged")
    s = make_session()
    try:
        specs = {
            11: ("question: missing fact", "stuck", Q_PRONOUNS, "question"),
            12: ("question: date of birth", "stuck", Q_DOB, "question"),
            13: ("question: no true option", "stuck", Q_NO_TRUE, "question"),
            14: ("captcha_failed", "captcha_failed", CAPTCHA_FAILED, "captcha"),
            15: ("bot wall", "stuck", BOT_WALL, "captcha"),
            16: ("password wording", "stuck", SIGNIN_PW, "signin"),
            17: ("external identity", "stuck", SIGNIN_OAUTH, "signin"),
        }
        outcomes = {}
        for jid, (_, st, detail, _k) in specs.items():
            add_job(s, jid, url=f"https://jobs{jid}.example.org/apply")
            outcomes[jid] = Outcome(status=st, detail=detail)
        result = run_with(s, outcomes)
        for jid, (label, _st, _d, kind) in specs.items():
            r = row(jid)
            n = needs_you.need_for_status(r["status"])
            check(f"{label}: listed as {kind}, nothing charged, should_apply kept",
                  r["status"].startswith("needs_you:") and n and n.kind == kind and r["attempts"] == 0
                  and r["should_apply"] is True and not r["applied"], str(r))
        check("the run counts them as needs_you, not failed", result.needs_you == 7 and result.failed == 0 and result.dropped == 0,
              f"needs_you={result.needs_you} failed={result.failed} dropped={result.dropped}")
        check("no circuit-breaker failure was recorded", result.breaker_failures == [], str(result.breaker_failures))
        check("the run details say NEEDS YOU with the reason",
              sum("NEEDS YOU" in d for d in result.details) == 7 and any("Preferred pronouns" in d for d in result.details))
        check("a listed job is not in the next queue", not ({j.id for j in query.list_jobs_to_apply(s)} & set(specs)))

        print("  -- a second run never gives them to an agent")
        result = run_with(s, {})
        check("second run: no agent, nothing queued", result.spawned == [] and result.attempted == 0)
        check("attempts still 0 after a second run", all(row(j)["attempts"] == 0 for j in specs))

        print("  -- the other paths keep their writers and their drops")
        s.query(JobModel).delete()
        s.commit()
        for jid in (21, 22, 23, 24, 25, 26, 27):
            add_job(s, jid, url=f"https://jobs{jid}.example.org/apply")
        outcomes = {
            21: Outcome(status="stuck", detail=Q_POSTAL),
            22: Outcome(status="captcha_wall", detail=GATE_WALL),
            23: Outcome(status="captcha_failed", detail=EASY_APPLY_INVISIBLE),
            24: Outcome(status="stuck", detail=PHOTO),
            25: Outcome(status="stuck", detail=ORG_ONLY),
            26: Outcome(status="stuck", detail=ORDINARY),
            27: Outcome(status="stuck", detail=BUDGET),
        }
        result = run_with(s, outcomes)
        check("a street address / postal code keeps its needs_address park, uncharged",
              address_wall.is_parked(row(21)["status"]) and row(21)["attempts"] == 0 and result.address_parked == 1,
              str(row(21)))
        check("a gate-host captcha keeps its captcha_wall park, uncharged",
              captcha_walls.is_parked(row(22)["status"]) and row(22)["attempts"] == 0 and result.captcha_parked == 1)
        check("an Easy Apply invisible reCAPTCHA is still an ordinary retry (charged, not listed)",
              row(23)["attempts"] == 1 and not needs_you.is_listed(row(23)["status"]) and row(23)["should_apply"] is True)
        check("a photo form is still the policy skip (dropped)",
              row(24)["should_apply"] is False and row(24)["outcome"] == "skipped_by_policy")
        check("an organisation-only form is still dropped", row(25)["should_apply"] is False and row(25)["attempts"] == 1)
        check("an ordinary stuck failure is still charged and retried", row(26)["attempts"] == 1 and row(26)["should_apply"] is True)
        check("an exhausted escalated budget is still dropped", row(27)["should_apply"] is False)
        check("charged failures still reach the circuit breaker", len(result.breaker_failures) >= 4, str(len(result.breaker_failures)))
    finally:
        s.close()


# =============================================================================
def test_runner_stored():
    print("\n[4] runner: stored statuses, deliberate runs")
    s = make_session()
    try:
        # hand-built lists (nothing the query would give) must still hold listed jobs back
        legacy = {
            31: (f"stuck:{Q_DOB}", 2, "needs_you"),
            32: (f"captcha_failed:{CAPTCHA_FAILED}", 3, "needs_you"),
            33: (f"stuck:{Q_POSTAL}", 1, "needs_address"),
            34: (f"stuck:{SIGNIN_GOOGLE}", 1, "needs_google_signin"),
            35: (needs_you.status_for(needs_you.need_for_outcome("stuck", Q_ESSAY), Q_ESSAY), 0, "needs_you"),
            36: (sent_park.status_for("quota ran out after a click"), 0, "may_have_been_sent"),
        }
        for jid, (st, attempts, _) in legacy.items():
            add_job(s, jid, last_status=st, attempts=attempts)
        # a legacy row that names a wall AND a knockout on the listing: closing it comes first
        add_job(s, 37, attempts=1, last_status=f"stuck:{KNOCKOUT_AND_WALL}")
        add_job(s, 38, attempts=1, last_status=f"stuck:{Q_DOB}", url="https://jobs38.example.org/apply")
        hand = [s.get(JobModel, i) for i in (31, 32, 33, 34, 35, 36, 37)]
        with patch.object(runner.query, "list_jobs_to_apply", return_value=hand):
            result = run_with(s, {}, tripped="host failed on 3 jobs")
        check("no agent for any listed job", result.spawned == [], str(result.spawned))
        for jid, (_st, attempts, prefix) in legacy.items():
            r = row(jid)
            check(f"job {jid}: held as {prefix}, attempts stay {attempts}, still wanted",
                  r["status"].startswith(prefix) and r["attempts"] == attempts and r["should_apply"] is True, str(r))
        check("... even with a tripped circuit breaker nothing was charged or dropped", result.circuit_broken == 0 and result.failed == 0)
        check("legacy rows were rewritten to the park their wall has", needs_you.need_for_status(row(31)["status"]).question == "Date of birth")
        check("a legacy row whose listing is shut to the candidate is closed, not listed",
              row(37)["closed"] is not None and not needs_you.is_listed(row(37)["status"]), str(row(37)))
        check("counters: address and google keep theirs, the rest count as needs_you",
              (result.address_parked, result.google_signin_parked, result.needs_you) == (1, 1, 4),
              f"{result.address_parked} {result.google_signin_parked} {result.needs_you}")

        print("  -- deliberate runs reach the agent")
        ok = Outcome(status="submitted", detail="confirmation page")
        s.query(JobModel).filter(JobModel.id != 31).delete()
        s.commit()
        result = run_with(s, {31: ok}, job_id=31)
        check("--job-id runs the agent on a listed job", result.spawned == [31] and row(31)["applied"] is True, str(result.spawned))
        add_job(s, 39, last_status=needs_you.status_for(needs_you.need_for_outcome("stuck", Q_PRONOUNS), Q_PRONOUNS))
        result = run_with(s, {39: ok}, job_id=39, force=True)
        check("--job-id --force runs it too", result.spawned == [39])
        s.query(JobModel).delete()
        s.commit()
        add_job(s, 40, last_status=address_wall.status_for(Q_POSTAL))
        add_job(s, 45, last_status=f"stuck:{Q_DOB}", attempts=2)
        result = run_with(s, {40: ok, 45: ok}, force=True)
        check("--force reaches a needs_address job and a legacy listed one", sorted(result.spawned) == [40, 45], str(result.spawned))
        add_job(s, 41, last_status=captcha_walls.status_for("fabrikam.icims.com", GATE_WALL))
        result = run_with(s, {41: ok}, job_id=41)
        check("--job-id on a captcha-gate park runs the agent", result.spawned == [41])
        add_job(s, 42, last_status=google_forms.status_for("https://docs.google.com/forms/d/e/1FAIpQLSf_ExampleExampleExample0/viewform", SIGNIN_GOOGLE))
        result = run_with(s, {42: ok}, job_id=42)
        check("a Google park is not auto-released: --job-id runs it", result.spawned == [42])
        add_job(s, 43, last_status=google_forms.status_for("https://docs.google.com/forms/d/e/1FAIpQLSf_ExampleExampleExample0/viewform", SIGNIN_GOOGLE))
        with patch.object(google_forms, "release_reason", return_value="apply browser is signed in to Google") as rel:
            result = run_with(s, {})
        check("a Google park is not released by a signed-in browser any more (never asked)",
              43 not in result.spawned and rel.call_count == 0)

        print("  -- a job answered since is an ordinary job again")
        add_job(s, 44, attempts=1, last_status=f"answered: Date of birth ({date.today()}) | your answer is saved in the candidate facts; queued once more")
        result = run_with(s, {44: Outcome(status="stuck", detail=ORDINARY)})
        check("it runs once, as a retry with no 'previous failure' quoted",
              44 in result.spawned and "answered" not in result.prompts[44].lower().replace("answered truthfully", "")
              and "Date of birth" not in result.prompts[44], result.prompts.get(44, "")[:80])
    finally:
        s.close()


# =============================================================================
def test_answers():
    print("\n[5] answers are saved to the private candidate facts and reused")
    pin = "560001"
    base = FACTS.read_text()
    check("setup: the example facts hold no postal code", "pin code" not in base.lower() and pin not in base)

    class NoForm:
        @staticmethod
        def listed_field(cdp, index):
            raise RuntimeError("no browser")

    refuse = lambda: agent_driver._made_up_value_refusal("http://cdp", "Pin Code", pin, None, form_filler=NoForm)  # noqa: E731
    guard_spec = importlib.util.spec_from_file_location("jobo_needs_fact_guard", REPO / "hermes_plugin" / "jobo-browser" / "fact_guard.py")
    guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(guard)
    block = lambda: guard.check_tool_call("browser_type", {"ref": "e1", "text": pin}, lambda r: "textbox Pin Code")  # noqa: E731
    check("BEFORE: made_up_values refuses the postal code", made_up_values.refusal("Pin Code", pin, personal.candidate_facts()) == "postal")
    check("BEFORE: the agent driver's NEED_FIELD guard refuses it", bool(refuse()))
    check("BEFORE: the plugin's browser_type guard refuses it", bool(block()))
    check("BEFORE: the agent prompt does not have it", pin not in prompts_tools.system_prompt())

    path = personal.save_answer("PIN code", pin)
    text = FACTS.read_text()
    check("save_answer writes into the personal dir, not the example", path == FACTS and "PIN code: 560001" in text
          and pin not in EXAMPLE_FACTS.read_text())
    check("the original facts are untouched above the new section", text.startswith(base.rstrip("\n")))
    check("the section header is there once", text.count(personal.ANSWERS_HEADER) == 1)
    check("AFTER: made_up_values allows the saved postal code", made_up_values.refusal("Pin Code", pin, personal.candidate_facts()) == "")
    check("AFTER: ... and a different code is still refused", made_up_values.refusal("Pin Code", "999999", personal.candidate_facts()) == "postal")
    check("AFTER: the agent driver's guard allows it", refuse() == "")
    check("AFTER: the plugin's guard allows it", block() is None)
    check("AFTER: the apply agent's system prompt carries the answer", "PIN code: 560001" in prompts_tools.system_prompt())

    personal.save_answer("Preferred pronouns", "she/her")
    personal.save_answer("  pin  CODE ", "560002")  # same label, other case and spacing: replaced
    text = FACTS.read_text()
    check("the same label replaces its line, no duplicate", text.count("PIN code") + text.count("pin CODE") == 1
          and "560001" not in text and "- pin CODE: 560002" in text, text[-200:])
    check("a different label is added under the section", "- Preferred pronouns: she/her" in text
          and text.index("pin CODE") < text.index("Preferred pronouns"))
    personal.save_answer("Why this bank", "Line one.\n\n  Line two.\nLine three.")
    text = FACTS.read_text()
    check("a multi-line answer is stored verbatim with two-space continuations",
          "- Why this bank: Line one.\n  Line two.\n  Line three.\n" in text, text[-120:])
    personal.save_answer("Preferred pronouns", "they/them")
    text = FACTS.read_text()
    check("replacing an entry leaves the others and continuation lines alone",
          "they/them" in text and "she/her" not in text and "Line two." in text and "pin CODE: 560002" in text)
    check("only the section changed: no stray temp file, mode kept",
          not [p for p in PERSONAL.iterdir() if p.name.endswith(".tmp")] and stat.S_IMODE(FACTS.stat().st_mode) == 0o644,
          oct(stat.S_IMODE(FACTS.stat().st_mode)))
    FACTS.chmod(0o600)
    personal.save_answer("Another", "x")
    check("an existing 0600 file keeps 0600", stat.S_IMODE(FACTS.stat().st_mode) == 0o600)
    check("a label with a colon cannot break the line format", personal.clean_label("Note: pin") == "Note- pin")
    try:
        personal.save_answer("  ", "x")
        ok = False
    except ValueError:
        ok = True
    check("an empty label is refused", ok)

    print("  -- the example person is never written to")
    before = hashlib.sha256(EXAMPLE_FACTS.read_bytes()).hexdigest()
    with patch.dict(os.environ, {"JOBO_PERSONAL_DIR": str(REPO / "personal.example"), "JOBO_ALLOW_EXAMPLE_PERSON": "1"}):
        try:
            personal.save_answer("PIN code", "111111")
            refused = False
        except SystemExit:
            refused = True
    check("save_answer refuses personal.example, even with JOBO_ALLOW_EXAMPLE_PERSON",
          refused and hashlib.sha256(EXAMPLE_FACTS.read_bytes()).hexdigest() == before)
    FACTS.write_text(base)  # leave the temp persona as it was


# =============================================================================
def cli(*args):
    with patch("urllib.request.urlopen", side_effect=AssertionError("network used")), \
         patch.object(runner.browser_session, "ensure_browser_running", side_effect=AssertionError("browser used")), \
         patch.object(runner.agent_driver, "run_apply_agent", side_effect=AssertionError("model used")):
        return CliRunner().invoke(jobo_main.cli, list(args))


def listed_ids():
    s = database.get_session()
    try:
        s.expire_all()
        return [j.id for j, _ in needs_you.list_needs(s)]
    finally:
        s.close()


def test_cli():
    print("\n[6] the jobo needs commands")
    s = make_session()
    try:
        r = cli("needs")
        check("empty: 'Nothing needs you.'", r.exit_code == 0 and r.output.strip() == "Nothing needs you.", r.output)
        r = cli("needs", "--json")
        check("empty --json is []", r.exit_code == 0 and json.loads(r.output) == [])

        qst = lambda d: needs_you.status_for(needs_you.need_for_outcome("stuck", d), d)  # noqa: E731
        add_job(s, 51, last_status=qst(Q_POSTAL.replace("Zip Code/Postal Code field to submit", "Preferred pronouns")), company="Northwind")
        add_job(s, 52, last_status=qst(Q_PRONOUNS))
        add_job(s, 53, last_status=qst(Q_PRONOUNS), attempts=1)
        add_job(s, 54, last_status=qst(Q_ESSAY))
        add_job(s, 55, last_status=f"captcha_failed:{CAPTCHA_FAILED}", attempts=1)
        add_job(s, 56, last_status=sent_park.status_for("model ran out of usage after a click"))
        add_job(s, 57, last_status=google_forms.status_for("https://docs.google.com/forms/d/e/1FAIpQLSf_ExampleExampleExample0/viewform", SIGNIN_GOOGLE))
        add_job(s, 58, last_status=qst(Q_NO_TRUE))
        add_job(s, 59, last_status=f"stuck:{ORDINARY}", attempts=1)  # not listed
        add_job(s, 60, last_status=sent_park.status_for("second possible send"))

        r = cli("needs")
        out = r.output
        check("list prints each job with kind, reason, what is needed and the link",
              r.exit_code == 0 and "job 52: Co52 - Backend Engineer" in out and "[question]" in out and "[captcha]" in out
              and "[signin]" in out and "[sent_check]" in out and "why:" in out and "needed:" in out and "link:" in out, out[:300])
        check("the list does not include a job that is not waiting", "job 59" not in out)
        check("the commands to clear it are printed with the job id", 'jobo needs answer 52 "TEXT"' in out and "jobo needs skip 52" in out
              and "jobo needs applied 52" in out)
        check("a Google park links to the form", "https://docs.google.com/forms/d/e/" in out)
        check("it tells the person nothing is retried until cleared", "None of them is retried" in out)
        Path(os.environ["JOBO_DB_PATH"]).parent.joinpath("needs_list.txt").write_text(out)
        r = cli("needs", "--json")
        data = json.loads(r.output)
        check("--json: one object per job with the same fields", r.exit_code == 0 and {d["job_id"] for d in data} == {51, 52, 53, 54, 55, 56, 57, 58, 60}
              and all({"kind", "reason", "needed", "question", "link", "detail", "attempts", "company", "title"} <= d.keys() for d in data))
        check("--json keeps the attempts as stored (listing never charged)", {d["job_id"]: d["attempts"] for d in data}[52] == 0
              and {d["job_id"]: d["attempts"] for d in data}[53] == 1)

        print("  -- answer: a question")
        facts_before = FACTS.read_text()
        r = cli("needs", "answer", "52", "they/them")
        check("answer saves it under the question's own label and says so", r.exit_code == 0 and "Preferred pronouns" in r.output
              and "job 52" in r.output, r.output)
        check("... into the private candidate facts", "- Preferred pronouns: they/them" in FACTS.read_text())
        a52, a53 = row(52), row(53)
        check("the job is queued once more: no longer listed, attempts and should_apply untouched",
              a52["status"].startswith("answered: Preferred pronouns") and a52["attempts"] == 0 and a52["should_apply"] is True
              and 52 not in listed_ids(), str(a52))
        check("other listed jobs with the same question are queued too, uncharged",
              a53["status"].startswith("answered: Preferred pronouns") and a53["attempts"] == 1 and 53 not in listed_ids()
              and "job 53" in r.output, str(a53))
        check("jobs with other questions are untouched", 54 in listed_ids() and 51 not in listed_ids())
        check("an answered job is queued by the normal queue (and nothing else listed is)",
              {52, 53} <= {j.id for j in query.list_jobs_to_apply(s)} and not ({54, 55, 56, 57, 58} & {j.id for j in query.list_jobs_to_apply(s)}))
        check("an answered job is not read as a wall by the drop rules", blockers.permanent_reason_from_last_status(a52["status"]) is None)
        r = cli("needs", "answer", "52", "again")
        check("answering a job that is no longer listed is refused", r.exit_code != 0 and "not on the needs-you list" in r.output)

        r = cli("needs", "answer", "54", "I led it.", "--label", "Migration essay")
        check("--label overrides the question label", r.exit_code == 0 and "- Migration essay: I led it." in FACTS.read_text(), r.output)
        add_job(s, 61, last_status=needs_you.status_for(needs_you._make("question", "x", question=None), "Form has a mandatory field that is not in the candidate facts"))
        r = cli("needs", "answer", "61", "42")
        check("no question and no --label: asks for --label, saves nothing", r.exit_code != 0 and "--label" in r.output
              and "42" not in FACTS.read_text() and 61 in listed_ids(), r.output)
        before = FACTS.read_text()
        r = cli("needs", "answer", "58", "   ")
        check("an empty answer is refused", r.exit_code != 0 and FACTS.read_text() == before and 58 in listed_ids())
        add_job(s, 62, last_status=qst(Q_DOB))
        r = cli("needs", "answer", "62", "1999-01-01")
        check("jobo stores the text exactly as given (trimmed), never writes one itself",
              "- Date of birth: 1999-01-01\n" in FACTS.read_text())
        FACTS.write_text(facts_before)  # (the example persona was never touched)
        check("setup: the repo's personal.example is untouched", "Preferred pronouns" not in EXAMPLE_FACTS.read_text())

        print("  -- answer: the other kinds")
        r = cli("needs", "answer", "55", "whatever")
        check("a captcha cannot be answered: refused with the way out", r.exit_code != 0 and "captcha" in r.output
              and "needs applied 55" in r.output and "needs skip 55" in r.output and 55 in listed_ids(), r.output)
        r = cli("needs", "answer", "56", "maybe")
        check("a sent-check wants yes or no", r.exit_code != 0 and "yes" in r.output and 56 in listed_ids())
        before = FACTS.read_text()
        r = cli("needs", "answer", "56", "No")
        a = row(56)
        check("sent-check 'no': queued once more, uncharged, nothing saved to the facts",
              r.exit_code == 0 and a["status"].startswith("answered: not sent") and a["applied"] is False and a["attempts"] == 0
              and FACTS.read_text() == before and 56 not in listed_ids(), str(a))
        r = cli("needs", "answer", "60", "yes")
        a = row(60)
        check("sent-check 'yes': marked applied, never sent twice", r.exit_code == 0 and a["applied"] is True
              and a["status"].startswith("submitted") and 60 not in listed_ids() and 60 not in {j.id for j in query.list_jobs_to_apply(s, force=True)})
        r = cli("needs", "answer", "57", "signed in to Google")
        a = row(57)
        check("sign-in: the note stays on the job only, the job is queued once more, facts unchanged",
              r.exit_code == 0 and a["status"].startswith("answered: sign-in fixed") and "signed in to Google" in a["status"]
              and a["attempts"] == 0 and FACTS.read_text() == before and 57 not in listed_ids(), str(a))

        print("  -- skip / applied")
        r = cli("needs", "skip", "55")
        a = row(55)
        check("skip drops it for good (still counted as it was: attempts stay)",
              r.exit_code == 0 and a["should_apply"] is False and a["status"].startswith("skipped: user skipped it from the needs-you list")
              and a["attempts"] == 1 and a["outcome"] == "skipped_by_policy" and 55 not in listed_ids()
              and 55 not in {j.id for j in query.list_jobs_to_apply(s)})
        r = cli("needs", "skip", "55")
        check("skipping it again is refused", r.exit_code != 0 and "not on the needs-you list" in r.output)
        r = cli("needs", "applied", "58", "--on", "2026-12-01")
        a = row(58)
        check("applied --on: marked applied on that day", r.exit_code == 0 and a["applied"] is True
              and a["submitted_at"] == datetime(2026, 12, 1) and a["status"].startswith("submitted: by the user")
              and a["outcome"] == "submitted" and 58 not in listed_ids(), str(a))
        s2 = database.get_session()
        j = s2.get(JobModel, 58)
        info = module5_match.job_info(j)
        rows5 = [r5.id for r5 in applied_rows(s2)]
        check("reply tracking matches it: module5 job_info is not None and its query selects the job",
              info is not None and 58 in rows5 and info.id == 58, str(info))
        s2.close()
        check("an applied job is never queued again", 58 not in {j.id for j in query.list_jobs_to_apply(s, force=True)})
        add_job(s, 63, last_status=qst(Q_DOB))
        r = cli("needs", "applied", "63")
        a = row(63)
        check("applied without --on: now", r.exit_code == 0 and a["applied"] is True and abs(a["submitted_at"] - datetime.now()) < timedelta(minutes=2))
        add_job(s, 64, last_status=qst(Q_DOB))
        r = cli("needs", "applied", "64", "--on", (date.today() + timedelta(days=3)).isoformat())
        check("a future --on is refused", r.exit_code != 0 and "future" in r.output and 64 in listed_ids())
        r = cli("needs", "applied", "64", "--on", "yesterday")
        check("a malformed --on is refused", r.exit_code != 0 and "YYYY-MM-DD" in r.output)

        print("  -- every command refuses a job that is not on the list")
        for jid, label in ((59, "an ordinary stuck job"), (1, "a job that does not exist"), (52, "an answered job")):
            for args in (("answer", str(jid), "x"), ("skip", str(jid)), ("applied", str(jid))):
                r = cli("needs", *args)
                check(f"{args[0]} on {label}: refused, nothing changed", r.exit_code != 0 and "not on the needs-you list" in r.output)
        a59 = row(59)
        check("the ordinary stuck job is exactly as it was", a59["status"] == f"stuck:{ORDINARY}" and a59["attempts"] == 1 and a59["should_apply"] is True)
    finally:
        s.close()


# =============================================================================
def test_check():
    print("\n[6b] jobo needs check: closed listings leave the list (no model, no browser)")
    s = make_session()
    try:
        qst = needs_you.status_for(needs_you.need_for_outcome("stuck", Q_PRONOUNS), Q_PRONOUNS)
        add_job(s, 71, last_status=qst)
        add_job(s, 72, last_status=f"captcha_failed:{CAPTCHA_FAILED}", attempts=1)
        add_job(s, 73, last_status=sent_park.status_for("quota"))
        add_job(s, 74, last_status=qst)
        add_job(s, 75, last_status=qst, url="https://jobs.example.org/careers/75")  # not LinkedIn
        verdicts = {
            71: preflight.PreflightResult(True, 'page says "no longer accepting applications"', True),
            72: preflight.PreflightResult(False, "no closed marker found", True),
            73: preflight.PreflightResult(False, "http 429", False),
            74: preflight.PreflightResult(True, 'page says "this job is no longer available"', True),
        }
        calls: list[str] = []
        naps: list[float] = []

        def fake_check(url, **_):
            calls.append(url)
            return verdicts[int(url.rstrip("/").rsplit("/", 1)[-1])]

        with patch.object(preflight, "check_job_open", side_effect=fake_check), patch.object(needs_you, "_sleep", naps.append):
            res = needs_you.check(s, limit=2, pace=2.0)
        check("--limit N looks at no more than N listed jobs", res.looked_at == 2 and len(calls) == 2, str(calls))
        check("closed ones leave the list (closed, not applied, no longer wanted)",
              res.closed == (71, 74) and row(71)["closed"] is not None and row(71)["applied"] is False
              and row(71)["attempts"] == 0 and 71 not in listed_ids() and 74 not in listed_ids())
        check("it waits between requests, not before the first", naps == [2.0], str(naps))
        calls.clear()
        naps.clear()
        with patch.object(preflight, "check_job_open", side_effect=fake_check), patch.object(needs_you, "_sleep", naps.append):
            res = needs_you.check(s, pace=0)
        check("an open posting stays listed, untouched", res.still_open == 1 and 72 in listed_ids()
              and row(72)["status"].startswith("captcha_failed:") and row(72)["attempts"] == 1)
        check("an unreadable page is left alone", res.unknown == 1 and 73 in listed_ids())
        check("a non-LinkedIn job is never fetched and stays listed",
              res.skipped == 1 and 75 in listed_ids() and not any("75" in c for c in calls), str(calls))
        check("pace 0 means no waiting", naps == [])
        add_job(s, 76, last_status=qst)
        with patch.object(needs_you, "PACE_SEC", 0), patch.object(preflight, "check_job_open", side_effect=fake_check):
            verdicts[76] = verdicts[71]
            r = cli("needs", "check", "--limit", "10")
        check("the CLI prints the counts", r.exit_code == 0 and "Checked" in r.output and "1 closed" in r.output and "job 76" in r.output, r.output)
        check("closed jobs were never queued or retried by it", 76 not in {j.id for j in query.list_jobs_to_apply(s, force=True)})
    finally:
        s.close()


# =============================================================================
def test_misc():
    print("\n[7] run report, pipeline stage, parallel workers")
    st = needs_you.status_for(needs_you.need_for_outcome("stuck", Q_DOB), Q_DOB)
    check("run-report files a listed job under one needs_g signature", signature_for(st, "Fabrikam") == "parked:needs_you"
          and _RULE_BUCKET["parked:needs_you"] == "needs_g")
    check("... also when the wall words would match another rule", signature_for(needs_you.status_for(needs_you.need_for_outcome("stuck", BOT_WALL), BOT_WALL)) == "parked:needs_you")
    check("the older markers keep their own signatures", signature_for(address_wall.status_for(Q_POSTAL)) == "personal:address"
          and signature_for(sent_park.status_for("x")) == "parked:may_have_been_sent")
    script = (REPO / "scripts" / "daily_pipeline.sh").read_text()
    check("daily_pipeline.sh runs `needs check` as a non-fatal stage with no message", 'run_stage "needs_check" needs check || true' in script
          and "notify" not in script.split("Stage 1d")[1].split("Stage 2:")[0])
    check("the README documents the commands", "jobo needs answer JOB" in (REPO / "README.md").read_text())
    from module4 import parallel

    with patch.dict(os.environ, {"JOBO_APPLY_RUN_ID": "r1", "JOBO_APPLY_WORKER": "li", "JOBO_APPLY_ROLE": parallel.ROLE_LINKEDIN,
                                 "JOBO_APPLY_NAMED_IDS": "7, 9,x"}), \
         patch.object(parallel.apply_queue, "ApplyQueue", lambda run_id: object()):
        w = parallel.Worker.from_env()
    check("a parallel worker learns which jobs were named", w.named_ids == frozenset({7, 9}), str(w.named_ids))


def main() -> int:
    """Entrypoint. The isolated regression runner imports this module and calls main()."""
    print("the needs-you list")
    for t in (test_classification, test_queue_and_plan, test_runner_fresh, test_runner_stored, test_answers, test_cli, test_check, test_misc):
        t()
    total = PASS + FAIL
    print(f"\n{PASS}/{total} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
