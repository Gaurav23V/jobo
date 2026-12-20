#!/usr/bin/env python3
"""Test reply tracking (module5): matcher, tracker, idempotency, read-only guard,
dump source, reply funnel, migration and the `jobo replies` CLI.

Offline and synthetic: invented companies (Treyco, Northwind, Adatum, Wingtip,
Proseware, Litware, Zenith), people and example.com addresses, in the shapes
applicant-tracking systems send. Gmail is a fake service that records every
call and fails on anything but messages.list / messages.get.

Run: JOBO_ATTACH_CANARY=0 JOBO_PERSONAL_DIR=personal.example \
     uv run python scripts/test_reply_tracking.py
"""

from __future__ import annotations

import atexit
import base64
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ["TZ"] = "UTC"
time.tzset()
TMP = Path(tempfile.mkdtemp(prefix="jobo-replies-test-"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)  # even when the run crashes
os.environ["JOBO_DB_PATH"] = str(TMP / "cli.db")  # read at import of db.database
os.environ.pop("JOBO_REPLY_NO_REPLY_WEEKS", None)
os.environ.pop("JOBO_REPLY_LLM_MAX", None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from click.testing import CliRunner  # noqa: E402
from sqlalchemy import create_engine, inspect, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from db.models import Base, JobModel, JobReplyModel  # noqa: E402
from module5 import tracker  # noqa: E402
from module5.funnel import ReplyFunnel, reply_funnel, safe_reply_funnel  # noqa: E402
from module5.mail_source import (  # noqa: E402
    ALLOWED_GMAIL_CALLS,
    GmailApiSource,
    JsonDumpSource,
    ReadOnlyViolation,
    ReplyMail,
)
from module5.match import COMMON_BRAND_WORDS, job_info, match_mail  # noqa: E402
from module5.query import base_query, build_queries  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(label: str, ok: bool, note: str = "") -> None:
    results.append((label, ok, note))
    print(f"  {'PASS' if ok else 'FAIL'}  {label:72s} {note}")


def eq(label: str, got, want) -> None:
    ok = got == want
    check(label, ok, "" if ok else f"want {want!r}, got {got!r}")


# ------------------------------------------------------------------ world

T0 = datetime(2026, 9, 1, 9, 0)  # UTC == local here (TZ=UTC)
NOW = T0 + timedelta(days=45)

GH = "Treyco Recruiting <no-reply@us.greenhouse-mail.io>"
LEVER = "Northwind Talent <no-reply@hire.lever.co>"
ASHBY = "Adatum Recruiting <no-reply@ashbyhq.com>"
WD = "Wingtip Recruiting <wingtip@myworkday.com>"
LI = "LinkedIn <jobs-noreply@linkedin.com>"
ME = "candidate@example.org"

JOBS = [
    # key: (company, title, url, submitted offset, applied)
    ("j1", "Treyco", "Backend Engineer", "https://boards.greenhouse.io/treyco/jobs/101", timedelta(0), True),
    ("j2", "Northwind", "Data Engineer", "https://jobs.lever.co/northwind/aaa-111", timedelta(days=1), True),
    ("j3", "Adatum", "Platform Engineer", "https://jobs.ashbyhq.com/adatum/bbb-222", timedelta(days=2), True),
    ("j4", "Wingtip", "Security Analyst", "https://wingtip.wd1.myworkdayjobs.com/en-US/careers/job/R-1", timedelta(days=3), True),
    ("j5", "Proseware", "Support Engineer", "https://www.linkedin.com/jobs/view/3000001", timedelta(days=4), True),
    ("j6", "Litware", "Frontend Engineer", "https://careers.litware.example.com/jobs/f1", timedelta(days=5), True),
    ("j7", "Litware", "Backend Engineer", "https://careers.litware.example.com/jobs/b1", timedelta(days=6), True),
    ("j8", "Treyco", "Frontend Engineer", "https://boards.greenhouse.io/treyco/jobs/102", timedelta(days=7), False),
    ("j9", "Northwind", "Sales Manager", "https://jobs.lever.co/northwind/ccc-333", timedelta(days=40), True),
]


def make_session(name: str):
    engine = create_engine(f"sqlite:///{TMP / name}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def add_jobs(session, t0: datetime = T0, use_submitted_at: bool = True) -> dict[str, int]:
    ids = {}
    for key, company, title, url, off, applied in JOBS:
        row = JobModel(
            company_name=company, job_title=title, job_url=url, applied=applied,
            module4_submitted_at=(t0 + off) if (applied and use_submitted_at) else None,
            first_seen_at=t0 + off - timedelta(days=1), last_seen_at=t0 + off,
        )
        session.add(row)
        session.flush()
        ids[key] = row.id
    session.commit()
    return ids


def mail(mid, when, frm, subject, text, labels=("INBOX",)):
    return {
        "id": mid, "threadId": "t-" + mid,
        "internalDate": str(int(when.replace(tzinfo=timezone.utc).timestamp() * 1000)),
        "labelIds": list(labels),
        "headers": {"From": frm, "To": ME, "Subject": subject, "Date": ""},
        "text": text,
    }


def world_mails(t0: datetime = T0) -> list[dict]:
    d = lambda **kw: t0 + timedelta(**kw)  # noqa: E731
    return [
        mail("m1", d(hours=1), GH, "Thank you for applying to Treyco",
             "Hi,\n\nThank you for applying to the Backend Engineer role at Treyco.\n"
             "We have received your application."),
        mail("m1b", d(days=3), "HackerRank <no-reply@hackerrank.example.com>",
             "Treyco invited you to take a coding challenge",
             "Complete the coding challenge within 7 days: https://www.hackerrank.example.com/t/x"),
        mail("m1c", d(days=12), "Treyco People <people@treyco.example.com>",
             "Your offer letter from Treyco",
             "We are delighted to offer you the position of Backend Engineer. Offer letter attached."),
        mail("m2", d(days=20), LEVER, "Your application to Northwind - Data Engineer",
             "Thank you for your interest in Northwind. After careful consideration we have decided "
             "to move forward with other candidates."),
        mail("m3a", d(days=10), ASHBY, "Adatum: interview invitation",
             "We'd like to invite you to an interview. Pick a time: "
             "https://app.ashbyhq.com/interview-schedule/zzz"),
        mail("m3b", d(days=25), ASHBY, "Update on your Adatum application",
             "Thank you for applying. Unfortunately, we will not be moving forward with your application."),
        mail("m4", d(days=3, hours=1), WD, "Wingtip: application received",
             "Thank you. We have received your application for R-1 Security Analyst."),
        mail("m5", d(days=4, hours=1), LI, "Your application was sent to Proseware",
             "Your application was sent to Proseware. Applied on Sep 5."),
        mail("m6", d(hours=2), "Treyco <no-reply@treyco.example.com>", "Your Treyco verification code",
             "Your verification code is 482913. Thank you for applying."),
        mail("m7", d(days=1), "LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>",
             "12 new jobs for you", "Treyco is hiring. Interview tips inside."),
        mail("m8", d(days=6, hours=1), "Litware Careers <careers@litware.example.com>",
             "Thank you for applying to Litware",
             "Thank you for applying. If your profile matches our requirements, we will contact you "
             "for an interview."),
        mail("m9", d(days=30), "Litware Careers <careers@litware.example.com>",
             "Your Frontend Engineer application at Litware",
             "We regret to inform you that we will not be moving forward."),
        mail("m10", d(days=9), "Mia Park <mia@zenith.example.com>", "Quick call?",
             "I'd like to schedule a call to discuss a role at Zenith Robotics."),
        mail("m11", d(days=-30), GH, "Thank you for applying to Treyco",
             "Thank you for applying to Treyco. We have received your application."),
        mail("m12", d(days=2), "Zenith <news@zenith.example.com>", "Zenith weekly newsletter",
             "Our newsletter. Unsubscribe from these alerts anytime."),
    ]


OWN_MAIL = ("m13", T0 + timedelta(hours=3))


def own_mail():
    return mail(OWN_MAIL[0], OWN_MAIL[1], ME, "Application: Backend Engineer at Treyco",
                "Hello, I applied to Treyco.", labels=("SENT",))


def old_mail():
    return mail("m15", T0 - timedelta(days=200), GH, "Thank you for applying to Treyco",
                "Thank you for applying to Treyco.")


def write_dump(name: str, mails: list[dict]) -> Path:
    p = TMP / name
    p.write_text(json.dumps(mails))
    return p


def rows_by_id(session, ids):
    return {k: session.get(JobModel, v) for k, v in ids.items()}


def reply(session, mid) -> JobReplyModel:
    return session.get(JobReplyModel, mid)


# --------------------------------------------------------------- fake Gmail


class FakeGmail:
    """Records every call; anything but messages.list/get fails the test."""

    def __init__(self, mails: list[dict], page: int = 5):
        self.calls: list[tuple] = []
        self.msgs = {m["id"]: self._gmail_shape(m) for m in mails}
        self.order = [m["id"] for m in mails]
        self.page = page

    @staticmethod
    def _gmail_shape(m):
        data = base64.urlsafe_b64encode(m["text"].encode()).decode()
        return {
            "id": m["id"], "threadId": m["threadId"], "internalDate": m["internalDate"],
            "labelIds": m["labelIds"], "snippet": m["text"][:40],
            "payload": {
                "mimeType": "text/plain",
                "headers": [{"name": k, "value": v} for k, v in m["headers"].items()],
                "body": {"data": data},
            },
        }

    def __getattr__(self, name):
        raise AssertionError(f"FORBIDDEN Gmail call: service.{name}")

    def users(self):
        svc = self

        class Users:
            def __getattr__(self, name):
                if name != "messages":
                    svc.calls.append(("users." + name,))
                    raise AssertionError(f"FORBIDDEN Gmail call: users().{name}()")
                return self.messages

            def messages(self):
                class Msgs:
                    def list(_s, **kw):  # noqa: N805
                        svc.calls.append(("list", kw))
                        start = int(kw.get("pageToken") or 0)
                        size = min(kw.get("maxResults", 500), svc.page)
                        chunk = svc.order[start : start + size]
                        body = {"messages": [{"id": i} for i in chunk]}
                        if start + size < len(svc.order):
                            body["nextPageToken"] = str(start + size)
                        return _Exec(body)

                    def get(_s, **kw):  # noqa: N805
                        svc.calls.append(("get", kw))
                        return _Exec(svc.msgs[kw["id"]])

                    def __getattr__(_s, name):  # noqa: N805
                        svc.calls.append(("messages." + name,))
                        raise AssertionError(f"FORBIDDEN Gmail call: messages().{name}()")

                return Msgs()

        return Users()


class _Exec:
    def __init__(self, body):
        self.body = body

    def execute(self):
        return self.body


def call_names(svc: FakeGmail) -> list[str]:
    return [c[0] for c in svc.calls]


# ============================================================ 1. matcher

print("1. Matcher")
s = make_session("match.db")
ids = add_jobs(s)
infos = [job_info(r) for r in s.query(JobModel).filter(JobModel.applied == True)]  # noqa: E712
M = {m["id"]: m for m in world_mails()}


def as_mail(d) -> ReplyMail:
    return JsonDumpSource._parse(d)


def run_match(mid, **kw):
    return match_mail(as_mail(M[mid]), infos, **kw)


r = run_match("m1")
eq("Greenhouse 'Thank you for applying to Treyco' -> the Treyco job", r.job_id, ids["j1"])
check("  ... with high confidence, from sender name and subject", r.confidence == "high", r.reason)
eq("Lever rejection -> Northwind Data Engineer (not the later Sales job)", run_match("m2").job_id, ids["j2"])
eq("Ashby interview invite -> Adatum", run_match("m3a").job_id, ids["j3"])
eq("Workday confirmation -> Wingtip", run_match("m4").job_id, ids["j4"])
r = run_match("m5")
eq("LinkedIn 'application was sent to Proseware' -> Proseware (company in subject)", r.job_id, ids["j5"])
r = run_match("m10")
check("recruiter mail from an unknown company -> no match", r.job_id is None, r.reason)
r = run_match("m11")
check("reply dated BEFORE the application was sent -> no match", r.job_id is None, r.reason)

r = run_match("m8")
eq("two Litware jobs, no title in the mail -> most recent application", r.job_id, ids["j7"])
check("  ... low confidence, both listed as candidates",
      r.confidence == "low" and set(r.candidate_ids) == {ids["j6"], ids["j7"]}, r.reason)
r = run_match("m9")
eq("two Litware jobs, 'Frontend Engineer' in subject -> the frontend job", r.job_id, ids["j6"])
check("  ... high confidence (title breaks the tie)", r.confidence == "high", r.reason)

vendor_only = mail("v1", T0 + timedelta(days=9), "Someone <no-reply@us.greenhouse-mail.io>",
                   "Thank you for applying to Initech", "Thanks for applying to Initech.")
check("same ATS vendor as a job alone never matches", match_mail(as_mail(vendor_only), infos).job_id is None)
title_only = mail("v2", T0 + timedelta(days=9), "Bob <bob@example.com>", "Data Engineer role",
                  "About the Data Engineer opening.")
check("a job title alone never matches", match_mail(as_mail(title_only), infos).job_id is None)
tenant_only = mail("v3", T0 + timedelta(days=4), "Workday <no-reply@myworkday.com>", "Application received",
                   "We received your application. https://wingtip.wd1.myworkdayjobs.com/careers status")
r = match_mail(as_mail(tenant_only), infos)
check("ATS tenant from the job URL matches a Workday mail that never says the company name",
      r.job_id == ids["j4"], r.reason)
check("  ... but a tenant found only in the body is a medium signal, not high", r.confidence == "medium", r.reason)
tenant_subject = mail("v3b", T0 + timedelta(days=4), "Workday <no-reply@myworkday.com>", "wingtip: application received",
                      "We received your application.")
check("a tenant in the subject is a strong signal",
      match_mail(as_mail(tenant_subject), infos).confidence == "high")
gh_tenant = mail("v4", T0 + timedelta(days=2), "Greenhouse <no-reply@us.greenhouse-mail.io>", "Application update",
                 "Your application via https://boards.greenhouse.io/treyco/jobs/101 was received.")
check("Greenhouse board tenant in the body matches", match_mail(as_mail(gh_tenant), infos).job_id == ids["j1"])
board = mail("v5", T0 + timedelta(days=9), "Naukri <jobs@naukri.com>", "Jobs picked for you",
             "Treyco and Northwind are hiring this week.")
check("job-board digest mentioning a company only in the body -> no match",
      match_mail(as_mail(board), infos).job_id is None)

# the same two jobs, a later Northwind application: title decides
s2 = make_session("match2.db")
ids2 = add_jobs(s2)
infos2 = [job_info(r) for r in s2.query(JobModel).filter(JobModel.applied == True)]  # noqa: E712
late = mail("v6", T0 + timedelta(days=41), LEVER, "Thanks for applying to Northwind - Sales Manager",
            "We received your application for Sales Manager.")
check("Northwind has two applied jobs: the title in the subject picks the Sales one",
      match_mail(as_mail(late), infos2).job_id == ids2["j9"])
tie = mail("v7", T0 + timedelta(days=41), LEVER, "Thanks for applying to Northwind", "We received it.")
r = match_mail(as_mail(tie), infos2)
check("... without a title, the latest application before the mail, low confidence",
      r.job_id == ids2["j9"] and r.confidence == "low", r.reason)

window = match_mail(as_mail(M["m1"]), infos, now=T0 + timedelta(days=200), days=120)
check("mail older than the --days window -> no match", window.job_id is None, window.reason)

# Time zones: jobs hold naive LOCAL time, mail is UTC.
os.environ["TZ"] = "Asia/Kolkata"
time.tzset()
try:
    s3 = make_session("tz.db")
    sub_local = datetime(2026, 9, 10, 10, 0)  # 10:00 IST = 04:30 UTC
    s3.add(JobModel(company_name="Treyco", job_title="Backend Engineer",
                    job_url="https://boards.greenhouse.io/treyco/jobs/9", applied=True,
                    module4_submitted_at=sub_local, first_seen_at=sub_local, last_seen_at=sub_local))
    s3.commit()
    tz_infos = [job_info(r) for r in s3.query(JobModel)]
    sub_utc = datetime(2026, 9, 10, 4, 30)
    inside = mail("z1", sub_utc - timedelta(hours=10), GH, "Thank you for applying to Treyco", "ok")
    outside = mail("z2", sub_utc - timedelta(hours=13), GH, "Thank you for applying to Treyco", "ok")
    check("local submission time is converted to UTC (10h before = inside the 12h slack)",
          match_mail(as_mail(inside), tz_infos).job_id is not None)
    check("... and 13h before submission is outside it",
          match_mail(as_mail(outside), tz_infos).job_id is None)
finally:
    os.environ["TZ"] = "UTC"
    time.tzset()

# last_seen_at fallback when module4_submitted_at is missing
s4 = make_session("fallback.db")
ids4 = add_jobs(s4, use_submitted_at=False)
infos4 = [job_info(r) for r in s4.query(JobModel).filter(JobModel.applied == True)]  # noqa: E712
check("without module4_submitted_at the job's last_seen_at is the submission time",
      match_mail(as_mail(M["m11"]), infos4).job_id is None
      and match_mail(as_mail(M["m1"]), infos4).job_id == ids4["j1"])

# ============================================================ 2. tracker

print("\n2. Tracker over a JSON dump")
mails = world_mails() + [own_mail(), old_mail()]
dump = write_dump("world.json", mails)
s = make_session("tracker.db")
ids = add_jobs(s)
src = JsonDumpSource(dump, own_addresses=[ME])
sm = tracker.track_replies(s, src, days=120, no_reply_weeks=4, now=NOW)
eq("listed: 15 world mails, minus the user's own SENT mail and the 200-day-old one", sm.fetched, 15)
eq("new == listed on a first run", (sm.new, sm.skipped_known), (15, 0))
R = rows_by_id(s, ids)

eq("matched / unmatched-needing-a-look", (sm.matched, sm.unmatched_flagged), (12, 1))
eq("per-category counts of the new mail", dict(sorted(sm.per_category.items())),
   {"assessment": 1, "interview": 2, "offer": 1, "other": 3, "received": 5, "rejected": 3})
eq("Treyco: confirmation, coding challenge, offer -> latest outcome is the offer",
   (R["j1"].reply_outcome, R["j1"].reply_count), ("offer", 3))
eq("Northwind: rejection", (R["j2"].reply_outcome, R["j2"].reply_count), ("rejected", 1))
eq("Adatum: interview then rejection -> rejected (latest wins)",
   (R["j3"].reply_outcome, R["j3"].reply_count), ("rejected", 2))
eq("Litware frontend: title-matched rejection", R["j6"].reply_outcome, "rejected")
eq("Wingtip: confirmation only, 4+ weeks old -> no_reply", (R["j4"].reply_outcome, R["j4"].reply_count), ("no_reply", 1))
eq("Proseware (LinkedIn): confirmation only -> no_reply", R["j5"].reply_outcome, "no_reply")
eq("Litware backend: only a flagged (low-confidence) confirmation -> it does not count; no_reply",
   (R["j7"].reply_outcome, R["j7"].reply_count), ("no_reply", 0))
eq("recent job with no mail: outcome stays empty", (R["j9"].reply_outcome, R["j9"].reply_count), (None, 0))
check("an application that was never sent (applied=0) is left alone",
      R["j8"].reply_outcome is None and R["j8"].reply_last_checked_at is None)
check("every applied job is stamped with the check time", all(R[k].reply_last_checked_at for k in
      ("j1", "j2", "j3", "j4", "j5", "j6", "j7", "j9")))
eq("newly marked no_reply", sm.no_reply_marked, 3)
eq("outcome time = time of the latest substantive reply", R["j1"].reply_outcome_at, T0 + timedelta(days=12))

m6 = reply(s, "m6")
check("verification code is recorded as 'other', matched, not flagged, no effect on the outcome",
      m6.category == "other" and m6.job_id == ids["j1"] and m6.needs_review == 0)
check("job-alert digest is 'other' and not flagged", reply(s, "m7").category == "other" and reply(s, "m7").needs_review == 0)
m8 = reply(s, "m8")
check("conditional 'if shortlisted we will contact you for an interview' -> received, not interview",
      m8.category == "received" and m8.classifier == "rules")
check("  ... the tie-broken match is low confidence; a confirmation is never flagged, and never counts",
      m8.match_confidence == "low" and m8.needs_review == 0)
m10 = reply(s, "m10")
check("unmatched recruiter mail: recorded, interview, no job, flagged",
      m10.job_id is None and m10.category == "interview" and m10.needs_review == 1
      and m10.match_confidence is None)
m11 = reply(s, "m11")
check("reply dated before submission: unmatched (never counted for the job); a confirmation is not flagged",
      m11.job_id is None and m11.category == "received" and m11.needs_review == 0)
m12 = reply(s, "m12")
check("unmatched newsletter ('other'): recorded so it is not fetched again, not flagged",
      m12.job_id is None and m12.category == "other" and m12.needs_review == 0)
check("the user's own SENT mail and the 200-day-old mail are never recorded",
      reply(s, "m13") is None and reply(s, "m15") is None)
eq("flagged rows overall: only the unmatched interview", s.query(JobReplyModel).filter_by(needs_review=1).count(), 1)
check("a recorded row keeps sender address, thread, and a UTC time",
      reply(s, "m1").from_addr == "no-reply@us.greenhouse-mail.io" and reply(s, "m1").thread_id == "t-m1"
      and reply(s, "m1").received_at == T0 + timedelta(hours=1))
long_subject = mail("m20", T0 + timedelta(days=11), GH, "Thank you for applying to Treyco " + "x" * 500, "Thank you for applying.")

sl = make_session("long.db")
add_jobs(sl)
tracker.track_replies(sl, JsonDumpSource(write_dump("long.json", [long_subject])), now=NOW)
eq("a very long subject is stored truncated to 300 characters", len(reply(sl, "m20").subject), 300)

print("\n3. Idempotency")
before_rows = sorted((r.message_id, r.job_id, r.category, r.needs_review) for r in s.query(JobReplyModel))
before_jobs = {k: (v.reply_outcome, v.reply_outcome_at, v.reply_count) for k, v in R.items()}
sm2 = tracker.track_replies(s, JsonDumpSource(dump, own_addresses=[ME]), days=120, no_reply_weeks=4, now=NOW)
s.expire_all()
R = rows_by_id(s, ids)
eq("second run: nothing new, everything already known", (sm2.fetched, sm2.new, sm2.skipped_known), (15, 0, 15))
eq("second run: no duplicate rows", s.query(JobReplyModel).count(), 15)
eq("second run: rows unchanged",
   sorted((r.message_id, r.job_id, r.category, r.needs_review) for r in s.query(JobReplyModel)), before_rows)
eq("second run: job outcomes identical",
   {k: (v.reply_outcome, v.reply_outcome_at, v.reply_count) for k, v in R.items()}, before_jobs)
eq("second run: no_reply is not marked again", sm2.no_reply_marked, 0)

print("\n4. Later replies override; no-reply clock")
more = world_mails() + [
    mail("m21", T0 + timedelta(days=40), WD, "Wingtip: interview invitation",
         "We would like to invite you to an interview for the Security Analyst role. "
         "Please share your availability."),
]
sm3 = tracker.track_replies(s, JsonDumpSource(write_dump("world2.json", more)), days=120,
                            no_reply_weeks=4, now=NOW + timedelta(days=1))
s.expire_all()
R = rows_by_id(s, ids)
eq("a new mail is the only fetch; the rest are skipped as known", (sm3.new, sm3.skipped_known), (1, 15))
eq("a real reply overrides an earlier no_reply", (R["j4"].reply_outcome, R["j4"].reply_count), ("interview", 2))
eq("  ... and that is not counted as newly no_reply", sm3.no_reply_marked, 0)

s5 = make_session("noreply.db")
ids5 = add_jobs(s5)
empty = JsonDumpSource(write_dump("empty.json", []))
tracker.track_replies(s5, empty, now=T0 + timedelta(days=27, hours=23), no_reply_weeks=4)
R5 = rows_by_id(s5, ids5)
check("no reply: nothing is marked before N weeks have passed (j1 is 27d23h old)",
      R5["j1"].reply_outcome is None)
tracker.track_replies(s5, empty, now=T0 + timedelta(days=28, hours=1), no_reply_weeks=4)
s5.expire_all()
R5 = rows_by_id(s5, ids5)
check("... and is marked once it passes 4 weeks", R5["j1"].reply_outcome == "no_reply"
      and R5["j1"].reply_outcome_at == T0 + timedelta(weeks=4))
check("... recent jobs stay unmarked", R5["j9"].reply_outcome is None)
tracker.track_replies(s5, empty, now=T0 + timedelta(days=45), no_reply_weeks=8)
s5.expire_all()
check("--no-reply-weeks is honoured (8 weeks: j1 no longer overdue)",
      rows_by_id(s5, ids5)["j1"].reply_outcome is None)

print("\n5. Outcome precedence is by time, then class; 'other' never counts")
out = tracker.compute_outcome
t = T0
eq("confirmation only -> received", out([(t, "received", "a")])[0], "received")
eq("confirmation after an interview does not hide it",
   out([(t, "interview", "a"), (t + timedelta(days=1), "received", "b")])[0], "interview")
eq("later rejection replaces an earlier interview",
   out([(t, "interview", "a"), (t + timedelta(days=1), "rejected", "b")])[0], "rejected")
eq("later interview replaces an earlier rejection (employer changed its mind)",
   out([(t, "rejected", "a"), (t + timedelta(days=1), "interview", "b")])[0], "interview")
eq("'other' mail never sets the outcome", out([(t, "other", "a")]), (None, None, 0))
eq("same instant: offer outranks rejection, whatever the id order",
   out([(t, "rejected", "z"), (t, "offer", "a")])[0], "offer")
eq("reply_count excludes 'other'", out([(t, "received", "a"), (t, "other", "b")])[2], 1)

print("\n6. Optional LLM second opinion")
ambiguous = [
    mail("a1", T0 + timedelta(days=15), LEVER, "Hello from Northwind",
         "We looked at your profile and have thoughts."),
    mail("a2", T0 + timedelta(days=16), LEVER, "Another note from Northwind",
         "Quick note about your Data Engineer profile."),
]
amb_dump = write_dump("amb.json", ambiguous)


def fresh_amb():
    ss = make_session("amb-%d.db" % time.monotonic_ns())
    return ss, add_jobs(ss)


calls: list[str] = []
real_llm = tracker._llm_classify


def stub(mail_, company, title):
    calls.append(mail_.message_id)
    return ("interview", "invites a call")


tracker._llm_classify = stub
try:
    ss, ii = fresh_amb()
    sm = tracker.track_replies(ss, JsonDumpSource(amb_dump), now=NOW, llm=False)
    check("LLM is off by default: never called; an unrecognised mail stays other/low and is not flagged",
          not calls and sm.llm_used == 0 and reply(ss, "a1").needs_review == 0
          and reply(ss, "a1").category == "other" and reply(ss, "a1").class_confidence == "low")
    ss, ii = fresh_amb()
    sm = tracker.track_replies(ss, JsonDumpSource(amb_dump), now=NOW, llm=True)
    a1 = reply(ss, "a1")
    check("--llm resolves a low-confidence matched mail and marks the classifier",
          a1.classifier == "llm" and a1.category == "interview" and a1.needs_review == 0
          and sm.llm_used == 2)
    ss.expire_all()
    eq("  ... and the outcome follows", ss.get(JobModel, ii["j2"]).reply_outcome, "interview")
    calls.clear()
    ss, ii = fresh_amb()
    sm = tracker.track_replies(ss, JsonDumpSource(amb_dump), now=NOW, llm=True, llm_max=1)
    check("the per-run cap is honoured; the rest keep the rule result",
          sm.llm_used == 1 and len(calls) == 1
          and sorted((r.classifier, r.needs_review) for r in ss.query(JobReplyModel))
          == [("llm", 0), ("rules", 0)])
    calls.clear()
    ss, ii = fresh_amb()
    mixed = world_mails() + ambiguous[:1] + [
        mail("a3", T0 + timedelta(days=17), "Mia Park <mia@zenith.example.com>", "Hello",
             "Saw your profile.")]
    sm = tracker.track_replies(ss, JsonDumpSource(write_dump("mixed.json", mixed)),
                               now=NOW, llm=True, llm_max=50)
    check("the LLM is asked only about low-confidence MATCHED mails (not unmatched or confident ones)",
          calls == ["a1"], str(calls))
finally:
    tracker._llm_classify = real_llm

import module3.llm as llm_mod  # noqa: E402

real_gen = llm_mod.generate_structured


def boom(**kw):
    raise RuntimeError("provider down")


llm_mod.generate_structured = boom
try:
    ss, ii = fresh_amb()
    sm = tracker.track_replies(ss, JsonDumpSource(amb_dump), now=NOW, llm=True)
    check("an LLM error keeps the rule result (and the run succeeds)",
          sm.llm_used == 0 and reply(ss, "a1").classifier == "rules" and reply(ss, "a1").category == "other")
finally:
    llm_mod.generate_structured = real_gen
eq("JOBO_REPLY_LLM_MAX sets the default cap", (os.environ.__setitem__("JOBO_REPLY_LLM_MAX", "3"), tracker.llm_cap())[1], 3)
os.environ.pop("JOBO_REPLY_LLM_MAX")
eq("... default is 20", tracker.llm_cap(), 20)

print("\n7. Read-only on the mailbox (fake Gmail records every call)")
gmail_mails = world_mails() + [own_mail()]
fake = FakeGmail(gmail_mails, page=4)
sg = make_session("gmail.db")
idg = add_jobs(sg)
sm = tracker.track_replies(sg, GmailApiSource(fake), days=120, now=NOW)
names = call_names(fake)
check("only messages.list and messages.get were called", set(names) <= {"list", "get"} and "get" in names, str(set(names)))
check("every get asks for format=full", all(c[1].get("format") == "full" for c in fake.calls if c[0] == "get"))
check("list was paged (page size 4 -> several list calls per query)", names.count("list") > 2)
get_ids = [c[1]["id"] for c in fake.calls if c[0] == "get"]
check("each mail is fetched once, though several queries list it", len(get_ids) == len(set(get_ids)) == 16, str(len(get_ids)))
check("the user's SENT mail is recorded as 'other' (so it is not re-read), never matched",
      reply(sg, "m13").category == "other" and reply(sg, "m13").job_id is None and reply(sg, "m13").needs_review == 0)
eq("the same outcomes as the dump run", [rows_by_id(sg, idg)[k].reply_outcome for k in ("j1", "j2", "j3", "j6")],
   ["offer", "rejected", "rejected", "rejected"])
n_get = names.count("get")
fake.calls.clear()
sm = tracker.track_replies(sg, GmailApiSource(fake), days=120, now=NOW)
regot = {c[1]["id"] for c in fake.calls if c[0] == "get"}
check("second run lists again and re-reads nothing: the unmatched mails (a stranger, a reply from before "
      "the application) still match no job, and newsletters/codes are never re-read",
      "list" in call_names(fake) and regot == set(), str(regot))
eq("  ... summary: nothing new", (sm.new, sm.skipped_known), (0, 16))
qs = [c[1]["q"] for c in fake.calls if c[0] == "list"]
check("every list call carries a date-bounded query that excludes sent mail",
      all(re.match(r"after:\d{4}/\d{2}/\d{2} in:anywhere -in:trash -in:sent", q) for q in qs))

ro = GmailApiSource(FakeGmail([]))
svc = ro._gmail()
for label, fn in [
    ("messages().modify", lambda: svc.users().messages().modify),
    ("messages().batchModify", lambda: svc.users().messages().batchModify),
    ("messages().trash", lambda: svc.users().messages().trash),
    ("messages().delete", lambda: svc.users().messages().delete),
    ("messages().send", lambda: svc.users().messages().send),
    ("messages().insert", lambda: svc.users().messages().insert),
    ("users().labels", lambda: svc.users().labels),
    ("users().drafts", lambda: svc.users().drafts),
    ("users().threads", lambda: svc.users().threads),
    ("users().getProfile", lambda: svc.users().getProfile),
]:
    try:
        fn()
        check(f"proxy refuses {label}", False, "was allowed")
    except ReadOnlyViolation:
        check(f"proxy refuses {label}", True)
check("the allow-list is exactly list + get", ALLOWED_GMAIL_CALLS == {"list", "get"})
MODULE5 = Path(__file__).resolve().parent.parent / "module5"
m5_files = sorted(MODULE5.glob("*.py"))
check("the read-only source scan found the module5 files (relative to this test, not the cwd)",
      len(m5_files) >= 6, str(len(m5_files)))
src_text = "\n".join(p.read_text() for p in m5_files)
forbidden = re.findall(r"\.(modify|batchModify|trash|untrash|delete|batchDelete|send|insert|import_|"
                       r"labels|drafts|watch|stop)\(", src_text)
check("no module5 source file calls a mutating Gmail method", not forbidden, str(forbidden))

print("\n8. JsonDumpSource")
d = JsonDumpSource(dump, own_addresses=[ME])
check("after: date bound is applied (200-day-old mail dropped when the window is 120 days)",
      "m15" not in d.list_ids("after:2026/05/01 -in:sent", 100))
check("... and kept when the bound is older", "m15" in d.list_ids("after:2025/01/01", 100))
check("mail with the SENT label is skipped", "m13" not in d.list_ids("after:2025/01/01", 100))
d2 = JsonDumpSource(write_dump("own.json", [mail("o1", T0, ME, "Hi", "x")]), own_addresses=[ME])
check("mail from the user's own address is skipped", d2.list_ids("", 10) == [])
eq("max_messages caps the list", len(d.list_ids("after:2025/01/01", 3)), 3)
got = d.get("m1")
check("get returns a ReplyMail with all fields", isinstance(got, ReplyMail) and got.subject.startswith("Thank you")
      and got.from_hdr == GH and got.to_hdr == ME and got.received_at.tzinfo is not None)
check("search() = list + get, and skips ids it is told to skip",
      [m.message_id for m in d.search("after:2025/01/01", 100, skip_ids={"m1"})].count("m1") == 0)
date_only = write_dump("dateonly.json", [{"id": "d1", "headers": {"From": "a@example.com", "Subject": "s",
                                                               "Date": "Mon, 07 Sep 2026 10:00:00 +0000"}, "text": "t"}])
check("a mail with only a Date header still loads", JsonDumpSource(date_only).get("d1").received_at.year == 2026)
bad = TMP / "bad.json"
bad.write_text('{"not": "a list"}')
try:
    JsonDumpSource(bad)
    check("a dump that is not a list is rejected", False)
except TypeError:
    check("a dump that is not a list is rejected", True)

print("\n9. Queries")
sq = make_session("query.db")
add_jobs(sq)
rows = sq.query(JobModel).filter(JobModel.applied == True).all()  # noqa: E712
qs = build_queries(rows, datetime(2026, 8, 1))
q0 = qs[0]
check("first query is the shared one: date-bounded, spam included, sent/chats/drafts/job-alert digests excluded",
      q0.startswith("after:2026/08/01 in:anywhere -in:trash -in:sent -in:chats -in:drafts "
                    "-from:jobalerts-noreply -from:jobs-listings"))
check("  ... with the ATS vendors, LinkedIn application mail and application-shaped subjects",
      all(w in q0 for w in ("greenhouse.io", "hire.lever.co", "myworkdayjobs.com", "teamtailor",
                            "from:linkedin.com", '"thank you for applying"', '"application status"',
                            '"application update"', '"interview invitation"', '"invitation to interview"',
                            '"thank you for your application"')))
check("  ... and the assessment/scheduling platforms as senders",
      all(w in q0 for w in ("hackerrank.com", "codility.com", "codesignal.com", "testgorilla.com",
                            "hackerearth.com", "mettl.com", "imocha.io", "calendly.com", "goodtime.io")))
check("  ... but no bare subject words that newsletters and alerts also use",
      not any(w in q0 for w in (" OR interview", "OR assessment", '"next steps"', "candidacy", '"offer letter"')))
joined = " ".join(qs[1:])
check("later queries name each applied company's brand word, not unapplied-only ones",
      all(w in joined for w in ("treyco", "northwind", "adatum", "wingtip", "proseware", "litware")))
many = [JobModel(company_name=f"Company{chr(97 + i % 26)}{chr(97 + i // 26)}x", job_title="Engineer",
                 job_url="https://example.com/j", applied=True, module4_submitted_at=T0,
                 last_seen_at=T0, first_seen_at=T0) for i in range(60)]
qs2 = build_queries(many, datetime(2026, 8, 1))
check("60 companies -> brand words are split into batches of 25", len(qs2) == 1 + 3, str(len(qs2)))
check("no query is unreasonably long", max(len(q) for q in qs2) < 1500)
check("no applied jobs -> just the shared query", len(build_queries([], datetime(2026, 8, 1))) == 1)

print("\n10. Reply funnel")
sf = make_session("funnel.db")
idf = add_jobs(sf)
check("before any run the funnel says it has not checked yet", not reply_funnel(sf).checked
      and "not checked yet" in reply_funnel(sf).render())
tracker.track_replies(sf, JsonDumpSource(dump, own_addresses=[ME]), days=120, no_reply_weeks=4, now=NOW)
f = reply_funnel(sf, no_reply_weeks=4)
eq("funnel counts (flagged rows do not count)",
   (f.applied, f.confirmed, f.heard_back, f.assessment, f.interview, f.offer, f.rejected,
    f.no_reply, f.needs_look), (8, 3, 4, 1, 1, 1, 3, 3, 1))
eq("funnel line", f.render(),
   "replies: applied 8 -> heard back 4 -> interviews 1 -> offers 1 "
   "(confirmed 3, rejected 3, assessments 1, no reply 4+ wks 3, needs a look 1)")
check("a job rejected after an interview still counts as interviewed (history, not latest)",
      f.interview == 1 and sf.get(JobModel, idf["j3"]).reply_outcome == "rejected")
f_since = reply_funnel(sf, since=T0 + timedelta(days=30))
eq("since= limits to applications sent after that time", f_since.applied, 1)
eq("to_json round-trips through ReplyFunnel", ReplyFunnel(**f.to_json()).render(), f.render())

print("\n11. Migration of an old database, and robustness without the columns")
from db import database  # noqa: E402
import main  # noqa: E402

database.init_db()
with database.engine.begin() as conn:
    for col in ("reply_outcome", "reply_outcome_at", "reply_count", "reply_last_checked_at"):
        conn.execute(text(f"ALTER TABLE jobs DROP COLUMN {col}"))
    conn.execute(text("DROP TABLE job_replies"))
    conn.execute(text("INSERT INTO jobs (company_name, job_title, job_url, applied, referred_json, "
                      "first_seen_at, last_seen_at, metadata_json, module2_attempted, module4_attempts) "
                      "VALUES ('Treyco','Backend Engineer','https://example.com/1',1,'[]',"
                      "'2026-09-01','2026-09-01','{}',0,0)"))
cols = {c["name"] for c in inspect(database.engine).get_columns("jobs")}
check("old database lacks the reply columns and table", "reply_outcome" not in cols
      and not inspect(database.engine).has_table("job_replies"))
runner0 = CliRunner()
res_pq = runner0.invoke(main.cli, ["replies", "--print-queries"])
cols_pq = {c["name"] for c in inspect(database.engine).get_columns("jobs")}
check("--print-queries works on an unmigrated database and migrates nothing (no columns, no table)",
      res_pq.exit_code == 0 and "after:" in res_pq.output and "reply_outcome" not in cols_pq
      and not inspect(database.engine).has_table("job_replies"), res_pq.output[:80])
sess = database.get_session()
check("the funnel is None (not an error) on the old schema", safe_reply_funnel(sess) is None)
from module4 import run_report as rr  # noqa: E402

check("run-report's replies section is None on the old schema, no exception", rr._replies_funnel_json(sess) is None)
sess.close()
database.init_db()
database.init_db()
cols = {c["name"] for c in inspect(database.engine).get_columns("jobs")}
check("init_db adds the four columns and the table", {"reply_outcome", "reply_outcome_at", "reply_count",
      "reply_last_checked_at"} <= cols and inspect(database.engine).has_table("job_replies"))
sess = database.get_session()
row = sess.query(JobModel).one()
check("the old row survives; reply_count defaults to 0", row.company_name == "Treyco" and row.reply_count == 0
      and row.reply_outcome is None)
sess.close()
database.init_db()
eq("running init_db a third time changes nothing", len(inspect(database.engine).get_columns("jobs")),
   len(cols))
sess = database.get_session()
rj = rr._replies_funnel_json(sess)
check("run-report JSON has the replies section once the schema exists", isinstance(rj, dict) and rj["applied"] == 1)
report = rr.RunReport(
    run_log="run_x.log", run_ts="2026-09-01T00:00:00Z", overall="OK", stages=[], budget=None,
    funnel={"apply_rate": None, "submitted": 0, "still_open": 0, "stuck": 0, "not_attempted": 0, "closed": 0},
    job_source="x", jobs_touched=0, jobs_attempted=0, outcomes={},
    attempted_rate={"attempted": 0, "still_open": 0, "submitted": 0, "rate": None},
    clusters=[], carried_over=[], replies=rj)
txt = rr.render_text(report)
check("run-report text carries the replies line", "replies: applied 1" in txt)
report.replies = None
check("... and omits it when there is no data", "replies:" not in rr.render_text(report))
check("report JSON keeps a 'replies' key", "replies" in report.to_json())
sess.close()

print("\n12. `jobo replies` CLI")
sess = database.get_session()
sess.query(JobModel).delete()
sess.commit()
now_real = datetime.now(timezone.utc).replace(tzinfo=None)
t0 = now_real - timedelta(days=45)
idc = add_jobs(sess, t0=t0)
cli_dump = write_dump("cli.json", world_mails(t0) + [own_mail()])
runner = CliRunner()
res = runner.invoke(main.cli, ["replies", "--dump", str(cli_dump), "--own-address", ME])
out_txt = res.output
check("exits 0", res.exit_code == 0, f"{res.exit_code} {res.exception!r}")
check("prints the summary and the funnel line",
      "replies: 5 search(es)" in out_txt or "search(es)" in out_txt)
check("  ... funnel line has the numbers",
      "replies: applied 8 -> heard back 4 -> interviews 1 -> offers 1" in out_txt, out_txt.splitlines()[-6:].__repr__())
check("lists the flagged mails (date, sender domain, subject, category)",
      "Needs a look" in out_txt and "zenith.example.com" in out_txt and "[interview]" in out_txt)
sess.expire_all()
eq("the CLI wrote the history to the database", sess.query(JobReplyModel).count(), 15)
res2 = runner.invoke(main.cli, ["replies", "--dump", str(cli_dump), "--own-address", ME, "--quiet"])
check("rerun: 0 new, exit 0, quiet hides the flagged list",
      res2.exit_code == 0 and "0 new, 15 already known" in res2.output and "Needs a look" not in res2.output)
sess.expire_all()
eq("rerun left the history unchanged", sess.query(JobReplyModel).count(), 15)
res3 = runner.invoke(main.cli, ["replies", "--print-queries"])
check("--print-queries prints the searches and reads no mail",
      res3.exit_code == 0 and res3.output.count("after:") >= 2 and "treyco" in res3.output
      and sess.query(JobReplyModel).count() == 15)
import hashlib  # noqa: E402


class RecordingDump(JsonDumpSource):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.queries: list[str] = []

    def list_ids(self, query, max_messages):
        self.queries.append(query)
        return super().list_ids(query, max_messages)


db_bytes = lambda: hashlib.sha256(Path(os.environ["JOBO_DB_PATH"]).read_bytes()).hexdigest()  # noqa: E731
h_before = db_bytes()
res3b = runner.invoke(main.cli, ["replies", "--print-queries"])
check("--print-queries leaves the database file byte-identical", db_bytes() == h_before and res3b.exit_code == 0)
printed = [ln for ln in res3b.output.splitlines() if ln.startswith("after:")]
rec = RecordingDump(cli_dump, own_addresses=[ME])
sess_rec = database.get_session()
tracker.track_replies(sess_rec, rec)  # real clock, default --days
sess_rec.close()
check("--print-queries prints exactly the queries the run sent (same planner)", printed == rec.queries and len(printed) >= 2,
      f"{len(printed)} printed vs {len(rec.queries)} sent")
orig_path = database.DB_PATH
database.DB_PATH = TMP / "does-not-exist.db"
res_nodb = runner.invoke(main.cli, ["replies", "--print-queries"])
database.DB_PATH = orig_path
check("--print-queries on a missing database says there is nothing to search and creates no file",
      res_nodb.exit_code == 0 and res_nodb.output.strip() == "no applied jobs - nothing to search"
      and not (TMP / "does-not-exist.db").exists(), res_nodb.output)
res_rb = runner.invoke(main.cli, ["replies", "--dump", str(cli_dump), "--own-address", ME, "--rebuild"])
check("--rebuild re-reads every saved mail and still ends in the funnel line",
      res_rb.exit_code == 0 and "re-read 15 saved mail(s)" in res_rb.output
      and "replies: applied 8 -> heard back 4" in res_rb.output, res_rb.output[:160])
res4 = runner.invoke(main.cli, ["replies", "--dump", str(bad)])
check("an unreadable dump exits 1 with a message", res4.exit_code == 1 and "failed" in res4.output)
res5 = runner.invoke(main.cli, ["replies", "--dump", str(cli_dump), "--no-reply-weeks", "8"])
sess.expire_all()
check("--no-reply-weeks is applied (8 weeks: the 4-week no_reply marks go away)",
      res5.exit_code == 0 and "no reply 8+ wks 0" in res5.output, res5.output.splitlines()[-1] if res5.output else "")
res6 = runner.invoke(main.cli, ["replies", "--dump", str(cli_dump)], env={"JOBO_REPLY_NO_REPLY_WEEKS": "4"})
check("JOBO_REPLY_NO_REPLY_WEEKS sets the default", "no reply 4+ wks 3" in res6.output)
res7 = runner.invoke(main.cli, ["funnel"])
check("`jobo funnel` ends with the replies line", res7.exit_code == 0 and "replies: applied 8 -> heard back 4" in res7.output)
res8 = runner.invoke(main.cli, ["--help"])
check("`jobo --help` lists the command", "replies" in res8.output)
sess.close()

print("\n13. Review follow-ups")
from module5.classify import Classification  # noqa: E402
from module5.query import is_safe_brand  # noqa: E402

# --- a newsletter must not flip a rejected job
sn = make_session("flip.db")
idn = add_jobs(sn)
nl = mail("nl1", T0 + timedelta(days=30), LEVER, "Northwind interview prep guide",
          "Join our webinar: interview tips for engineers.")
flip_dump = write_dump("flip.json", [M["m2"], nl])
tracker.track_replies(sn, JsonDumpSource(flip_dump), now=NOW)
sn.expire_all()
j2 = sn.get(JobModel, idn["j2"])
row_nl = reply(sn, "nl1")
check("a newsletter-like mail that matches the job is classified, flagged, and recorded",
      row_nl.job_id == idn["j2"] and row_nl.category == "interview" and row_nl.class_confidence == "low"
      and row_nl.needs_review == 1)
check("... but it does NOT flip the rejected job to interview (only confident rows set an outcome)",
      j2.reply_outcome == "rejected" and j2.reply_count == 1, f"{j2.reply_outcome} {j2.reply_count}")
fl = reply_funnel(sn)
check("... nor does it count in the funnel", fl.interview == 0 and fl.heard_back == 1 and fl.needs_look == 1)
tracker._llm_classify = lambda m_, c, t: ("interview", "invites a call")
try:
    sn2 = make_session("flip2.db")
    idn2 = add_jobs(sn2)
    tracker.track_replies(sn2, JsonDumpSource(flip_dump), now=NOW, llm=True)
    sn2.expire_all()
    check("an LLM-resolved row is confident and does count",
          sn2.get(JobModel, idn2["j2"]).reply_outcome == "interview")
finally:
    tracker._llm_classify = real_llm

# --- no-reply only inside the search window
sw = make_session("window.db")
def job_at(sess_, company, days_ago, outcome=None):
    sub = NOW - timedelta(days=days_ago)
    row = JobModel(company_name=company, job_title="Engineer", job_url=f"https://example.com/{company}",
                   applied=True, module4_submitted_at=sub, first_seen_at=sub, last_seen_at=sub,
                   reply_outcome=outcome, reply_outcome_at=sub if outcome else None)
    sess_.add(row)
    sess_.commit()
    return row.id
w_old = job_at(sw, "Oldco", 200)
w_prior = job_at(sw, "Priorco", 300, "no_reply")
w_in = job_at(sw, "Inco", 40)
sm_w = tracker.track_replies(sw, JsonDumpSource(write_dump("none.json", [])), days=120, no_reply_weeks=4, now=NOW)
sw.expire_all()
check("an application older than the --days window is not marked no_reply (its mail was never searched)",
      sw.get(JobModel, w_old).reply_outcome is None)
check("  ... one already marked on an earlier, wider run keeps its mark",
      sw.get(JobModel, w_prior).reply_outcome == "no_reply")
check("  ... one inside the window and overdue is marked", sw.get(JobModel, w_in).reply_outcome == "no_reply")
eq("  ... and only that one counts as newly marked", sm_w.no_reply_marked, 1)

# --- duplicate inserts (a concurrent run recorded the same id first)
sd = make_session("dup.db")
add_jobs(sd)
engine_d = create_engine(f"sqlite:///{TMP / 'dup.db'}")
other = sessionmaker(bind=engine_d)()


class RacingDump(JsonDumpSource):
    raced = False

    def get(self, message_id):
        mail_ = super().get(message_id)
        if not RacingDump.raced and mail_ is not None:
            RacingDump.raced = True  # another run records this very mail first
            other.add(JobReplyModel(message_id=message_id, job_id=None, received_at=T0, category="other",
                                    classifier="rules", needs_review=0, recorded_at=T0))
            other.commit()
        return mail_


try:
    sm_d = tracker.track_replies(sd, RacingDump(dump, own_addresses=[ME]), now=NOW)
    check("a mail recorded by a concurrent run does not crash the run", True)
    eq("  ... it is counted once, as a duplicate, and the rest are recorded", (sm_d.duplicates, sm_d.new), (1, 14))
    eq("  ... one row per message id", sd.query(JobReplyModel).count(), 15)
except Exception as e:  # noqa: BLE001
    check("a mail recorded by a concurrent run does not crash the run", False, repr(e))
other.close()
check("_insert_reply is INSERT OR IGNORE (True, then False for the same id)",
      tracker._insert_reply(sd, "dup-x", {"received_at": T0, "category": "other", "classifier": "rules",
                                          "needs_review": 0}, T0) is True
      and tracker._insert_reply(sd, "dup-x", {"received_at": T0, "category": "other", "classifier": "rules",
                                              "needs_review": 0}, T0) is False)
sd.rollback()

# --- --max-messages caps the reads and repeated runs work through the backlog
sc = make_session("cap.db")
add_jobs(sc)
counts = []
for _ in range(3):
    tracker.track_replies(sc, JsonDumpSource(dump, own_addresses=[ME]), now=NOW, max_messages=5)
    counts.append(sc.query(JobReplyModel).count())
eq("--max-messages 5 reads at most 5 new mails per run, newest first, and later runs continue", counts, [5, 10, 15])

# --- saved unmatched mail is retried; rebuild re-reads everything
su = make_session("rematch.db")
idu = add_jobs(su)
su.get(JobModel, idu["j1"]).applied = False
su.commit()
zen = [mail(f"z{i:02d}", T0 + timedelta(days=2, minutes=i), "Mia Park <mia@zenith.example.com>", "Quick call?",
            "I'd like to schedule a call to discuss a role at Zenith Robotics.") for i in range(5)]
backlog = [mail(f"t{i:02d}", T0 + timedelta(hours=2, minutes=i), GH, "Thank you for applying to Treyco",
                "Thank you for applying to Treyco.") for i in range(30)]
late_world = [M["m1"], M["m12"]] + zen + backlog


class GetLog(JsonDumpSource):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.gets: list[str] = []

    def get(self, message_id):
        self.gets.append(message_id)
        return super().get(message_id)


late_dump = write_dump("late.json", late_world)
tracker.track_replies(su, GetLog(late_dump), now=T0 + timedelta(days=10))
check("confirmations for a job that is not applied yet are saved unmatched (not flagged: a confirmation)",
      reply(su, "m1").job_id is None and reply(su, "m1").needs_review == 0)
su.get(JobModel, idu["j1"]).applied = True
su.commit()
g = GetLog(late_dump)
sm_u = tracker.track_replies(su, g, now=T0 + timedelta(days=10))
su.expire_all()
check("once the job counts as applied, a saved confirmation is re-read and attached",
      reply(su, "t29").job_id == idu["j1"], f"rematched={sm_u.rematched}")
check("  ... newsletters/codes ('other') and mail that still matches no job are never re-read",
      "m12" not in g.gets and not any(x.startswith("z") for x in g.gets), str(g.gets[:3]))
eq("  ... the retry is capped per run", (len(g.gets), sm_u.rematched), (tracker.UNMATCHED_RETRY_CAP,) * 2)
sm_u2 = tracker.track_replies(su, GetLog(late_dump), now=T0 + timedelta(days=10))
su.expire_all()
eq("  ... and the next run attaches the rest", sm_u2.rematched, 31 - tracker.UNMATCHED_RETRY_CAP)
j1u = su.get(JobModel, idu["j1"])
check("  ... the job's outcome follows", j1u.reply_outcome == "received" and j1u.reply_count == 31,
      f"{j1u.reply_outcome} {j1u.reply_count}")

sr = make_session("rebuild.db")
idr = add_jobs(sr)
real_classify = tracker.classify
tracker.classify = lambda subject, text, frm="": Classification("other", "high", "stub")
try:
    tracker.track_replies(sr, JsonDumpSource(dump, own_addresses=[ME]), now=NOW)
finally:
    tracker.classify = real_classify
check("(setup) rows saved with a stale classifier are all 'other'",
      {r.category for r in sr.query(JobReplyModel)} == {"other"})
tracker.track_replies(sr, JsonDumpSource(dump, own_addresses=[ME]), now=NOW)
check("a normal run does not touch them", {r.category for r in sr.query(JobReplyModel)} == {"other"})
sr.add(JobReplyModel(message_id="ghost", job_id=idr["j1"], received_at=T0, category="received",
                     classifier="rules", class_confidence="high", match_confidence="high", needs_review=0,
                     recorded_at=T0))
sr.commit()
sm_r = tracker.track_replies(sr, JsonDumpSource(dump, own_addresses=[ME]), now=NOW, rebuild=True)
sr.expire_all()
eq("rebuild re-reads the saved mail that is still in the source", sm_r.reprocessed, 15)
check("  ... re-classifies and re-matches it (categories are back)",
      reply(sr, "m1c").category == "offer" and reply(sr, "m2").category == "rejected"
      and reply(sr, "m1c").job_id == idr["j1"])
eq("  ... and recomputes outcomes", sr.get(JobModel, idr["j1"]).reply_outcome, "offer")
check("  ... a saved row whose mail is gone from the source is left as it was",
      reply(sr, "ghost").category == "received" and reply(sr, "ghost").job_id == idr["j1"])
tracker._llm_classify = stub
try:
    sl = make_session("rebuild-llm.db")
    add_jobs(sl)
    tracker.track_replies(sl, JsonDumpSource(amb_dump), now=NOW, llm=True)
finally:
    tracker._llm_classify = real_llm
tracker.track_replies(sl, JsonDumpSource(amb_dump), now=NOW, rebuild=True)
sl.expire_all()
check("rebuild keeps an earlier LLM verdict for a mail the rules are still unsure about",
      reply(sl, "a1").classifier == "llm" and reply(sl, "a1").category == "interview")

# --- brand words in the searches
check("short and common single words are never bare from: terms",
      not any(is_safe_brand(w) for w in ("one", "data", "meta", "apple", "amazon", "visa", "delta", "target",
                                          "square", "block", "scale", "notion", "open", "true", "aba")))
check("a specific brand, a tenant and a multi-word brand are searchable",
      all(is_safe_brand(w) for w in ("treyco", "northwind", "harbor point")) and not is_safe_brand("open data"))
common_rows = [JobModel(company_name=c, job_title="Engineer", job_url="https://example.com/x", applied=True,
                        module4_submitted_at=T0, first_seen_at=T0, last_seen_at=T0)
               for c in ("Apple", "Data Labs", "Block Inc", "One", "Meta", "Harbor Point", "Open Data Systems",
                         "Treyco", "Zq")]
bq = build_queries(common_rows, datetime(2026, 8, 1))
brand_part = " ".join(bq[1:])
check("a company called Apple/Data/Block/One/Meta/Zq adds no from: term, the safe ones do",
      len(bq) == 2 and 'from:("harbor point" OR treyco)' in brand_part, brand_part)
check("the shared query still covers those companies through the ATS/application clauses",
      "greenhouse.io" in bq[0] and '"your application"' in bq[0])

# --- run-report wiring (build_report -> replies)
run_log = TMP / "run_x.log"
run_log.write_text("[2026-09-01 10:00:00] === pipeline starting ===\n[2026-09-01 10:30:00] === run complete ===\n")
sess = database.get_session()
rep_ = rr.build_report(sess, run_log, verdicts_path=TMP / "none.jsonl", update_ledger=False)
check("build_report fills the 'replies' section from the database",
      isinstance(rep_.replies, dict) and rep_.replies["applied"] == 8, str(rep_.replies))
check("  ... the JSON report carries it and the text report prints the line",
      rep_.to_json()["replies"]["applied"] == 8 and "replies: applied 8 -> heard back 4" in rr.render_text(rep_))
sess.close()

print("\n14. Real-inbox review round: flags, confirmations, brands")
from module5.tracker import _needs_review  # noqa: E402

nr = lambda *a, **k: _needs_review(*a, **k)  # noqa: E731
check("needs_review: unmatched rejected/interview/assessment/offer are flagged at ANY confidence",
      all(nr(None, c, conf, "rules", None) == 1 for c in ("rejected", "interview", "assessment", "offer")
          for conf in ("high", "low")))
check("  ... except a bare 'interview'/'assessment' word on an unmatched mail",
      nr(None, "interview", "low", "rules", None, True) == 0)
check("matched substantive: flagged at low class confidence, or a low match; not otherwise",
      nr(5, "rejected", "low", "rules", "high") == 1 and nr(5, "rejected", "high", "rules", "low") == 1
      and nr(5, "rejected", "high", "rules", "high") == 0 and nr(5, "rejected", "high", "rules", "medium") == 0)
check("  ... an LLM-resolved class is not 'low' any more",
      nr(5, "interview", "low", "llm", "high") == 0 and nr(5, "interview", "low", "llm", "low") == 1)
check("'received' (any confidence, matched or not) and 'other' are never flagged",
      all(nr(j, c, conf, "rules", m, False, "no rule matched") == 0 for j in (None, 5)
          for c in ("received", "other") for conf in ("high", "low") for m in (None, "low", "high")))
CANC = "interview cancelled, no new time"
check("... except a MATCHED 'other/low' read as a cancelled interview with no new time",
      nr(5, "other", "low", "rules", "high", False, CANC) == 1 and nr(5, "other", "low", "rules", "low", False, CANC) == 1
      and nr(None, "other", "low", "rules", None, False, CANC) == 0
      and nr(5, "other", "low", "llm", "high", False, CANC) == 0
      and nr(5, "other", "high", "rules", "high", False, CANC) == 0)

sx = make_session("review.db")
idx = add_jobs(sx)
newsletter = mail("w1", T0 + timedelta(days=15), "Zenith <news@zenith.example.com>", "Our interview with a founder",
                  "Read our interview with the founder of Zenith Robotics.")
risk = mail("w2", T0 + timedelta(days=16), "Zenith <news@zenith.example.com>", "Risk assessment trends",
            "A risk assessment of cloud costs.")
strong_un = mail("w3", T0 + timedelta(days=17), "Mia Park <mia@zenith.example.com>", "Quick call?",
                 "I'd like to schedule a call to discuss a role.")
weak_matched = mail("w4", T0 + timedelta(days=18), LEVER, "Northwind interview prep guide", "Interview tips inside.")
interest = mail("w5", T0 + timedelta(days=19), LEVER, "Your interest in Northwind", "Thank you for your interest in Northwind.")
tracker.track_replies(sx, JsonDumpSource(write_dump("review.json", [newsletter, risk, strong_un, weak_matched, interest])),
                      now=T0 + timedelta(days=22))
sx.expire_all()
check("a newsletter 'our interview with X' and 'risk assessment' are not flagged when unmatched",
      reply(sx, "w1").job_id is None and reply(sx, "w1").needs_review == 0
      and reply(sx, "w2").job_id is None and reply(sx, "w2").needs_review == 0)
check("an unmatched mail with a strong interview signal is flagged", reply(sx, "w3").needs_review == 1)
check("the same weak word on a mail that matches a job IS flagged (a person can check it)",
      reply(sx, "w4").job_id == idx["j2"] and reply(sx, "w4").needs_review == 1)
check("a low-confidence 'received' matched to a job is not flagged and does not count either",
      reply(sx, "w5").category == "received" and reply(sx, "w5").class_confidence == "low"
      and reply(sx, "w5").needs_review == 0 and sx.get(JobModel, idx["j2"]).reply_outcome is None
      and sx.get(JobModel, idx["j2"]).reply_count == 0)

# ---- same-company ties
sm2 = make_session("ties.db")
def add_job(sess_, company, title, url, sub):
    row = JobModel(company_name=company, job_title=title, job_url=url, applied=True,
                   module4_submitted_at=sub, first_seen_at=sub, last_seen_at=sub)
    sess_.add(row)
    sess_.commit()
    return row.id
ja = add_job(sm2, "Litware", "Backend Platform Engineer", "https://careers.litware.example.com/jobs/R10001", T0)
jb = add_job(sm2, "Litware", "Frontend Engineer", "https://careers.litware.example.com/jobs/R10002", T0 + timedelta(days=1))
infos2 = [job_info(r) for r in sm2.query(JobModel)]
LW = "Litware Careers <careers@litware.example.com>"
generic = as_mail(mail("g1", T0 + timedelta(days=2), LW, "Thank you for applying to Litware", "We received your application."))
r = match_mail(generic, infos2)
check("(baseline) two Litware jobs and a generic confirmation: the latest application, low", r.job_id == jb and r.confidence == "low")
r = match_mail(generic, infos2, is_confirmation=True, confirmed_ids={jb})
check("a confirmation prefers the application that has none yet (one confirmation per application)",
      r.job_id == ja and r.confidence == "medium", f"{r.job_id} {r.confidence} {r.reason}")
r = match_mail(generic, infos2, is_confirmation=True, confirmed_ids={ja, jb})
check("  ... all confirmed already: back to the latest, low", r.job_id == jb and r.confidence == "low")
r = match_mail(generic, infos2, is_confirmation=False, confirmed_ids={jb})
check("  ... only a confirmation looks at the confirmed set", r.job_id == jb and r.confidence == "low")
by_id_mail = as_mail(mail("g2", T0 + timedelta(days=2), LW, "Thank you for applying to Litware", "Reference R10001. Thanks."))
r = match_mail(by_id_mail, infos2)
check("a job/requisition number in the mail and the job's URL settles a tie", r.job_id == ja and r.confidence == "high",
      f"{r.job_id} {r.confidence} {r.reason}")
partial = as_mail(mail("g3", T0 + timedelta(days=2), LW, "Thank you for applying to Litware - Platform", "Thanks."))
r = match_mail(partial, infos2)
check("partial title words (1 of 3) still break a tie, at medium confidence",
      r.job_id == ja and r.confidence == "medium", f"{r.job_id} {r.confidence} {r.reason}")
sub_only = as_mail(mail("g4", T0 + timedelta(days=2), "Greenhouse <no-reply@us.greenhouse-mail.io>",
                        "Your application to Litware", "Thanks."))
sm3_ = make_session("ties2.db")
jc = add_job(sm3_, "Litware", "Backend Platform Engineer", "https://boards.greenhouse.io/other/jobs/1", T0)
jd = add_job(sm3_, "Litware", "Frontend Engineer", "https://careers.litware.example.com/jobs/2", T0 + timedelta(days=1))
infos3 = [job_info(r) for r in sm3_.query(JobModel)]
r = match_mail(sub_only, infos3)
check("company named only in the subject and several jobs at that company: low, never medium",
      r.job_id is not None and r.confidence == "low", f"{r.confidence} {r.reason}")
single = make_session("single.db")
add_job(single, "Litware", "Backend Platform Engineer", "https://boards.greenhouse.io/other/jobs/1", T0)
r = match_mail(sub_only, [job_info(x) for x in single.query(JobModel)])
check("  ... one job at that company: the subject alone is still enough (not downgraded)", r.confidence != "low")

# tracker-level: the confirmation assigned in arrival order
st = make_session("order.db")
jx = add_job(st, "Litware", "Frontend Engineer", "https://careers.litware.example.com/jobs/f", T0)
jy = add_job(st, "Litware", "Backend Engineer", "https://careers.litware.example.com/jobs/b", T0 + timedelta(days=1))
c1 = mail("c1", T0 + timedelta(days=1, hours=1), LW, "Thank you for applying to Litware - Backend Engineer", "Received.")
c2 = mail("c2", T0 + timedelta(days=1, hours=2), LW, "Thank you for applying to Litware", "We have received your application.")
tracker.track_replies(st, JsonDumpSource(write_dump("order.json", [c2, c1])), now=T0 + timedelta(days=5))
check("the generic confirmation goes to the application that has none yet (mails taken oldest first)",
      reply(st, "c1").job_id == jy and reply(st, "c2").job_id == jx and reply(st, "c2").match_confidence == "medium",
      f"c1={reply(st, 'c1').job_id} c2={reply(st, 'c2').job_id}")

# ---- brand matching misses
sb = make_session("brands.db")
jh = add_job(sb, "Harbor Point", "Support Engineer", "https://careers.example.com/h", T0)
jbk = add_job(sb, "Block Party", "Events Lead", "https://careers.example.com/b", T0)
jxq = add_job(sb, "XQZ Systems", "Analyst", "https://careers.example.com/x", T0)
jzd = add_job(sb, "Zed Inc", "Writer", "https://careers.example.com/z", T0)
infosb = [job_info(r) for r in sb.query(JobModel)]
r = match_mail(as_mail(mail("b1", T0 + timedelta(days=1), "Recruiting <jobs@harbor.example>", "Your application",
                            "Thank you for applying to Harbor Point.")), infosb)
check("multi-word brand: the sender's domain is the first word and the full name is in the mail",
      r.job_id == jh and "first word" in r.reason, r.reason)
r = match_mail(as_mail(mail("b2", T0 + timedelta(days=1), "Recruiting <jobs@harbor.example>", "Your application",
                            "Thank you for applying. Harbor is hiring.")), infosb)
check("  ... but not when the full name is absent from display name, subject and body", r.job_id is None, r.reason)
r = match_mail(as_mail(mail("b3", T0 + timedelta(days=1), "Recruiting <jobs@block.example>", "Your application",
                            "Thank you for applying to Block Party.")), infosb)
check("  ... a common first word ('block') never gives a domain signal", "first word" not in r.reason, r.reason)
r = match_mail(as_mail(mail("b4", T0 + timedelta(days=1), "XQZ Talent <hr@mailer.example>", "Hello", "Thanks.")), infosb)
check("an all-caps 2-3 letter acronym matches as a whole word in the sender's display name",
      r.job_id == jxq, r.reason)
r = match_mail(as_mail(mail("b5", T0 + timedelta(days=1), "Careers <hr@mailer.example>", "Re: XQZ opening", "Thanks.")), infosb)
check("  ... or in the subject", r.job_id == jxq, r.reason)
r = match_mail(as_mail(mail("b6", T0 + timedelta(days=1), "Careers <hr@mailer.example>", "Hello",
                            "Thank you for applying to XQZ Systems. XQZ will reply.")), infosb)
check("  ... but never from the body alone", r.job_id is None, r.reason)
r = match_mail(as_mail(mail("b7", T0 + timedelta(days=1), "Xqz Talent <hr@mailer.example>", "Hello", "Thanks.")), infosb)
check("  ... and only in capitals: 'Xqz' does not match", r.job_id is None, r.reason)
r = match_mail(as_mail(mail("b8", T0 + timedelta(days=1), "Zed Talent <hr@mailer.example>", "Zed update", "Zed zed.")), infosb)
check("a short name that is not an acronym ('Zed Inc') gives no brand signal at all", r.job_id is None, r.reason)
r = match_mail(as_mail(mail("b9", T0 + timedelta(days=1), "Careers Team <hr@xqz.example>", "Hello", "Thanks.")), infosb)
check("  ... the sender's domain being exactly the short name counts too (a domain signal)",
      r.job_id == jxq and "sender domain" in r.reason, r.reason)

# --- review round 2
print("\n15. Review round 2")
# short brand: domain label equals the name exactly
sz = make_session("short.db")
jz = add_job(sz, "Zub", "Support Engineer", "https://careers.example.com/zub1", T0)
infosz = [job_info(r) for r in sz.query(JobModel)]
r = match_mail(as_mail(mail("s1", T0 + timedelta(days=1), "Talent <talent@zub.example>", "Hello", "Thanks for your time.")), infosz)
check("a short brand ('Zub') matches when the sender's domain label is exactly that name", r.job_id == jz, r.reason)
r = match_mail(as_mail(mail("s2", T0 + timedelta(days=1), "Talent <talent@mail.zub.example>", "Hello", "Thanks.")), infosz)
check("  ... also from a subdomain of it", r.job_id == jz, r.reason)
r = match_mail(as_mail(mail("s3", T0 + timedelta(days=1), "Talent <talent@zubair.example>", "Hello", "Thanks.")), infosz)
check("  ... but not a longer domain that merely starts with it", r.job_id is None, r.reason)
r = match_mail(as_mail(mail("s4", T0 + timedelta(days=1), "News <news@mailer.example>", "Weekly roundup",
                            "Zub zub zub. Our zub story, and another zub.")), infosz)
check("an unrelated mail with the 3-letter word in the body still does not match", r.job_id is None, r.reason)
r = match_mail(as_mail(mail("s5", T0 + timedelta(days=1), "Zub Team <hello@mailer.example>", "Zub update", "Hello.")), infosz)
check("... and neither does a lower-case name in the display name or subject", r.job_id is None, r.reason)

# rebuild must keep links for mail older than --days
srb = make_session("rebuild-old.db")
idb = add_jobs(srb)
rej = mail("rb1", T0 + timedelta(days=20), LEVER, "Your application to Northwind - Data Engineer",
           "After careful consideration we have decided to move forward with other candidates.")
conf = mail("rb2", T0 + timedelta(hours=30), LEVER, "Thank you for applying to Northwind - Data Engineer",
            "We have received your application for Data Engineer.")
rb_dump = write_dump("rb.json", [rej, conf])
tracker.track_replies(srb, JsonDumpSource(rb_dump), days=120, now=T0 + timedelta(days=25))
srb.expire_all()
check("(setup) the rejection is matched and sets the outcome at T",
      reply(srb, "rb1").job_id == idb["j2"] and srb.get(JobModel, idb["j2"]).reply_outcome == "rejected")
late = T0 + timedelta(days=25 + 200)
sm_rb = tracker.track_replies(srb, JsonDumpSource(rb_dump), days=120, now=late, rebuild=True)
srb.expire_all()
check("rebuild 200 days later keeps the job link of mail older than --days",
      reply(srb, "rb1").job_id == idb["j2"] and reply(srb, "rb2").job_id == idb["j2"], str(sm_rb.reprocessed))
check("  ... and the outcome", srb.get(JobModel, idb["j2"]).reply_outcome == "rejected"
      and srb.get(JobModel, idb["j2"]).reply_count == 2)
check("  ... and the after-submission check still applies on a rebuild",
      match_mail(as_mail(rej), [job_info(srb.get(JobModel, idb["j2"]))], now=late, days=None).job_id == idb["j2"]
      and match_mail(as_mail(mail("rb3", T0 - timedelta(days=5), LEVER, "Thank you for applying to Northwind", "x")),
                     [job_info(srb.get(JobModel, idb["j2"]))], now=late, days=None).job_id is None)

# rebuild pages through ALL saved rows, whatever --max-messages says
sp = make_session("rebuild-all.db")
add_jobs(sp)
tracker.track_replies(sp, JsonDumpSource(dump, own_addresses=[ME]), now=NOW)
sm_p = tracker.track_replies(sp, JsonDumpSource(dump, own_addresses=[ME]), now=NOW, rebuild=True, max_messages=3)
eq("rebuild with --max-messages 3 still re-reads all 15 saved mails", sm_p.reprocessed, 15)
many_rows = [mail(f"pg{i:03d}", T0 + timedelta(hours=1, minutes=i), GH, "Thank you for applying to Treyco", "Thank you for applying.")
             for i in range(1230)]
sp2 = make_session("rebuild-paged.db")
add_jobs(sp2)
big = write_dump("big.json", many_rows)
tracker.track_replies(sp2, JsonDumpSource(big), now=NOW, max_messages=5000)
eq("(setup) 1230 saved rows", sp2.query(JobReplyModel).count(), 1230)
sm_p2 = tracker.track_replies(sp2, JsonDumpSource(big), now=NOW, rebuild=True, max_messages=10)
eq("rebuild pages through 1230 saved rows (more than one page)", sm_p2.reprocessed, 1230)

# cancelled interview: matched -> flagged; the outcome is untouched
sc2 = make_session("cancel.db")
idc2 = add_jobs(sc2)
cancel = mail("cx1", T0 + timedelta(days=22), LEVER, "Update on your Northwind interview",
              "Unfortunately we have to cancel your interview for the Data Engineer role.")
tracker.track_replies(sc2, JsonDumpSource(write_dump("cancel.json", [M["m2"], cancel])), now=NOW)
sc2.expire_all()
cx = reply(sc2, "cx1")
check("a matched cancelled-interview mail is other/low and flagged for a look",
      cx.job_id == idc2["j2"] and cx.category == "other" and cx.class_confidence == "low" and cx.needs_review == 1,
      f"{cx.category} {cx.class_confidence} {cx.needs_review}")
check("  ... it does not touch the outcome (still rejected)", sc2.get(JobModel, idc2["j2"]).reply_outcome == "rejected")
eq("  ... and shows in the needs-a-look count", reply_funnel(sc2).needs_look, 1)

# advice about rescheduling must not flip a rejection
sa = make_session("advice.db")
ida = add_jobs(sa)
advice = mail("ad1", T0 + timedelta(days=22), "Northwind Careers <careers@northwind.example.com>",
              "How to reschedule your interview without hurting your chances",
              "Our newsletter guide: how to reschedule your interview without hurting your chances.")
tracker.track_replies(sa, JsonDumpSource(write_dump("advice.json", [M["m2"], advice])), now=NOW)
sa.expire_all()
ra = reply(sa, "ad1")
check("a how-to-reschedule newsletter from the company is not a confident interview",
      not (ra.category == "interview" and ra.class_confidence == "high"), f"{ra.category} {ra.class_confidence}")
check("  ... and does not flip the rejected job", sa.get(JobModel, ida["j2"]).reply_outcome == "rejected")

# invitations containing rejection-looking phrases still count as interviews
si = make_session("invite.db")
idi = add_jobs(si)
inv = mail("iv1", T0 + timedelta(days=12), ASHBY, "Next steps with Adatum",
           "After careful consideration, we would like to invite you to an interview. If this time slot is no "
           "longer available, please pick another.")
tracker.track_replies(si, JsonDumpSource(write_dump("invite.json", [inv])), now=NOW)
si.expire_all()
check("an invitation with 'after careful consideration' and 'no longer available' sets the outcome interview",
      reply(si, "iv1").category == "interview" and si.get(JobModel, idi["j3"]).reply_outcome == "interview")

# LinkedIn template rows: weak rejection, flagged, never counted
sl2 = make_session("li.db")
idl = add_jobs(sl2)
li = mail("li1", T0 + timedelta(days=12), LI, "Your application to Support Engineer at Proseware", "Your application to Support Engineer at Proseware")
tracker.track_replies(sl2, JsonDumpSource(write_dump("li.json", [M["m5"], li])), now=NOW)
sl2.expire_all()
rl = reply(sl2, "li1")
check("LinkedIn's 'Your application to <role> at <company>' matches the job, is rejected/low and flagged",
      rl.job_id == idl["j5"] and rl.category == "rejected" and rl.class_confidence == "low" and rl.needs_review == 1)
check("  ... but does not set the outcome or count in the funnel",
      sl2.get(JobModel, idl["j5"]).reply_outcome in ("received", "no_reply") and reply_funnel(sl2).rejected == 0)

# zero applied jobs: nothing printed, nothing sent
sz0 = make_session("zero.db")
sz0.add(JobModel(company_name="Treyco", job_title="Engineer", job_url="https://example.com/1", applied=False,
                 first_seen_at=T0, last_seen_at=T0))
sz0.commit()
rec0 = RecordingDump(dump)
sm0 = tracker.track_replies(sz0, rec0, now=NOW)
check("with zero applied jobs the run sends no search and reads nothing",
      rec0.queries == [] and sm0.queries == 0 and sm0.fetched == 0)
eq("... and the planner returns no queries", tracker.run_queries(sz0, NOW, 120), [])

print("\n16. Review round 3: matching")
s6 = make_session("r3.db")
jone = add_job(s6, "One Ltd", "Support Engineer", "https://careers.example.com/one", T0)
jbox = add_job(s6, "Box Inc", "Support Engineer", "https://careers.example.com/box", T0)
jorc = add_job(s6, "Oracle", "Support Engineer", "https://careers.example.com/orc", T0)
jzed = add_job(s6, "Zub", "Support Engineer", "https://careers.example.com/zub", T0)
infos6 = [job_info(r) for r in s6.query(JobModel)]
def m6(frm, subj, body="Thanks."):
    return match_mail(as_mail(mail("r3" + str(abs(hash((frm, subj)))), T0 + timedelta(days=2), frm, subj, body)), infos6)
r = m6("Billing <support@one.example>", "Your invoice")
check("'One Ltd' does not match billing mail from a sender whose domain is just 'one'", r.job_id is None, r.reason)
r = m6("Billing <billing@box.example>", "Your receipt")
check("'Box Inc' does not match a billing mail from a sender whose domain is just 'box'", r.job_id is None, r.reason)
r = m6("Talent <talent@zub.example>", "Hello")
check("(control) a short, uncommon name still matches by its exact sender domain", r.job_id == jzed, r.reason)
check("the common-word list keeps 'one' and 'box' out of exact-domain matching",
      "one" in COMMON_BRAND_WORDS and "box" in COMMON_BRAND_WORDS)

check("employer_brands drops 'Oracle' (white-label list), so job_info has no brands but a name_brand",
      infos6[2].brands == () and infos6[2].name_brand == "oracle", str((infos6[2].brands, infos6[2].name_brand)))
r = m6("Oracle Recruiting <jobs@oracle.example>", "Application received")
check("a one-word company that employer_brands drops matches by its sender domain", r.job_id == jorc, r.reason)
r = m6("Oracle Careers <noreply@mailer.example>", "Application received")
check("  ... by the sender display name", r.job_id == jorc, r.reason)
r = m6("Careers <noreply@mailer.example>", "Your application to Oracle")
check("  ... but not by the subject alone (sender domain or a display name starting with it only)",
      r.job_id is None, r.reason)
r = m6("Careers <noreply@mailer.example>", "Application received", "Thanks. We also work with Oracle partners.")
check("  ... but never by the body alone", r.job_id is None, r.reason)
check("  ... and the fallback name is never used to build queries",
      "oracle" not in " ".join(build_queries([s6.get(JobModel, jorc)], datetime(2026, 8, 1))[1:]))
check("a multi-word or unusual company does not get a name_brand", infos6[0].name_brand == "" and infos6[3].name_brand == "")

print("\n17. Review round 3: flags and outcomes for the new rules")
s7 = make_session("r3b.db")
id7 = add_jobs(s7)
mixed = [
    M["m2"],
    mail("q1", T0 + timedelta(days=22), LEVER, "Interview on Thursday",
         "Unfortunately the interviewer is ill on Thursday, so Sam will take the call instead. We wish you all the best."),
    mail("q2", T0 + timedelta(days=23), LEVER, "Update on your application",
         "Thank you for taking the time to interview with our team. After careful consideration, we have decided "
         "not to take your application further."),
]
tracker.track_replies(s7, JsonDumpSource(write_dump("r3b.json", mixed)), now=NOW)
s7.expire_all()
check("a post-interview rejection is a confident rejection that counts",
      reply(s7, "q2").category == "rejected" and reply(s7, "q2").class_confidence == "high"
      and reply(s7, "q2").needs_review == 0 and s7.get(JobModel, id7["j2"]).reply_outcome == "rejected"
      and s7.get(JobModel, id7["j2"]).reply_count == 2)
check("a farewell after 'unfortunately' in an interview mail is not confident, and flagged for a look",
      reply(s7, "q1").class_confidence == "low" and reply(s7, "q1").needs_review == 1)

print("\n18. Review round 4: one-word vendor-named company fallback is narrow")
s8 = make_session("r4.db")
jq = add_job(s8, "Oracle", "Support Engineer", "https://careers.example.com/o1", T0)
jg = add_job(s8, "Google", "Support Engineer", "https://careers.example.com/g1", T0)
jt = add_job(s8, "Global Services Ltd", "Support Engineer", "https://careers.example.com/t1", T0)
jw = add_job(s8, "Workday", "Support Engineer", "https://careers.example.com/w1", T0)
infos8 = [job_info(r) for r in s8.query(JobModel)]
check("only a name employer_brands drops BECAUSE it is on the vendor list gets the fallback",
      [i.name_brand for i in infos8] == ["oracle", "", "", "workday"], str([i.name_brand for i in infos8]))
def m8(frm, subj, body="Thanks."):
    return match_mail(as_mail(mail("r4" + str(abs(hash((frm, subj)))), T0 + timedelta(days=2), frm, subj, body)), infos8)
r = m8("Quillmark via Oracle Cloud <no-reply@oraclecloud.com>", "Your application to Quillmark")
check("'Quillmark via Oracle Cloud <no-reply@oraclecloud.com>' does not match the Oracle job", r.job_id is None, r.reason)
r = m8("Oracle Recruiting <jobs@oraclecloud.com>", "Application received")
check("  ... unless the display name STARTS with the name (and is not 'X via <vendor>')", r.job_id == jq, r.reason)
r = m8("Oracle Talent <talent@oracle.example>", "Thanks for applying")
check("Oracle's own careers mail (display name and own domain) still matches", r.job_id == jq, r.reason)
r = m8("Careers <noreply@oracle.example>", "Thanks for applying")
check("  ... and by its own sender domain alone", r.job_id == jq, r.reason)
r = m8("Google Calendar <calendar-notification@google.com>", "Invitation: Quillmark interview @ Thu 10:00",
       "Quillmark invited you to an interview.")
check("a Google Calendar invite for another company matches neither Oracle nor a company called Google",
      r.job_id is None, r.reason)
r = m8("Quillmark Talent <no-reply@us.greenhouse-mail.io>", "Your application to Quillmark - Oracle experience",
       "Thank you for applying. We use Oracle databases.")
check("Greenhouse vendor mail for another company does not match the Oracle job", r.job_id is None, r.reason)
r = m8("Lever Notifications <no-reply@hire.lever.co>", "Application received for Quillmark")
check("Lever / iCIMS style vendor mail for another company matches nothing", r.job_id is None, r.reason)
r = m8("Quillmark via iCIMS <no-reply@icims.com>", "Application received")
check("  ... also 'X via <vendor>' from a different vendor", r.job_id is None, r.reason)
r = m8("Workday Careers <talent@myworkday.com>", "Application received")
check("a company called Workday matches mail whose display name starts with Workday", r.job_id == jw, r.reason)
r = m8("Quillmark via Workday <talent@myworkday.com>", "Application received")
check("  ... but not 'Quillmark via Workday'", r.job_id is None, r.reason)

print("\n19. Review round 4: tracker-level regressions")
s9 = make_session("r4b.db")
id9 = add_jobs(s9)
reg = [
    mail("n1", T0 + timedelta(days=5), "Wingtip Careers <careers@wingtip.example.com>", "Your application is incomplete",
         "Finish your application for Security Analyst. The position will close soon. Unfortunately you have not "
         "completed it."),
    mail("n2", T0 + timedelta(days=21), LEVER, "Thank you for applying to Northwind",
         "Thank you for applying to Northwind. We are pursuing other candidates for the Data Engineer role."),
    mail("n3", T0 + timedelta(days=6), "Litware Careers <careers@litware.example.com>",
         "Litware Engineering Summit 2026 - application update",
         "Thank you for applying to Litware. We will not be moving forward with your application."),
]
tracker.track_replies(s9, JsonDumpSource(write_dump("r4b.json", reg)), now=NOW)
s9.expire_all()
check("a nudge that also says 'the position will close soon' and 'unfortunately you have not completed' is other, "
      "not flagged, no outcome", reply(s9, "n1").category == "other" and reply(s9, "n1").needs_review == 0
      and s9.get(JobModel, id9["j4"]).reply_outcome in (None, "no_reply"))
check("'we are pursuing other candidates' with thank-you wording is a confident rejection that counts",
      reply(s9, "n2").category == "rejected" and reply(s9, "n2").class_confidence == "high"
      and s9.get(JobModel, id9["j2"]).reply_outcome == "rejected")
check("an event-looking subject with a strong rejection phrase is a rejection",
      reply(s9, "n3").category == "rejected" and reply(s9, "n3").class_confidence == "high")

print("\n20. Review round 5: outcomes through the tracker")
s10 = make_session("r5.db")
id10 = add_jobs(s10)
SIGN = "\n\n-- \nSam Rivera, Recruiter\nBook time with me: https://calendly.com/example-recruiter/30min"
r5 = [
    mail("v1", T0 + timedelta(days=21), LEVER, "Update on your application",
         "After careful consideration, we have decided not to take your application further." + SIGN),
    mail("v2", T0 + timedelta(days=4), "Proseware Careers <careers@proseware.example.com>", "Update on your application",
         "Thank you for your availability last week and for interviewing with us. After careful consideration, we "
         "have decided not to take your application further."),
    mail("v3", T0 + timedelta(days=6), "Litware Careers <careers@litware.example.com>", "Application received",
         "We have received your application for Frontend Engineer. Should we decide to move forward with other "
         "candidates, we will let you know by email."),
]
tracker.track_replies(s10, JsonDumpSource(write_dump("r5.json", r5)), now=NOW)
s10.expire_all()
check("a rejection with a recruiter calendly signature is a confident rejection and sets the outcome",
      reply(s10, "v1").category == "rejected" and reply(s10, "v1").class_confidence == "high"
      and reply(s10, "v1").needs_review == 0 and s10.get(JobModel, id10["j2"]).reply_outcome == "rejected")
check("  ... also with 'your availability' / 'interviewing' wording in an earlier sentence",
      reply(s10, "v2").category == "rejected" and s10.get(JobModel, id10["j5"]).reply_outcome == "rejected")
check("a confirmation with a conditional 'should we decide to move forward with other candidates' stays received",
      reply(s10, "v3").category == "received" and s10.get(JobModel, id10["j6"]).reply_outcome in ("received", "no_reply"))

passed = sum(1 for _l, ok, _n in results if ok)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
