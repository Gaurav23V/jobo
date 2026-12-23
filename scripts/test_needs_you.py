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
os.environ.pop("JOBO_EMAIL_APPLY", None)

from click.testing import CliRunner  # noqa: E402

import bw_test_support  # noqa: E402,F401  (stub bw only: the apply preflight asks Bitwarden for its status)
import main as jobo_main  # noqa: E402
from db import database  # noqa: E402
from db.models import JobModel  # noqa: E402
from module4 import (  # noqa: E402
    address_wall, agent_driver, apply_queue, blockers, captcha_walls, circuit_breaker, google_forms,
    identity_walls, needs_you, parallel, plan, preflight, prompts_tools, query, runner, sent_park,
)
from module3 import persist as m3persist, query as m3query  # noqa: E402
from module4.guards import fact_guard  # noqa: E402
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
SIGNIN_BW = "needs an account password: careers.fabrikam.example (Bitwarden is locked)"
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
        module3_cover_pdf_path=str(FAKE_PDF),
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
    real_breaker = kw.pop("real_breaker", False)  # use circuit_breaker as it is (its state file is patched by the caller)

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
        tripped = kw.pop("tripped", None)
        if not real_breaker:
            st.enter_context(patch.object(runner.circuit_breaker, "is_tripped", return_value=tripped))
            st.enter_context(patch.object(runner.circuit_breaker, "record_failure",
                                          side_effect=lambda *a, **k: breaker_failures.append(a)))
        st.enter_context(patch.object(runner.submission_audit, "write_audit_record"))
        st.enter_context(patch.object(runner.google_forms, "page_urls", return_value=[]))
        st.enter_context(patch.object(runner.google_forms, "browser_signed_in", return_value=False))
        st.enter_context(patch.object(runner.opencode_driver, "run_apply_agent", side_effect=fake_agent))
        st.enter_context(patch.object(runner.opencode_driver, "preflight_problem", return_value=None))
        st.enter_context(patch.object(runner.constants, "apply_delay_seconds", return_value=0))
        st.enter_context(patch.object(runner.constants, "delay_jitter_seconds", return_value=0))
        st.enter_context(patch.object(runner.constants, "max_jobs_per_run", return_value=0))
        result = runner.run_module4(session, **kw)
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
        ("a password the vault could not give (Bitwarden locked)", SIGNIN_BW, needs_you.SIGNIN),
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
            18: ("Bitwarden locked", "stuck", SIGNIN_BW + " [model: m]", "signin"),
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
        n18 = needs_you.need_for_status(row(18)["status"])
        check("the Bitwarden-locked job keeps its plain reason in the stored status",
              n18 is not None and "Bitwarden is locked" in n18.reason and "Bitwarden" in n18.needed, str(row(18)))
        check("the run counts them as needs_you, not failed", result.needs_you == 8 and result.failed == 0 and result.dropped == 0,
              f"needs_you={result.needs_you} failed={result.failed} dropped={result.dropped}")
        check("the breaker is told about the captcha / bot-wall verdicts (host failures) and about nothing else",
              sorted(a[1] for a in result.breaker_failures) == [14, 15], str(result.breaker_failures))
        check("the run details say NEEDS YOU with the reason",
              sum("NEEDS YOU" in d for d in result.details) == 8 and any("Preferred pronouns" in d for d in result.details))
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
        with patch.object(google_forms, "browser_signed_in", return_value=True) as rel:
            result = run_with(s, {})
        check("a Google park is not released by a signed-in browser any more (the browser is never asked)",
              43 not in result.spawned and rel.call_count == 0 and not hasattr(google_forms, "release_reason"))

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
    guard = fact_guard
    block = lambda: guard.check_tool_call("browser_type", {"ref": "e1", "text": pin}, lambda r: "textbox Pin Code")  # noqa: E731
    check("BEFORE: made_up_values refuses the postal code", made_up_values.refusal("Pin Code", pin, personal.candidate_facts()) == "postal")
    check("BEFORE: the agent driver's NEED_FIELD guard refuses it", bool(refuse()))
    check("BEFORE: the type_text guard refuses it", bool(block()))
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
    check("AFTER: the type_text guard allows it", block() is None)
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
         patch.object(runner.opencode_driver, "run_apply_agent", side_effect=AssertionError("model used")):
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
    check("daily_pipeline.sh runs `needs check --limit 25` as a non-fatal stage with no message", 'run_stage "needs_check" needs check --limit 25 || true' in script
          and "notify" not in script.split("Stage 1d")[1].split("Stage 2:")[0])
    check("the README documents the commands", "jobo needs answer JOB" in (REPO / "README.md").read_text())
    from module4 import parallel

    with patch.dict(os.environ, {"JOBO_APPLY_RUN_ID": "r1", "JOBO_APPLY_WORKER": "li", "JOBO_APPLY_ROLE": parallel.ROLE_LINKEDIN,
                                 "JOBO_APPLY_NAMED_IDS": "7, 9,x"}), \
         patch.object(parallel.apply_queue, "ApplyQueue", lambda run_id: object()):
        w = parallel.Worker.from_env()
    check("a parallel worker learns which jobs were named", w.named_ids == frozenset({7, 9}), str(w.named_ids))


