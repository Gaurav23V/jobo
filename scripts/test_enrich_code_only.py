#!/usr/bin/env python
"""The guarantees of enrich being plain code, on the database setup the app really uses.

  * no model and no service: a whole batch is enriched with every socket refused;
  * every row counted as succeeded is in the database (worker threads sharing the
    one SQLite connection used to lose about one row in six);
  * the whole description reaches triage and the email writer;
  * a LinkedIn "Internship" employment type still drops the job before triage.

Offline: saved guest-page HTML, a temp SQLite file through db.database (same
engine and session factory as `jobo enrich`), no browser.
"""
from __future__ import annotations

import contextlib
import logging
import os
import socket
import sys
import tempfile
from datetime import datetime
from pathlib import Path

_TMP = tempfile.TemporaryDirectory(prefix="jobo-enrich-")
os.environ["JOBO_DB_PATH"] = str(Path(_TMP.name) / "jobs.db")  # before db.database is imported
os.environ.pop("JOBO_ENRICH_DELAY_MS_MAX", None)

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from db.database import DB_PATH, get_session, init_db  # noqa: E402
from db.models import JobModel  # noqa: E402
from module2 import linkedin_fetch, linkedin_guest  # noqa: E402
from module2 import runner as m2runner  # noqa: E402
from module3 import job_bundle  # noqa: E402
from module3.prefilter import run_prefilter  # noqa: E402
from module4 import email_apply  # noqa: E402

PASS = 0
FAIL = 0
ROWS = 200
END_MARK = "Last line of the posting: say the word heliotrope."
VIEW = (REPO / "scripts" / "fixtures" / "linkedin_public_view_intern.html").read_text(encoding="utf-8")


def check(label: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


def page(job_id: int) -> linkedin_fetch.ExtractedPageText:
    """What the reader returns for one posting, built by the real guest-page parser."""
    criterion = "Internship" if job_id % 10 == 0 else "Full-time"
    long_part = "<p>Own a service from design to production.</p>" * 400 if job_id == 1 else ""
    html = VIEW.replace("<p>Applications close on 2027-01-31.</p>", f"{long_part}<p>{END_MARK}</p>")
    html = html.replace("            Internship\n", f"            {criterion}\n")
    g = linkedin_guest.parse_guest_posting(html)
    return linkedin_fetch.ExtractedPageText(
        title=g.title, company=g.company, location=g.location, description=g.description,
        employment_type=g.employment_type, structured=g.structured)


@contextlib.contextmanager
def no_sockets(attempts: list):
    def refuse(self, address, *a, **k):
        attempts.append(address)
        raise OSError("network refused by the test")

    saved = socket.socket.connect, socket.socket.connect_ex
    socket.socket.connect = socket.socket.connect_ex = refuse
    try:
        yield
    finally:
        socket.socket.connect, socket.socket.connect_ex = saved


def main() -> int:
    print("enrich is code only")
    logging.disable(logging.CRITICAL)
    assert str(DB_PATH).startswith(_TMP.name), DB_PATH
    init_db()
    session = get_session()
    now = datetime(2026, 11, 3, 10, 0, 0)
    for jid in range(1, ROWS + 1):
        session.add(JobModel(
            id=jid, job_url=f"https://www.linkedin.com/jobs/view/{jid}/", applied=False, referred_json="[]",
            first_seen_at=now, last_seen_at=now, metadata_json="{}", module2_attempted=False, module4_attempts=0))
    session.commit()

    m2runner.playwright_browser_context = lambda: contextlib.nullcontext(object())
    m2runner.extract_linkedin_job = lambda ctx, url: page(int(url.rstrip("/").rsplit("/", 1)[1]))
    attempts: list = []
    with no_sockets(attempts):
        result = m2runner.run_enrich(session)
    check("no row failed for lack of a model", (result.failed, result.errors) == (0, []), repr(result.errors[:2]))
    check("enrich opened no connection of its own", attempts == [], str(attempts[:3]))
    session.close()

    fresh = get_session()
    saved = fresh.query(JobModel).filter(
        JobModel.module2_attempted.is_(True), JobModel.module2_enriched_at.isnot(None),
        JobModel.module2_model == "scrape").count()
    check(f"all {ROWS} rows counted as succeeded are saved",
          result.attempted == result.succeeded == saved == ROWS,
          f"attempted={result.attempted} succeeded={result.succeeded} saved={saved}")

    first = fresh.get(JobModel, 1)
    bundle = job_bundle.build_job_bundle_text(first)
    check("the posting is long enough to need the whole-text guarantee", len(first.metadata_json) > 15_000)
    check("triage gets the description to its last line", END_MARK in bundle)
    mail = email_apply._job_text(first, email_apply.Mailto(to="jobs@example.com"), "")
    check("the application-email writer gets it to its last line too", END_MARK in mail)

    run_prefilter(fresh)
    dropped = [r.id for r in fresh.query(JobModel).filter(JobModel.prefilter_reason == "internship")
               .order_by(JobModel.id)]
    check("the rows LinkedIn lists as 'Internship' are dropped, and only those",
          first.job_title == "Backend Developer" and dropped == list(range(10, ROWS + 1, 10)),
          f"{len(dropped)} dropped, title={first.job_title!r}")
    fresh.close()

    total = PASS + FAIL
    print(f"\n{PASS}/{total} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
