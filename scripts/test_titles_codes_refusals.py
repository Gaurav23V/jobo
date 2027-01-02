#!/usr/bin/env python3
"""Offline tests for what the supervised run of 2027-01-01 got wrong.

  [1] Nine LinkedIn pages read signed out were saved with the title "Join LinkedIn",
      and three cover letters applied for "the Join LinkedIn role".
  [2] Northwind's emailed codes (gr8 People) arrived twice and were refused, because the
      mail names neither Northwind nor its site.
  [3] LinkedIn refused four finished Easy Apply forms; the agent pressed Submit about
      five times on each and every job was charged an attempt.

No network, no browser, no Gmail, no model. Temp SQLite only.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
os.environ["JOBO_PERSONAL_DIR"] = "personal.example"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import bw_test_support  # noqa: E402,F401
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from db.models import Base, JobModel  # noqa: E402
from module2 import linkedin_fetch, query as m2query, runner as m2runner, title_check  # noqa: E402
from module4 import (  # noqa: E402
    agent_driver, linkedin_router, opencode_driver as od, otp_lookup, preflight, query, runner, tool_server)

TMP = Path(tempfile.mkdtemp(prefix="jobo_titles_"))
PASS = FAIL = 0


def check(label: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    PASS, FAIL = PASS + bool(cond), FAIL + (not cond)
    print(f"  {'ok  ' if cond else 'FAIL'} {label} {'' if cond else extra}")


def new_session(name: str):
    engine = create_engine(f"sqlite:///{TMP / name}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class FakePage:
    """Just enough of a Playwright page for the title reader."""

    def __init__(self, texts: dict[str, str], title: str):
        self.texts, self._title = texts, title

    def locator(self, sel):
        text = self.texts.get(sel)
        loc = SimpleNamespace(count=lambda: int(text is not None), inner_text=lambda timeout=0: text)
        return SimpleNamespace(first=loc)

    def title(self):
        return self._title


def test_titles() -> None:
    print("\n[1] job titles")
    for t in ("Join LinkedIn", " join  linkedin ", "Sign in", "Sign in to LinkedIn", "LinkedIn", "Join now",
              "Security Verification", "Just a moment...", "Sign in to view more jobs", "Page not found",
              "Welcome to your professional community"):
        check(f"website text: {t!r}", title_check.is_site_text(t))
    for t in ("Web Developer", "Login Platform Engineer", "SE -II", "LinkedIn Ads Engineer", "Security Engineer",
              "Software Engineer, Sign Up Growth", "Access Management Engineer", "", None):
        check(f"not website text: {t!r}", not title_check.is_site_text(t))
    read = title_check.title_from_page_title
    check("signed-in page title", read("(3) Web Developer | Fabrikam | LinkedIn") == "Web Developer")
    check("signed-out page title", read("Contoso hiring Full Stack Developer in Pune, India | LinkedIn") == "Full Stack Developer")
    check("a sign-up page names no role", read("Sign Up | LinkedIn") is None and read("LinkedIn") is None)
    check("same role, other spelling", title_check.same_role("SE -II", "SE II (Backend)"))
    check("another role", not title_check.same_role("Join LinkedIn", "Full Stack Developer"))

    title = linkedin_fetch._linkedin_title_text
    check("the sign-up box heading is skipped for the page title",
          title(FakePage({"h1": "Join LinkedIn"}, "Contoso hiring Full Stack Developer in Pune | LinkedIn")) == "Full Stack Developer")
    check("a real heading still wins", title(FakePage({"main h1": "Web Developer"}, "x")) == "Web Developer")
    check("nothing reliable: no title", title(FakePage({"h1": "Join LinkedIn"}, "LinkedIn")) is None)

    left = linkedin_fetch._left_the_job_page
    check("LinkedIn's home and sign-up pages are not the job page",
          left("https://www.linkedin.com/") and left("https://in.linkedin.com/authwall?x=/jobs/view/1") and left("https://www.linkedin.com/signup"))
    check("a job page is", not left("https://in.linkedin.com/jobs/view/web-developer-at-acme-4000000101?x=1")
          and not left("https://www.linkedin.com/jobs/view/4000000101/"))

    s = new_session("titles.db")
    now = datetime.utcnow()
    def add(i, **kw):
        s.add(JobModel(id=i, job_url=f"https://www.linkedin.com/jobs/view/{i}/", source_platform="linkedin",
                       **{"first_seen_at": now, "module2_attempted": False, **kw}))
        s.commit()
        return s.get(JobModel, i)
    job = add(1)
    ext = linkedin_fetch.ExtractedPageText(title="Join LinkedIn", company="Contoso", location="India", description="x" * 400)
    msg = m2runner._save_one(s, job, ext, dry_run=False)
    check("a page with website text as title is not saved as enriched",
          "missing title" in (msg or "") and job.module2_enriched_at is None and not job.job_title, str(msg))
    add(2, module2_attempted=True, module2_last_error="scrape: posting_not_found_404")
    add(3, module2_attempted=True, module2_last_error="scrape: incomplete_extraction: missing title",
        first_seen_at=now - timedelta(days=9))
    add(4, module2_attempted=True, module2_enriched_at=now)
    check("a recent incomplete read is tried again; a 404, an old one and a good one are not",
          [j.id for j in m2query.list_jobs_for_enrichment(s)] == [1], str([j.id for j in m2query.list_jobs_for_enrichment(s)]))


class FakeGmail:
    def __init__(self, mails):
        self.mails = mails

    def users(self):
        return self

    messages = users

    def list(self, userId, q, maxResults):
        hit = [str(i) for i, m in enumerate(self.mails) if "from:" not in q]
        return SimpleNamespace(execute=lambda: {"messages": [{"id": i} for i in hit]})

    def get(self, userId, id, format):
        m = self.mails[int(id)]
        msg = {"id": id, "internalDate": str(int(m["at"].timestamp() * 1000)), "payload": {
            "mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(m["body"].encode()).decode()},
            "headers": [{"name": "From", "value": m["from"]}, {"name": "Subject", "value": m["subject"]}]}}
        return SimpleNamespace(execute=lambda: msg)


GR8 = {"from": "<noreply@jobs.gr8people.com>", "subject": "Your One-Time Access Code",
       "body": "Dear Alex,\nTo securely access your candidate profile and continue your activity, please use the "
               "one-time access code below:\n\nAccess Code: 482913\n\nThis code will expire in 20 minutes. A new code "
               "is generated each time you sign in, such as applying for a job."}


def test_codes() -> None:
    print("\n[2] emailed codes from the platform behind the employer's site")
    start = datetime.now(timezone.utc) - timedelta(minutes=1)
    asked: list[str] = []

    def find(mail, *, vouched=(), sender="careers.northwind.example", not_before=start, at=None):
        mail = {"at": at or datetime.now(timezone.utc), **mail}
        def vouch(label):
            asked.append(label)
            return label in vouched
        with patch.object(otp_lookup, "_gmail_service", return_value=FakeGmail([mail])):
            return otp_lookup.find_code(sender=sender, company="Northwind", not_before=not_before, vouch=vouch,
                                        employer_urls=("https://careers.northwind.example/login",)).code

    check("the page names gr8people: the code is used", find(GR8, vouched=("gr8people",)) == "482913")
    check("the page does not name it: refused, as before", find(GR8) is None)
    check("mail from before the request is refused", find(GR8, vouched=("gr8people",), at=start - timedelta(minutes=2)) is None)
    check("without a request time it is refused", find(GR8, vouched=("gr8people",), not_before=None) is None)
    bank = {"from": "Example Bank <alerts@examplebank.net>", "subject": "Your OTP code", "body": "Your verification code is 482913 for the payment."}
    asked.clear()
    check("a bank's code is never even considered", find(bank, vouched=("examplebank",)) is None and not asked, str(asked))
    board = {**GR8, "from": "Indeed <noreply@indeed.com>"}
    check("a job board's code stays refused", find(board, vouched=("indeed",)) is None)

    s = tool_server.ToolServer({"JOBO_TOOL_JOB_ID": "1", "JOBO_TOOL_STATE": str(TMP / "otp.json")})
    def ask():
        return s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "get_email_code", "arguments": {}}})["result"]["content"][0]["text"]
    with patch.object(agent_driver, "_resolve_otp", return_value=(None, "no verification code found")) as look:
        replies = [ask() for _ in range(6)]
    check("two empty lookups are free, then the limit of 3 holds",
          look.call_count == 5 and "limit" in replies[5] and "limit" not in replies[4], f"{look.call_count} {replies[-1][:80]}")


TOAST = "We couldn\u2019t submit your application. Please try again."


class LinkedInBrowser:
    """A page that answers a submit click with LinkedIn's refusal, a moment later."""

    def __init__(self, after: str, url="https://www.linkedin.com/jobs/view/1/apply/"):
        self.after, self.url, self.clicks, self.reads = after, url, 0, 0

    def current_page(self):
        return {"url": self.url}