# =============================================================================
# Round 1 of the review
# =============================================================================
# (status, detail): an outage or a rate limit, not a bot check -> neither listed nor dropped
OUTAGES = [
    ("stuck", "Cloudflare error 522: connection timed out reaching the origin"),
    ("stuck", "Cloudflare 503 Service Unavailable on the apply page, try again later"),
    ("stuck", "The page behind Cloudflare timed out three times"),
    ("stuck", "Cloudflare returned HTTP 524 for the application form"),
    ("stuck", "Cloudflare returned 502"),
    ("stuck", "Cloudflare 502"),
    ("stuck", "got a 503 from Cloudflare"),
    ("stuck", "apply page returned 504 behind Cloudflare"),
    ("stuck", "Cloudflare Ray ID error page 520"),
    ("stuck", "Cloudflare Error 520: Web server is returning an unknown error"),
    ("stuck", "Cloudflare status 502 Bad Gateway for the form"),
    ("stuck", "ERR_CONNECTION_TIMED_OUT (behind Cloudflare)"),
    ("stuck", "net::ERR_TIMED_OUT while loading the Cloudflare-hosted form"),
    ("stuck", "Cloudflare rate limit hit: too many requests, try again later"),
    ("captcha_failed", "Cloudflare error 522: connection timed out reaching the origin"),
    ("captcha_failed", "rate limit exceeded, try again in 10 minutes"),
    ("captcha_failed", "Too many requests: HTTP 429, try again in 5 minutes"),
    ("captcha_wall", "Cloudflare 503 Service Unavailable, try again later"),
]
# (status, detail): a bot check the agent cannot pass -> listed as a captcha, never dropped
BOT_CHECKS = [
    ("stuck", BOT_WALL),
    ("stuck", "Cloudflare Turnstile checkbox never completes; bot protection blocks the form"),
    ("stuck", "Cloudflare Turnstile widget errors out (600010) and never issues a token"),
    ("stuck", "Cloudflare Turnstile stuck for 500 seconds without a token"),
    ("stuck", "Cloudflare bot protection on job 512 board page"),
    ("stuck", "Cloudflare Turnstile checkbox loops on job 512 for 500 seconds"),
    ("stuck", "Cloudflare verification challenge (job 503) never finishes"),
    ("stuck", "Cloudflare is temporarily blocking this browser"),
    ("stuck", "Turnstile challenge failed, verification timed out"),
    ("stuck", "Cloudflare asks to verify you are human and the check times out"),
    ("captcha_failed", "Cloudflare Turnstile challenge failed, verification timed out"),
    ("captcha_failed", CAPTCHA_FAILED),
    ("captcha_failed", "Cloudflare bot protection is temporarily rejecting every attempt"),
]


def test_run_wide_and_breaker():
    print("\n[8] circuit breaker: only a captcha / bot wall counts, uncharged either way")
    s = make_session()
    state = TMP / "breaker.json"
    try:
        with patch.object(circuit_breaker, "STATE_PATH", state):
            host = "https://careers.contoso.example/job"
            for jid in (501, 502, 503):
                add_job(s, jid, url=f"{host}/{jid}")
            wall = "Cloudflare Turnstile widget errors out (600010) and never issues a token"
            result = run_with(s, {i: Outcome(status="stuck", detail=wall) for i in (501, 502, 503)}, real_breaker=True)
            check("3 jobs on one host with bot-wall verdicts: the breaker trips, as on base", circuit_breaker.is_tripped(f"{host}/1") is not None,
                  str(circuit_breaker._load()))
            check("the first two (agent ran) are listed as captcha, uncharged, still wanted",
                  all(needs_you.need_for_status(row(i)["status"]).kind == "captcha" and row(i)["attempts"] == 0
                      and row(i)["should_apply"] is True for i in (501, 502)), str([row(i) for i in (501, 502)]))
            check("the third met the tripped breaker before any agent: dropped like on base",
                  result.circuit_broken == 1 and row(503)["should_apply"] is False and result.spawned == [501, 502], str(result.spawned))
            s.query(JobModel).delete()
            s.commit()
            qhost = "https://careers.fabrikam.example/job"
            for jid in (511, 512, 513):
                add_job(s, jid, url=f"{qhost}/{jid}")
            hard = "Fabrikam portal requires Date of Birth, which is not in the candidate facts; the portal is broken"
            run_with(s, {i: Outcome(status="stuck", detail=hard) for i in (511, 512, 513)}, real_breaker=True)
            check("a question verdict (even with a hard-failure phrase) is listed but never counted by the breaker",
                  all(needs_you.need_for_status(row(i)["status"]).kind == "question" and row(i)["attempts"] == 0 for i in (511, 512, 513))
                  and circuit_breaker.is_tripped(f"{qhost}/1") is None and qhost.split("/")[2] not in circuit_breaker._load(),
                  str(circuit_breaker._load()))
    finally:
        s.close()


