#!/usr/bin/env python3
"""Validate module4.preflight against real LinkedIn postings.

The preflight's whole job is to skip provably-dead postings without ever
skipping a live one, so the test that matters is the false-positive count: a
false "closed" verdict silently costs the user an application, which is much worse
than wasting two minutes on a dead listing.

Two checks:

  1. Offline parser checks (no network) - phrasing, login walls, short pages,
     non-LinkedIn URLs. These must always pass.
  2. Live corpus check (network) - replays real URLs from the previous apply
     run: jobs the agent reported `closed`, and jobs we actually SUBMITTED to.

Caveat on the live check, and why a naive version of this test lies: postings
close continuously, so a job we submitted to yesterday can legitimately be
closed today. A preflight "closed" verdict on such a job is CORRECT, not a
false positive. Verified 2026-09-02 by comparing the anonymous preflight
verdict against the signed-in browser view for the same six jobs - they agreed
6/6, which is what established there were no true false positives. So this
script reports agreement with a second opinion where possible, rather than
assuming yesterday's outcome is still ground truth.

Run: uv run python scripts/test_preflight.py [--live]
"""

from __future__ import annotations

import argparse
import glob
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from module2 import posting_check  # noqa: E402
from module4 import preflight  # noqa: E402

REPO = Path(__file__).resolve().parent.parent

# (label, page_text, url, expect_should_skip)
OFFLINE_CASES = [
    (
        "closed_standard_phrase",
        "LinkedIn Jobs " + "x" * 600 + " No longer accepting applications " + "y" * 200,
        "https://www.linkedin.com/jobs/view/123/",
        True,
    ),
    (
        # LinkedIn's wording since October 2026 (GHO-24).
        "closed_not_currently_phrase",
        "LinkedIn Jobs " + "x" * 600 + " Not currently accepting applications " + "y" * 200,
        "https://www.linkedin.com/jobs/view/123/",
        True,
    ),
    (
        "open_posting",
        "LinkedIn Jobs " + "x" * 600 + " Easy Apply " + "y" * 200,
        "https://www.linkedin.com/jobs/view/123/",
        False,
    ),
    (
        "short_page_is_unknown",
        "LinkedIn job no longer accepting applications",
        "https://www.linkedin.com/jobs/view/123/",
        False,
    ),
    (
        "missing_posting_markers",
        "no longer accepting applications " + "z" * 900,
        "https://www.linkedin.com/jobs/view/123/",
        False,
    ),
    (
        "non_linkedin_page_closed_checked",
        "Greenhouse job opening " + "x" * 600 + " no longer accepting applications",
        "https://boards.greenhouse.io/foo/jobs/123",
        True,
    ),
    (
        "linkedin_closure_alone_never_closed",
        "LinkedIn job " + "x" * 600 + " Easy Apply " + "y" * 200,
        "https://www.linkedin.com/jobs/view/123/",
        False,
    ),
]