def submit(after: str, *, url="https://www.linkedin.com/jobs/view/1/apply/", reply="CLICKED: Submit application (via cdp-mouse)\nx"):
    s = tool_server.ToolServer({"JOBO_TOOL_JOB_ID": "1", "JOBO_TOOL_STATE": str(TMP / "li.json")})
    s.browser = LinkedInBrowser(after, url)
    pages = iter([("a", "Review your application"), ("a", "Review your application")])
    clicks = []
    def resolve(line, **kw):
        clicks.append(line)
        return reply
    with patch.object(s, "_page_snapshot", side_effect=lambda: next(pages, ("b", after))), \
         patch.object(agent_driver, "_resolve_click", side_effect=resolve), \
         patch.object(tool_server.clicker, "ANSWER_WAIT_SEC", 1.2):
        for _ in range(3):
            out = s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "click_button", "arguments": {"label": "Submit application"}}})["result"]["content"][0]["text"]
    return s, clicks, out


def report(state, status="stuck"):
    return od.RunReport(model="m", result={"status": status, "detail": "x"} if status else None, state=state)


def test_refusals() -> None:
    print("\n[3] LinkedIn refuses an Easy Apply submission")
    s, clicks, out = submit(TOAST)
    state = s.snapshot_state()
    check("the notice stops the job after ONE submit click", len(clicks) == 1 and "REFUSED" in out, f"{len(clicks)} {out[:90]}")
    check("the state file says LinkedIn refused it", bool(state["submit_refused"]) and state["halted"], str(state["submit_refused"]))
    s2, clicks2, _ = submit("", reply=f"CLICK_FAILED: {tool_server.clicker.SITE_REFUSED}: LinkedIn says: We couldn't submit your application (HTTP 429)\nThe click reached Submit application.")
    check("the server's answer is kept as the reason", "HTTP 429" in s2.submit_refused and len(clicks2) == 1, s2.submit_refused)
    s3, clicks3, _ = submit(TOAST, url="https://jobs.example.com/apply")
    check("the same words on another site change nothing", not s3.submit_refused and len(clicks3) == 3, f"{s3.submit_refused} {len(clicks3)}")
    s4, _, _ = submit("Application submitted")
    check("a confirmed submission is not a refusal", s4.submit_confirmed and not s4.submit_refused)

    o = od.outcome_from_report(report(state), base_budget=80, timeout_sec=60)
    check("outcome: stuck, marked as refused, not 'may have been sent'",
          o.status == "stuck" and o.submit_refused and not o.may_have_been_sent and od.LINKEDIN_REFUSED_DETAIL in o.detail, o.detail)
    o = od.outcome_from_report(report(state, "submitted"), base_budget=80, timeout_sec=60)
    check("the agent cannot call a refused form submitted", o.status == "stuck" and o.submit_refused, o.status)
    o = od.outcome_from_report(report({**state, "submit_confirmed": True, "submit_maybe": True}, "submitted"), base_budget=80, timeout_sec=60)
    check("a confirmation on the page wins", o.status == "submitted" and not o.submit_refused, o.status)

    session = new_session("refused.db")
    for i in (1, 2, 3, 4):
        cover = TMP / f"{i}.pdf"
        cover.write_bytes(b"%PDF")
        session.add(JobModel(id=i, job_url=f"https://www.linkedin.com/jobs/view/{i}/", company_name="Acme", job_title="Web Developer",
                             should_apply=True, module2_enriched_at=datetime.utcnow(), module3_fit_score=9 - i,
                             module3_cover_pdf_path=str(cover), applied=False))
    session.commit()
    ran: list[int] = []
    def stage(outcomes):
        ran.clear()
        def agent(**kw):
            ran.append(kw["job_id"])
            return outcomes[kw["job_id"]]()
        with ExitStack() as st:
            for target, name, value in (
                (runner.opencode_driver, "preflight_problem", None), (runner.browser_session, "ensure_browser_running", "http://cdp"),
                (runner.browser_session, "ensure_healthy", "http://cdp"), (runner.browser_session, "close_extra_tabs", None),
                (runner.linkedin_session, "check_session", runner.linkedin_session.SessionState("signed_in", "ok")),
                (runner.google_forms, "page_urls", []), (runner.circuit_breaker, "is_tripped", None),
                (runner.circuit_breaker, "record_failure", None), (runner.submission_audit, "write_audit_record", None),
                (runner.constants, "apply_delay_seconds", 0), (runner.constants, "delay_jitter_seconds", 0),
                (runner.frame_keeper, "ensure", False), (runner.linkedin_router, "read_work_mode", ""),
                (runner.preflight, "check_job_open", preflight.PreflightResult(closed=False, reason="open", checked=True))):
                if hasattr(target, name):
                    st.enter_context(patch.object(target, name, return_value=value))
            st.enter_context(patch.object(od, "run_apply_agent", side_effect=agent))
            return runner.run_module4(session)
    refused = lambda: agent_driver.ApplyOutcome("stuck", od.LINKEDIN_REFUSED_DETAIL, submit_refused=True)  # noqa: E731
    sent = lambda: agent_driver.ApplyOutcome("submitted", "ok", easy_apply_seen=True)  # noqa: E731
    r = stage({1: refused, 2: refused, 3: sent, 4: sent})
    jobs = [session.get(JobModel, i) for i in (1, 2, 3, 4)]
    check("after two refusals in a row the other Easy Apply jobs are held", ran == [1, 2], str(ran))
    check("nothing is charged and nothing is dropped",
          [(j.module4_attempts or 0, bool(j.should_apply), bool(j.applied)) for j in jobs] == [(0, True, False)] * 4)
    check("counted apart from failures", r.linkedin_refused == 2 and r.failed == 0 and r.attempted == 0, f"{r.linkedin_refused} {r.failed} {r.attempted}")
    check("the next run tries them again", [j.id for j in query.list_jobs_to_apply(session)] == [1, 2, 3, 4])
    stage({1: refused, 2: sent, 3: refused, 4: sent})
    check("a submission in between resets the count", ran == [1, 2, 3, 4], str(ran))

    job = session.get(JobModel, 1)
    job.job_title = "Join LinkedIn"
    session.commit()
    stage({1: sent, 3: sent})
    check("a job whose saved title is website text is never applied to", 1 not in ran, str(ran))
    check("the router reads the live role", linkedin_router._live_title({"title": "(1) Golang Developer | Tailspin | LinkedIn"}) == "Golang Developer")


def main() -> int:
    test_titles()
    test_codes()
    test_refusals()
    print(f"\n{PASS}/{PASS + FAIL} passed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