def test_health():
    print("\n[9] run health: a run that lists most of its jobs and sends nothing is DEGRADED")
    R = runner.Module4Result
    check("3 of 4 tried listed, nothing submitted -> DEGRADED, names the list",
          (v := runner.health_verdict(R(attempted=4, needs_you_new=3))).label == "DEGRADED" and any("jobo needs" in r for r in v.reasons), str(v))
    check("exactly half is DEGRADED (same ratio as the failure rule)", runner.health_verdict(R(attempted=4, needs_you_new=2)).label == "DEGRADED")
    check("1 of 4 listed is healthy", runner.health_verdict(R(attempted=4, needs_you_new=1)).healthy)
    check("most listed but one submitted is healthy", runner.health_verdict(R(attempted=4, submitted=1, needs_you_new=3)).healthy)
    check("held jobs alone (no agent ran) never degrade a run", runner.health_verdict(R(attempted=0, needs_you=6)).healthy)
    s = make_session()
    try:
        for jid in (521, 522, 523, 524):
            add_job(s, jid, url=f"https://jobs{jid}.example.org/apply")
        result = run_with(s, {521: Outcome(status="stuck", detail=Q_PRONOUNS), 522: Outcome(status="stuck", detail=Q_DOB),
                              523: Outcome(status="captcha_failed", detail=CAPTCHA_FAILED), 524: Outcome(status="stuck", detail=ORDINARY)})
        check("end to end: 3 of 4 listed, none sent -> DEGRADED and the counters agree",
              result.needs_you_new == 3 and result.attempted == 4 and runner.health_verdict(result).label == "DEGRADED",
              f"{result.needs_you_new} {result.attempted}")
        result = run_with(s, {524: Outcome(status="stuck", detail=ORDINARY)})
        check("the next run does not touch the listed ones (only the ordinary failure is retried): nothing newly listed, no needs-you health reason",
              result.spawned == [524] and result.needs_you_new == 0
              and not any("jobo needs" in r for r in runner.health_verdict(result).reasons),
              f"{result.spawned} {result.needs_you_new}")
    finally:
        s.close()


def test_skip_is_final():
    print("\n[10] `jobo needs skip` is final: triage --force leaves it alone")
    from module3 import runner as m3runner
    from module3.schema import FitDecisionOutput

    s = make_session()
    try:
        qst = needs_you.status_for(needs_you.need_for_outcome("stuck", Q_PRONOUNS), Q_PRONOUNS)
        add_job(s, 701, last_status=qst)
        add_job(s, 702, last_status="skipped: an old note from before it was wanted again", attempts=0)  # still wants an application
        add_job(s, 703, last_status=f"stuck:{ORDINARY}")
        for jid in (701, 702, 703):
            s.get(JobModel, jid).module3_fit_score = 2
        s.commit()
        needs_you.skip(s, 701)
        j = s.get(JobModel, 701)
        check("skip stores skipped: and drops the job", j.module4_last_status.startswith("skipped:") and j.should_apply is False)
        s.expire_all()
        ids = [x.id for x in m3query.list_jobs_for_module3(s, force=True)]
        check("triage --force does not list the skipped job; a still-eligible job with an old skipped: status is listed",
              701 not in ids and {702, 703} <= set(ids), str(ids))
        check("--force --job-id (a deliberate override) still lists it", [x.id for x in m3query.list_jobs_for_module3(s, force=True, job_id=701)] == [701])
        check("non-forced triage never listed it (already scored)", 701 not in [x.id for x in m3query.list_jobs_for_module3(s)])

        calls: list[str] = []

        def fake_fit(**kw):
            calls.append(kw.get("user_text", "")[:40])
            return FitDecisionOutput(fit_score=5, reasoning="stub", highlighted_project_names=[])

        open_pf = type("Pf", (), {"should_skip": False, "reason": "open", "closed": False})()
        with patch.object(m3runner.llm, "generate_structured", side_effect=fake_fit), \
                patch.object(m3runner.preflight, "check_job_open", return_value=open_pf):
            r = m3runner.run_module3(s, force=True, min_score=99)
        s.expire_all()
        check("stubbed model: the skipped job is not re-scored, the eligible old-skipped job is",
              s.get(JobModel, 701).module3_fit_score == 2 and s.get(JobModel, 702).module3_fit_score == 5
              and s.get(JobModel, 703).module3_fit_score == 5 and len(calls) == 2 and r.attempted == 2, f"{calls} {r.attempted}")
        j701 = s.get(JobModel, 701)
        m3persist.apply_phase1_fit(s, j701, fit_score=5, reasoning="x", highlighted_projects_json="[]", should_apply=True, dry_run=False)
        s.expire_all()
        check("even a verdict for it (force --job-id) cannot re-enable a skipped job", s.get(JobModel, 701).should_apply is False)
        j702 = s.get(JobModel, 702)
        j702.should_apply = True  # the re-score above ran with a failing score; wanted again
        s.commit()
        m3persist.apply_phase1_fit(s, j702, fit_score=5, reasoning="x", highlighted_projects_json="[]", should_apply=True, dry_run=False)
        s.expire_all()
        check("a row that still wants an application is scored as usual despite its old status", s.get(JobModel, 702).should_apply is True)
        check("the photo-rule skip (GHO-60) is final too", blockers.PHOTO_SKIP_STATUS.startswith("skipped:"))
    finally:
        s.close()


