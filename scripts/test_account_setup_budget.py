#!/usr/bin/env python
"""Account setup no longer eats the form's step budget (GHO-20).

1464 Willowby (Workday, 2026-10-15) spent its first rounds on "Sign in with
email" clicks and a password reset, then ran out at 80/80 on My Information,
step 1 of 5. 1622 Kestrel (Avature) asked for two resets that never mailed:
there was no account, and the form itself creates one.

Covers (the tool server, module4/tool_server.py, called directly; the state
fields extra_steps / extra_sec are what the OpenCode driver adds to its budget):
  * the first sign-in / create-account click adds ACCOUNT_SETUP_STEPS and
    ACCOUNT_SETUP_SEC once, and the agent is told in the same reply
  * ordinary clicks (Submit, Next) add nothing
  * the out-of-budget detail keeps the BASE budget number, so blockers.py
    still recognises an escalated attempt that ran out
  * a reset with no mail steers the agent to creating an account
    (agent_driver._resolve_password_reset)

Offline: no browser, no Gmail, no model calls, no subprocesses.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
os.environ.setdefault("JOBO_PERSONAL_DIR", str(REPO / "personal.example"))

from module4 import agent_driver, blockers, opencode_driver, password_reset, runner, tool_server  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="jobo_acct_budget_"))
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


def new_server(job_id: int = 1464) -> tool_server.ToolServer:
    return tool_server.ToolServer({
        "JOBO_TOOL_JOB_ID": str(job_id), "JOBO_TOOL_CDP_URL": "http://127.0.0.1:1",
        "JOBO_TOOL_RESULT": str(TMP / "result.json"), "JOBO_TOOL_STATE": str(TMP / "state.json")})


def click(server: tool_server.ToolServer, label: str) -> str:
    """click_button with the click itself stubbed; returns the reply text."""
    with patch.object(agent_driver, "_resolve_click", return_value="CLICK_DONE: page changed"):
        res = server.call_tool("click_button", {"label": label})
    return "\n".join(c.get("text", "") for c in res["content"])


def test_signin_grants_once():
    print("\n[1] sign-in clicks: one allowance, agent told the new total")
    base = agent_driver.AGENT_STEPS_FIRST
    extra = agent_driver.ACCOUNT_SETUP_STEPS
    s = new_server()
    check("nothing is granted before any account step", s.snapshot_state()["extra_steps"] == 0)
    first = click(s, "Sign in with email")
    st = s.snapshot_state()
    check("the first sign-in click adds the step allowance", st["extra_steps"] == extra, str(st))
    check("total budget is the base budget plus the allowance",
          agent_driver.step_budget(is_retry=False, budget_boost=False) + st["extra_steps"] == base + extra)
    check("time is extended too", st["extra_sec"] == agent_driver.ACCOUNT_SETUP_SEC, str(st))
    check("the agent is told, in the same reply as the click", f"{extra} model steps were added" in first, first)
    check("the click result itself is kept", first.startswith("CLICK_DONE"), first)
    second = click(s, "Sign in with email")
    check("the second sign-in click adds nothing", s.snapshot_state()["extra_steps"] == extra)
    check("only the first grant is announced", "Account setup" not in second, second)
    third = click(s, "Create Account")
    st = s.snapshot_state()
    check("a create-account click after it adds nothing more",
          st["extra_steps"] == extra and st["extra_sec"] == agent_driver.ACCOUNT_SETUP_SEC, str(st))
    check("...and is not announced", "Account setup" not in third, third)
    detail = opencode_driver._budget_detail(base, st)
    check("detail keeps the base budget number", f"({base} model steps)" in detail, detail)
    check("detail names the account allowance", f"plus {extra} granted for account setup" in detail, detail)
    check("runner still reads it as budget exhaustion", runner._is_budget_exhaustion(f"stuck:{detail}"))
    check("the state file the driver reads carries the grant",
          json.loads((TMP / "state.json").read_text())["extra_steps"] == extra)


def test_ordinary_clicks_grant_nothing():
    print("\n[2] Submit / Next clicks add nothing")
    s = new_server()
    replies = [click(s, label) for label in ("Next", "Submit Application", "Save and Continue")]
    st = s.snapshot_state()
    check("no steps after Next / Submit / Save", st["extra_steps"] == 0 and st["extra_sec"] == 0, str(st))
    check("no allowance note", not any("Account setup" in r for r in replies), str(replies))
    detail = opencode_driver._budget_detail(agent_driver.AGENT_STEPS_FIRST, st)
    check("detail has no allowance suffix", "account setup" not in detail and "plus" not in detail, detail)
    for label in ("Create Account", "Forgot your password?", "Sign In", "Log in", "Register",
                  "Verify your email", "Sign up"):
        check(f"{label!r} counts as account setup",
              bool(agent_driver._ACCOUNT_SETUP_CLICK.search(f"NEED_CLICK: {label}")))
    for label in ("Submit", "Next", "Save and Continue", "Apply Manually", "Review", "Upload"):
        check(f"{label!r} does not", not agent_driver._ACCOUNT_SETUP_CLICK.search(f"NEED_CLICK: {label}"))


def test_escalated_still_permanent():
    print("\n[3] escalated attempt that runs out (with allowance) is still recognised")
    esc = agent_driver.AGENT_STEPS_ESCALATED
    s = new_server()
    click(s, "Create Account")
    detail = opencode_driver._budget_detail(esc, s.snapshot_state())
    check("detail carries the escalated base number", f"({esc} model steps)" in detail, detail)
    check("blockers' escalated-exhausted pattern still matches",
          bool(blockers._ESCALATED_BUDGET_STILL_EXHAUSTED.search(detail)), detail)


def test_reset_without_mail_steers_to_new_account():
    print("\n[4] no reset mail: agent is told to create an account, not reset again")
    miss = password_reset.ResetLinkResult(
        error="no password-reset email for careerhub.kestrel.com in the last 15 minutes"
    )
    with patch.object(agent_driver.time, "sleep"), \
            patch.object(password_reset, "find_reset_link", return_value=miss), \
            patch("module4.linkedin_session.is_protected_account_domain", return_value=False):
        msg = agent_driver._resolve_password_reset(
            "NEED_PASSWORD_RESET: careerhub.kestrel.com", job_id=1622
        )
    check("still reports the failure", msg.startswith("PASSWORD_RESET_FAILED:"), msg[:80])
    check("explains no account is the likely cause", "no account" in msg, msg)
    check("tells it not to reset again", "do not request another reset" in msg, msg)
    check("points at fill_password for the new account's password fields",
          "fill_password(ref, 'create_account')" in msg, msg)
    check("the reply names no password value (the module has none to give)",
          not hasattr(password_reset, "STANDARD_PASSWORD") and "Passw0rd" not in msg, msg)


def main() -> int:
    try:
        test_signin_grants_once()
        test_ordinary_clicks_grant_nothing()
        test_escalated_still_permanent()
        test_reset_without_mail_steers_to_new_account()
    finally:
        agent_driver._JOB = agent_driver._JobContext()
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{PASS}/{PASS + FAIL} passed" + (f", {FAIL} FAILED" if FAIL else ""))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