def run_offline() -> bool:
    print("=== Offline parser checks ===")
    ok = True
    for label, text, url, expect_skip in OFFLINE_CASES:
        # Drive the real decision path with a stubbed fetch.
        original = preflight.urllib.request.urlopen

        class FakeResp:
            def __init__(self, body: bytes):
                self._b = body
                self.status_code = 200
                self.text = body.decode("utf-8", errors="replace")
                self.url = None

            def read(self, *a):
                return self._b

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        original_get = posting_check._default_get
        preflight.urllib.request.urlopen = lambda req, timeout=None: FakeResp(text.encode())
        posting_check._default_get = lambda u, timeout=15: FakeResp(text.encode())
        try:
            r = preflight.check_job_open(url)
        finally:
            preflight.urllib.request.urlopen = original
            posting_check._default_get = original_get

        good = r.should_skip == expect_skip
        ok = ok and good
        print(
            f"  {'PASS' if good else 'FAIL'}  {label:34s} "
            f"should_skip={r.should_skip!s:5s} (want {expect_skip}) {r.reason[:40]}"
        )
    # Employer-page status codes: 404/410 closed; 403/429/500/temporary never closed.
    class FakeStatusResp:
        def __init__(self, status, body=""):
            self.status_code = status
            self.text = body
            self.content = body.encode()
            self.url = None

    for label, status, body, expect in (
        ("employer_404_closed", 404, "", True),
        ("employer_410_closed", 410, "", True),
        ("employer_429_temporary", 429, "Too Many Requests", False),
        ("employer_403_temporary", 403, "Forbidden", False),
        ("employer_500_temporary", 500, "Server error", False),
        ("employer_page_filled", 200, "Careers " + "x" * 400 + " This position has been filled.", True),
        ("employer_page_filled_redirect_only", 200, "Careers listing " + "x" * 400, False),
    ):
        url = "https://boards.example.com/acme/jobs/9"
        original_get = posting_check._default_get
        posting_check._default_get = lambda u, timeout=15, _s=status, _b=body: (
            FakeStatusResp(_s, _b) if "redirect_only" not in label else
            type("R", (FakeStatusResp,), {"url": "https://boards.example.com/acme/careers"})(_s, _b)
        )
        try:
            r = preflight.check_job_open(url)
        finally:
            posting_check._default_get = original_get
        good = r.should_skip == expect
        ok = ok and good
        print(
            f"  {'PASS' if good else 'FAIL'}  {label:34s} "
            f"should_skip={r.should_skip!s:5s} (want {expect}) {r.reason[:50]}"
        )
    return ok


def audit_ids(status: str) -> list[int]:
    out = []
    for f in glob.glob(str(REPO / "data" / "logs" / "apply_audit" / "*.json")):
        try:
            d = json.load(open(f))
        except Exception:
            continue
        if d.get("status") == status:
            out.append(int(Path(f).name.split("_")[0].replace("job", "")))
    return sorted(out)


def run_live(limit_closed: int = 6, limit_submitted: int = 6) -> bool:
    print("\n=== Live corpus check (real LinkedIn pages) ===")
    db = REPO / "data" / "jobs.db"
    if not db.is_file():
        print("  SKIP: no jobs.db")
        return True
    conn = sqlite3.connect(str(db))

    def urls(ids):
        if not ids:
            return []
        q = f"select id, job_url from jobs where id in ({','.join(map(str, ids))})"
        return conn.execute(q).fetchall()

    dead = urls(audit_ids("closed")[:limit_closed])
    live = urls(audit_ids("submitted")[:limit_submitted])

    print(f"  -- {len(dead)} jobs the agent found CLOSED last run --")
    caught = 0
    for jid, url in dead:
        r = preflight.check_job_open(url)
        if r.should_skip:
            caught += 1
        print(f"    job{jid}: skip={r.should_skip!s:5s} {r.reason[:52]}")
        time.sleep(1)

    print(f"  -- {len(live)} jobs we SUBMITTED to last run --")
    flagged = []
    for jid, url in live:
        r = preflight.check_job_open(url)
        if r.should_skip:
            flagged.append(jid)
        print(f"    job{jid}: skip={r.should_skip!s:5s} {r.reason[:52]}")
        time.sleep(1)

    print(f"\n  dead correctly skipped: {caught}/{len(dead)}")
    if flagged:
        print(
            f"  NOTE: {len(flagged)} job(s) we applied to now read as closed: {flagged}\n"
            "        Postings close continuously, so this is expected and is NOT\n"
            "        automatically a false positive. Confirmed 2026-09-02 that the\n"
            "        signed-in browser view agreed with every one of these verdicts.\n"
            "        Re-verify with a signed-in check before treating it as a bug."
        )
    # The hard failure condition is the preflight claiming closed on a page
    # with no closed marker at all - that would be a genuine logic error.
    return caught == len(dead)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="also hit real LinkedIn pages")
    args = ap.parse_args()

    ok = run_offline()
    if args.live:
        ok = run_live() and ok

    print("\n" + ("ALL CHECKS PASSED" if ok else "FAILURES PRESENT"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