def test_triage_null_status():
    print("\n[10b] triage --force keeps never-attempted jobs (a NULL status must not drop a row)")
    s = make_session()
    try:
        add_job(s, 1, last_status=None, should_apply=False)
        add_job(s, 2, last_status=None, should_apply=True)
        add_job(s, 3, last_status="skipped: x", should_apply=False)
        add_job(s, 4, last_status="stuck: y", should_apply=False)
        s.query(JobModel).filter(JobModel.id != 2).update({JobModel.module3_fit_score: 2})
        s.query(JobModel).filter(JobModel.id == 2).update({JobModel.module3_fit_score: None})
        s.commit()
        s.expire_all()
        got = [j.id for j in m3query.list_jobs_for_module3(s, force=True)]
        check("plain --force re-scores jobs without a status: [1, 2, 4] (only the skipped one is left out)", got == [1, 2, 4], str(got))
        got = [j.id for j in m3query.list_jobs_for_module3(s)]
        check("without --force the old rule holds (only the unscored job): [2]", got == [2], str(got))
        got = [j.id for j in m3query.list_jobs_for_module3(s, force=True, job_id=3)]
        check("--force --job-id still reaches the skipped job", got == [3], str(got))
        s.query(JobModel).filter(JobModel.id == 4).update({JobModel.should_apply: None})
        s.query(JobModel).filter(JobModel.id == 3).update({JobModel.should_apply: None})
        s.commit()
        s.expire_all()
        got = [j.id for j in m3query.list_jobs_for_module3(s, force=True)]
        check("a NULL should_apply counts as off: the skipped job stays out, the others stay in", got == [1, 2, 4], str(got))
    finally:
        s.close()


def test_detail_and_hints():
    print("\n[11] `jobo needs` shows the agent's words; the reason hint survives store and read-back")
    s = make_session()
    try:
        long_detail = "Fabrikam requires \"Preferred pronouns\", which is not in the candidate facts. " + "x" * 400
        add_job(s, 801, last_status=needs_you.status_for(needs_you.need_for_outcome("stuck", long_detail), long_detail))
        add_job(s, 802, last_status=needs_you.status_for(needs_you.need_for_outcome("stuck", BOT_WALL), BOT_WALL))
        add_job(s, 803, last_status=needs_you.status_for(needs_you.need_for_outcome("stuck", SIGNIN_GOOGLE), SIGNIN_GOOGLE))
        add_job(s, 804, last_status=sent_park.status_for("the model ran out of usage after a click on Submit"))
        add_job(s, 805, last_status=captcha_walls.status_for("fabrikam.icims.com", GATE_WALL))
        add_job(s, 806, last_status=f"stuck:{SIGNIN_PW}", attempts=1)
        add_job(s, 807, last_status=address_wall.status_for(Q_POSTAL))
        out = cli("needs").output
        blocks = out.split("\n\n")
        have = {int(b.split("job ")[1].split(":")[0]): b for b in blocks if b.startswith("[")}
        check("every kind has a detail: line (the agent's own words)", all("    detail: " in have[i] for i in have) and len(have) == 7,
              str({i: "detail:" in have[i] for i in have}))
        line = next(ln for ln in have[801].splitlines() if ln.startswith("    detail:"))
        check("a long detail is cut to about 200 characters", 150 < len(line) - len("    detail: ") <= 200 and line.endswith("…"), str(len(line)))
        check("the agent's words are quoted (sent-check and gate park too)", "ran out of usage after a click" in have[804]
              and "hCaptcha image challenge" in have[805])
        n = needs_you.need_for_outcome("stuck", BOT_WALL)
        check("bot-protection hint is in the reason", "(bot protection)" in n.reason)
        back = needs_you.need_for_status(row(802)["status"])
        check("... and survives store and read-back", back.reason == n.reason and back.why == "bot protection", back.reason)
        check("... and shows in the list", "(bot protection)" in have[802], have[802])
        g = needs_you.need_for_outcome("stuck", SIGNIN_GOOGLE)
        gb = needs_you.need_for_status(row(803)["status"])
        check("the Google Form hint survives the same way", "(a Google Form behind Google sign-in)" in g.reason and gb.reason == g.reason
              and "(a Google Form behind Google sign-in)" in have[803], gb.reason)
        check("a stored needs_you:signin for a Google Form links to the form, not the job page",
              (gb.link or "").startswith("https://docs.google.com/forms/d/e/") and "link:   https://docs.google.com/forms/d/e/" in have[803]
              and needs_you.need_for_status(row(806)["status"], "https://www.linkedin.com/jobs/view/806/").link.endswith("/806/"), str(gb.link))
        check("the hint is encoded in the stored status itself, still one prefix", row(802)["status"].startswith("needs_you:captcha (bot protection) |"),
              row(802)["status"][:60])
        check("a hint cannot break the stored format", needs_you.need_for_status(
            needs_you.status_for(needs_you._make("captcha", "d", why="a (b) | c"), "d")).kind == "captcha")
        check("--json carries detail and why", all("detail" in d and "why" in d for d in json.loads(cli("needs", "--json").output)))
    finally:
        s.close()


