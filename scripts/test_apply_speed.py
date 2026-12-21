"""GHO-15: post-submission pacing applies per apply host, not after every submit.

No browser, no model.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from module4 import runner  # noqa: E402

FAILS: list[str] = []
CHECKS = 0


def check(name, ok, detail=""):
    global CHECKS
    CHECKS += 1
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def test_pacing():
    runner._next_start_by_host.clear()
    saved = (runner.constants.apply_delay_seconds, runner.constants.delay_jitter_seconds)
    runner.constants.apply_delay_seconds = lambda: 30
    runner.constants.delay_jitter_seconds = lambda: 0
    try:
        runner._note_submission("https://www.linkedin.com/jobs/view/1/", now=100.0)
        check("same host right after a submission: waits out the rest of the delay",
              runner._pacing_wait("https://www.linkedin.com/jobs/view/2/", now=110.0) == 20.0)
        check("same host after the delay: no wait",
              runner._pacing_wait("https://www.linkedin.com/jobs/view/2/", now=131.0) == 0.0)
        check("a different employer's ATS: no wait",
              runner._pacing_wait("https://boards.greenhouse.io/acme/jobs/9", now=101.0) == 0.0)
        check("host match ignores case and path", runner._pacing_wait("https://WWW.LinkedIn.com/x", now=101.0) == 29.0)
        runner._next_start_by_host.clear()
        runner.constants.apply_delay_seconds = lambda: 0
        runner._note_submission("https://www.linkedin.com/jobs/view/1/", now=100.0)
        check("JOBO_APPLY_DELAY_SEC=0 (tests, parallel test harness): never waits",
              runner._pacing_wait("https://www.linkedin.com/jobs/view/2/", now=100.0) == 0.0)
    finally:
        runner.constants.apply_delay_seconds, runner.constants.delay_jitter_seconds = saved
        runner._next_start_by_host.clear()


def main() -> int:
    test_pacing()
    print(f"\n{CHECKS - len(FAILS)}/{CHECKS} passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
