"""The apply stage's code-side guards, shared by the tool server, the clicker and Easy Apply.

  * snapshot_filter.py - page views cut to form controls and status text
  * tab_keeper.py      - one tab once the agent leaves the job listing
  * account_guard.py   - vetoes cookie/storage wipes of the shared profile and
                         LinkedIn/Google sign-in flows; password-shape detection
  * captcha_guard.py   - DataDome bot walls (stop fast), job-board click
                         trackers (no loops), jigsaw sliders (-> solve_slider)
  * resume_guard.py    - no LinkedIn Easy Apply Submit unless this job's own
                         resume card is the selected one; no submit on another
                         site while this job's resume is unverified
  * workday_guard.py   - no Workday Save and Continue while a required field
                         is unanswered; names what the site still flags (GHO-72)
  * fact_guard.py      - no typed postal code or street number that is not in
                         the candidate facts (GHO-101)

The tool names the guards dispatch on (`browser_click`, `browser_type`,
`browser_navigate`, ...) are the names they were written with; the tool server
(module4/tool_server.py `_gate`) maps its own tools onto them.

These used to be loaded by path as separate copies by each caller. They are
ordinary imports now, so each module's state is one per process; a process
that serves several jobs (tests) calls reset_job_state() between them.
"""

from __future__ import annotations

import logging

from module4.guards import (
    account_guard,
    captcha_guard,
    fact_guard,
    resume_guard,
    snapshot_filter,
    tab_keeper,
    workday_guard,
)

logger = logging.getLogger(__name__)

__all__ = [
    "account_guard", "captcha_guard", "fact_guard", "resume_guard", "snapshot_filter",
    "tab_keeper", "workday_guard", "ref_name", "pre_call", "reset_job_state",
]


def ref_name(ref) -> str:
    """Accessible name of a ref from the latest page view ("button Submit application")."""
    return account_guard._REF_NAMES.get(str(ref or "").lstrip("@"), "")


def pre_call(tool_name: str, args: dict | None, ref_name_fn=None, *, include_account: bool = True) -> str | None:
    """Run the pre-call guards in their fixed order; the first block message wins.

    `include_account=False` skips account_guard (the tool server refuses password
    inputs and password-shaped values itself, before any guard; account_guard keeps
    only the LinkedIn/Google and cookie rules).
    Fails open: a guard bug must not break every tool call (a rule that matches
    fails closed inside its own module).
    """
    names = ref_name_fn or ref_name
    checks = []
    if include_account:
        checks.append(lambda: account_guard.check_tool_call(tool_name, args))
    checks += [
        lambda: captcha_guard.check_tool_call(tool_name, args),
        lambda: resume_guard.check_tool_call(tool_name, args, names),
        lambda: workday_guard.check_tool_call(tool_name, args, names),
        lambda: fact_guard.check_tool_call(tool_name, args, names),
    ]
    try:
        for check in checks:
            message = check()
            if message:
                logger.warning("guard blocked %s: %s", tool_name, message[:100])
                return message
    except Exception as e:  # fail open
        logger.warning("guard skipped for %s: %s", tool_name, e)
    return None


def reset_job_state() -> None:
    """Forget everything a previous job left in the guards' module state."""
    account_guard.reset_state()
    account_guard._REF_NAMES.clear()
    captcha_guard.reset_state()
    workday_guard.reset_state()