def test_answer_values():
    print("\n[12] a saved address is allowed as a WHOLE answer or comma part; other values stay refused")
    mv = made_up_values
    base = FACTS.read_text()
    s = make_session()
    try:
        add_job(s, 901, last_status=needs_you.status_for(needs_you.need_for_outcome("stuck", Q_POSTAL), Q_POSTAL))
        r = cli("needs", "answer", "901", "12 Rose Street, Springfield 560001", "--label", "Address")
        check("answer saved under --label Address", r.exit_code == 0 and "- Address: 12 Rose Street, Springfield 560001" in FACTS.read_text(), r.output)
        facts = personal.candidate_facts() + "\n" + json.dumps(personal.candidate())
        guard = fact_guard

        def both(label, value):
            """(made_up_values verdict, type_text guard blocked?) for one value."""
            return (mv.refusal(label, value, facts),
                    guard.check_tool_call("browser_type", {"ref": "e1", "text": value}, lambda r: f"textbox {label}") is not None)

        for label, value, ok in [
            ("Address Line 1", "12 Rose Street", True), ("Street address", "12 rose   street", True),
            ("Address", "12 Rose Street, Springfield 560001", True),
            ("City / Postal Code", "Springfield 560001", False),  # not postcode-shaped: only the code goes in a postal field
            ("Postal Code", "560001", True), ("Pin Code", "560001", True),
            ("Postal Code", "560002", False), ("Pin Code", "560", False), ("Postal Code", "5600", False),
            ("Address Line 1", "99 Rose Street", False), ("Address Line 1", "98765 Elm Road", False),
            ("Postal Code", "1", False), ("Zip", "Rose", False), ("Address Line 1", "Rose Street", True),
        ]:
            got = both(label, value)
            check(f"{label!r} <- {value!r}: {'allowed' if ok else 'refused'} by both guards", (got[0] == "") == ok and (not got[1]) == ok, str(got))
        check("a different postal code is refused with the postal reason", mv.refusal("Postal Code", "560002", facts) == "postal")
        check("fragments under 4 characters never match an answer", not mv.entered_from_answers("1", facts) and not mv.entered_from_answers("560", facts, postal=True))
        check("a code in an answer is NOT accepted as a substring (shape rule is last-words only)",
              not mv.entered_from_answers("56000", facts, postal=True) and not mv.entered_from_answers("rose", facts))
        check("the postal-code shortcut applies to postal fields only (address fields need a whole part)",
              not mv.entered_from_answers("560001", facts) and mv.entered_from_answers("560001", facts, postal=True))

        print("  -- only address-labelled answers can feed a postal or street field (review round 2)")
        for label, answer in (("Expected CTC", "1800000"), ("Phone", "9876543210"), ("Graduation year", "1998"),
                              ("City", "Bangalore"), ("Notice period", "2 months, serving")):
            personal.save_answer(label, answer)
        facts3 = personal.candidate_facts() + "\n" + json.dumps(personal.candidate())
        for label, value, ok in [
            ("Pin Code", "Bangalore", False), ("Pin Code", "1800000", False), ("Postal Code", "9876543210", False),
            ("Zip", "1998", False), ("Pin Code", "12 Rose Street", False), ("Postal Code", "Springfield 560001", False),
            ("Pin Code", "560001", True), ("Postal Code", "560002", False), ("Postal Code", "560", False),
            ("Address Line 1", "12 Rose Street", True), ("Street address", "12 Rose Street, Springfield 560001", True),
            ("Address Line 1", "1998 Rose Street", False), ("Address Line 1", "9876543210", False),
            ("Address Line 1", "Bangalore", True),  # no number in it: the street rule never refused a plain word
            ("Address Line 1", "1800000 Rose Street", False),
        ]:
            got = (mv.refusal(label, value, facts3),
                   guard.check_tool_call("browser_type", {"ref": "e1", "text": value}, lambda r, lb=label: f"textbox {lb}") is not None)
            check(f"{label!r} <- {value!r}: {'allowed' if ok else 'refused'} by both guards with pay, phone, year and city answers saved",
                  (got[0] == "") == ok and (not got[1]) == ok, str(got))
        plain = "Candidate facts:\n- PIN code: 110001\n- Expected salary: 1800000\n"
        with_answers = plain + "\nAnswers you gave jobo (jobo needs answer; reuse them on any form):\n- Expected CTC: 2200000\n- Phone: 9876543210\n"
        check("a postal line in the plain facts still allows its code, but an answer's digits never pass as a code",
              mv.refusal("Pin Code", "110001", with_answers) == "" and mv.refusal("Pin Code", "2200000", with_answers) == "postal"
              and mv.refusal("Pin Code", "9876543210", with_answers) == "postal")
        check("... and a number that is only in an answer is not a known street number either",
              mv.refusal("Address Line 1", "2200000 Elm Road", with_answers) == "address")
        check("postcode shapes: digits, UK, Canada, NL, hyphenated; not words, not 11+ characters",
              all(mv._looks_like_postcode(v) for v in ("560001", "sw1a 1aa", "k1a 0b1", "1234 ab", "12345-6789", "101"))
              and not any(mv._looks_like_postcode(v) for v in ("bangalore", "12 rose street", "12345678901", "56", "rose 12 street")))
        check("an address answer whose label names a postal code works the same (label 'PIN code')",
              mv.refusal("Pin Code", "560009", "Answers you gave jobo (x):\n- PIN code: 560009\n") == "")
        check("given_answers reads the header the CLI writes", personal.ANSWERS_HEADER.startswith(mv.ANSWERS_HEADER_PREFIX)
              and mv.given_answers(facts) == ["12 Rose Street, Springfield 560001"], str(mv.given_answers(facts)))
        personal.save_answer("Mailing address", "line one, part a\nline two")
        facts2 = personal.candidate_facts()
        check("a multi-line address answer: each line / comma part is a whole part, a line cut in the middle is not",
              mv.entered_from_answers("line two", facts2) and mv.entered_from_answers("part a", facts2)
              and not mv.entered_from_answers("line one, part", facts2), str(mv.given_answers(facts2)))
        FACTS.write_text(base)
        check("without the block the old rule holds (a bare address is refused)", mv.refusal("Postal Code", "560001", personal.candidate_facts()) == "postal")
    finally:
        FACTS.write_text(base)
        s.close()


def test_cloudflare_outage():
    print("\n[13] outage vs bot check: an outage page or rate limit is an ordinary retry, a bot check is listed")
    for st, d in OUTAGES:
        check(f"outage, not listed and not dropped: {st}: {d[:56]}",
              needs_you.need_for_outcome(st, d) is None and blockers.permanent_reason(st, d) is None
              and not blockers.bot_wall(d) and blockers.site_outage(d))
    for st, d in BOT_CHECKS:
        n = needs_you.need_for_outcome(st, d)
        check(f"bot check, listed as a captcha: {st}: {d[:56]}",
              n is not None and n.kind == "captcha" and blockers.permanent_reason(st, d) is None and not blockers.site_outage(d))
    check("a number alone is an outage, unless the detail says it is a bot check",
          blockers.site_outage("Cloudflare 502") and blockers.site_outage("got a 429 from the site")
          and not blockers.site_outage("Cloudflare bot protection on job 512 board page; 500 seconds; 503 jobs listed")
          and not blockers.site_outage("Turnstile stuck for 500 seconds"))
    s = make_session()
    try:
        for jid in (951, 952, 953, 954):
            add_job(s, jid, url=f"https://jobs{jid}.example.org/apply")
        run_with(s, {951: Outcome(status="stuck", detail=OUTAGES[0][1]), 952: Outcome(status="stuck", detail=BOT_WALL),
                              953: Outcome(status="captcha_failed", detail="rate limit exceeded, try again in 10 minutes"),
                              954: Outcome(status="captcha_failed", detail="Cloudflare Turnstile challenge failed, verification timed out")})
        check("runner: an outage is charged once and retried later (not listed, not dropped)",
              row(951)["attempts"] == 1 and row(951)["should_apply"] is True and not needs_you.is_listed(row(951)["status"]), str(row(951)))
        check("runner: a captcha_failed that is a rate limit is the ordinary CHARGED retry too (attempt 1, still wanted)",
              row(953)["attempts"] == 1 and row(953)["should_apply"] is True and not needs_you.is_listed(row(953)["status"]), str(row(953)))
        check("runner: a genuine bot wall and a failed challenge are listed, uncharged",
              all(row(i)["attempts"] == 0 and needs_you.need_for_status(row(i)["status"]).kind == "captcha" for i in (952, 954)))
    finally:
        s.close()


def test_named_and_requeue():
    print("\n[14] named ids reach listed jobs; an answered job that hits the question again")
    s = make_session()
    try:
        qst = needs_you.status_for(needs_you.need_for_outcome("stuck", Q_PRONOUNS), Q_PRONOUNS)
        for jid in (601, 602, 603):
            add_job(s, jid, last_status=qst)
        check("query: --job-ids names reach listed jobs", {j.id for j in query.list_jobs_to_apply(s, job_ids=[601, 602])} == {601, 602})
        check("query: without names they stay out", not ({601, 602, 603} & {j.id for j in query.list_jobs_to_apply(s)}))
        check("query: a named list restricts the result", {j.id for j in query.list_jobs_to_apply(s, job_ids=[603])} == {603})
        # a parallel worker whose run was told 601 by name
        q = apply_queue.ApplyQueue("needs-named", path=TMP / "named_queue.sqlite")
        q.create_run([(601, "Co601"), (602, "Co602")])
        q.register_worker("li", parallel.ROLE_LINKEDIN, None, None)
        w = parallel.Worker("li", parallel.ROLE_LINKEDIN, q, form_workers=0, poll_sec=0.02, named_ids=frozenset({601}))
        ok = Outcome(status="submitted", detail="confirmation page")
        result = run_with(s, {601: ok}, worker=w)
        check("parallel worker: the NAMED listed job reaches the agent, the unnamed listed one in the same queue is held, uncharged",
              result.spawned == [601] and row(601)["applied"] is True and needs_you.is_listed(row(602)["status"])
              and row(602)["attempts"] == 0 and result.needs_you == 1, f"{result.spawned} {result.needs_you} {row(602)}")
        env = {"JOBO_APPLY_RUN_ID": "r1", "JOBO_APPLY_WORKER": "li", "JOBO_APPLY_ROLE": parallel.ROLE_LINKEDIN}
        with patch.dict(os.environ, {**env, "JOBO_APPLY_NAMED_IDS": "601,603"}), patch.object(parallel.apply_queue, "ApplyQueue", lambda run_id: object()):
            check("the worker process reads the ids the coordinator exports", parallel.Worker.from_env().named_ids == frozenset({601, 603}))
        seen: dict = {}

        class _Stop(Exception):
            pass

        def spy_list(session, **kw):
            seen.update(kw)
            raise _Stop

        with patch.object(parallel.query, "list_jobs_to_apply", side_effect=spy_list), \
             patch.object(runner, "apply_preflight", return_value=True):
            try:
                parallel.run_parallel(s, form_workers=2, job_ids=[601, 602])
            except _Stop:
                pass
        check("run_parallel --job-ids hands the NAMED ids to the queue query (so a listed job is not filtered out first)",
              seen.get("job_ids") == [601, 602], str(seen))
        src = (REPO / "module4" / "parallel.py").read_text()
        check("the coordinator exports --job-id and --job-ids to its workers", 'JOBO_APPLY_NAMED_IDS=",".join(' in src and "job_ids or []" in src)

        print("  -- answered, the same question again")
        s.query(JobModel).delete()
        s.commit()
        add_job(s, 611, url="https://jobs611.example.org/apply", last_status=qst)
        r = cli("needs", "answer", "611", "she/her")
        check("answered: queued once more", r.exit_code == 0 and needs_you.is_answered(row(611)["status"]) and row(611)["attempts"] == 0)
        result = run_with(s, {611: Outcome(status="stuck", detail=Q_PRONOUNS)})
        check("the agent hits the same question: listed again, uncharged", result.spawned == [611] and needs_you.is_listed(row(611)["status"])
              and row(611)["attempts"] == 0 and row(611)["should_apply"] is True and result.needs_you == 1, str(row(611)))
        result = run_with(s, {})
        check("the next run does NOT run it again (not queued, still uncharged)", result.spawned == [] and result.attempted == 0
              and needs_you.is_listed(row(611)["status"]) and row(611)["attempts"] == 0)
    finally:
        s.close()


def test_prompts_wording():
    print("\n[15] the agent prompt says how to report a question the facts cannot answer")
    import re as _re

    def flat(t):
        return _re.sub(r"\s+", " ", t)

    for name, text in (("prompts_tools.py", prompts_tools.system_prompt()),):
        f = flat(text)
        check(f"{name}: a required question the facts cannot answer is left empty and reported with its exact text",
              'requires "<the exact question text>", which is not in the candidate facts' in f, "")
        check(f"{name}: never guess, never an option that is not true", "never pick an option that is not true" in f.lower())
        check(f"{name}: the 'Answers you gave jobo' lines are the person's own answers", "Answers you gave jobo" in f)
        check(f"{name}: the old address/postal wording is still there", "no postal/PIN/ZIP code" in f)
    check("what the prompt tells the agent to write is what the list reads back as a question",
          needs_you.need_for_outcome("stuck", 'Acme Greenhouse requires "Preferred pronouns", which is not in the candidate facts').question == "Preferred pronouns")


def test_save_answer_file():
    print("\n[16] save_answer: private temp file, unique name, live file's mode")
    base = FACTS.read_text()
    seen: list[tuple[str, int]] = []
    real_replace = os.replace

    def spy(src, dst):
        seen.append((str(src), stat.S_IMODE(os.stat(src).st_mode)))
        return real_replace(src, dst)

    try:
        FACTS.chmod(0o644)
        with patch.object(os, "replace", spy):
            personal.save_answer("Mode check", "x1")
        check("the temp file was created 0600 (before it took the live file's mode: 0644 here, so chmod ran after)",
              len(seen) == 1 and seen[0][1] == 0o644 and stat.S_IMODE(FACTS.stat().st_mode) == 0o644, str(seen))
        seen.clear()
        FACTS.chmod(0o640)
        modes: list[int] = []
        real_chmod = os.chmod

        def chmod_spy(path, mode, *a, **k):
            modes.append(stat.S_IMODE(os.stat(path).st_mode))  # the mode it had BEFORE the chmod
            return real_chmod(path, mode, *a, **k)

        with patch.object(os, "chmod", chmod_spy):
            personal.save_answer("Mode check", "x2")
        check("before the chmod the temp file is owner-only (0600): never readable by others, not even briefly",
              modes and modes[0] == 0o600 and stat.S_IMODE(FACTS.stat().st_mode) == 0o640, str(modes))
        names = set()
        orig_mkstemp = tempfile.mkstemp

        def mk(*a, **k):
            fd, name = orig_mkstemp(*a, **k)
            names.add(name)
            return fd, name

        with patch.object(tempfile, "mkstemp", mk):
            personal.save_answer("Mode check", "x3")
            personal.save_answer("Mode check 2", "x4")
        check("each write uses its own unique temp name next to the file, and none is left behind",
              len(names) == 2 and all(Path(n).parent == PERSONAL for n in names) and not [p for p in PERSONAL.iterdir() if p.name.endswith(".tmp")],
              str(names))
        stale = PERSONAL / f".{FACTS.name}.tmp"
        stale.write_text("stale from an old crash")
        personal.save_answer("Mode check", "x5")
        check("a leftover fixed-name temp file from the old code is neither used nor clobbered", stale.read_text() == "stale from an old crash")
        stale.unlink()
        # a failure while writing leaves the facts untouched and no temp file
        before = FACTS.read_text()
        with patch.object(os, "replace", side_effect=OSError("disk full")):
            try:
                personal.save_answer("Boom", "x")
                failed = False
            except OSError:
                failed = True
        check("a failed replace leaves the facts as they were and removes its temp file",
              failed and FACTS.read_text() == before and not [p for p in PERSONAL.iterdir() if p.name.endswith(".tmp")])
    finally:
        FACTS.write_text(base)
        FACTS.chmod(0o644)


def test_bitwarden_reasons():
    print("\n[19] every Bitwarden reason survives the stored needs-you status")
    from module4 import bitwarden

    # status_for keeps the hint (need.why) cut at 60 characters; a longer reason lost its advice once
    check("every Bitwarden reason is <= 55 characters (the stored hint is cut at 60)",
          all(len(r) <= 55 for r in bitwarden.REASONS), str([r for r in bitwarden.REASONS if len(r) > 55]))
    check("the Bitwarden reasons are not empty and distinct",
          all(bitwarden.REASONS) and len(set(bitwarden.REASONS)) == len(bitwarden.REASONS))
    for reason in bitwarden.REASONS:
        detail = f"needs an account password: x.example.test ({reason}) [model: m]"
        need = needs_you.need_for_outcome("stuck", detail)
        check(f"{reason!r}: a stuck verdict is a sign-in need with that reason",
              need is not None and need.kind == needs_you.SIGNIN and need.why == reason, str(need))
        if need is None:
            continue
        check(f"{reason!r}: the advice is the Bitwarden one",
              "Bitwarden" in need.needed and need.needed.startswith("Fix Bitwarden for jobo") and reason in need.needed,
              need.needed)
        stored = needs_you.status_for(need, detail)
        back = needs_you.need_for_status(stored)
        check(f"{reason!r}: the stored status gives the same reason and the Bitwarden advice back",
              back is not None and back.kind == needs_you.SIGNIN and back.why == reason and "Bitwarden" in back.needed
              and back.needed.startswith("Fix Bitwarden for jobo") and reason in back.reason, f"{stored!r} -> {back}")
        check(f"{reason!r}: stored status survives a second round trip unchanged",
              back is not None and needs_you.status_for(back, detail) == stored)
    check("a sign-in need with no Bitwarden reason keeps the generic advice",
          (needs_you.need_for_outcome("stuck", "needs an account password: x.example.test (made up)") or needs_you.Need("", "", "")).needed
          .startswith("Sign in or create the account yourself"))


def main() -> int:
    """Entrypoint. The isolated regression runner imports this module and calls main()."""
    print("the needs-you list")
    for t in (test_classification, test_queue_and_plan, test_runner_fresh, test_runner_stored, test_answers, test_cli,
              test_check, test_misc,
              test_run_wide_and_breaker, test_health, test_skip_is_final, test_triage_null_status, test_detail_and_hints, test_answer_values,
              test_cloudflare_outage, test_named_and_requeue, test_prompts_wording, test_save_answer_file,
              test_bitwarden_reasons):
        t()
    total = PASS + FAIL
    print(f"\n{PASS}/{total} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
