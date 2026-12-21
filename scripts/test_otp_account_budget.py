#!/usr/bin/env python
"""A delivered emailed code or link gets the account-setup allowance (GHO-96).

FedEx 2244 (Paradox chat, 2026-10-25) spent most of its 80 steps on the chat
intake, asked for the emailed code, got it, and ran out at 80/80 two digits
into typing it, before the application form behind the verification wall.
Sign-in clicks already added ACCOUNT_SETUP_STEPS once; an emailed code did not.

Covers (get_email_code on the tool server, the mailbox stubbed at the
otp_lookup seam; state extra_steps / extra_sec are what the OpenCode driver
adds to its budget):
  * a delivered code adds ACCOUNT_SETUP_STEPS and ACCOUNT_SETUP_SEC once, and
    the agent is told its allowance in the same reply as the code
  * a lookup that finds nothing, a refused lookup, or a code already given,
    adds nothing
  * a sign-in click followed by a code still adds the allowance only once, so
    the total stays bounded
  * the out-of-budget detail keeps the BASE budget number

Offline: no browser, no Gmail, no model calls, no subprocesses.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
os.environ.setdefault("JOBO_PERSONAL_DIR", str(REPO / "personal.example"))

from module4 import agent_driver, opencode_driver, otp_lookup, runner, tool_server  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="jobo_otp_budget_"))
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


def new_server(job_id: int = 2244) -> tool_server.ToolServer:
    return tool_server.ToolServer({
        "JOBO_TOOL_JOB_ID": str(job_id), "JOBO_TOOL_CDP_URL": "http://127.0.0.1:1", "JOBO_MAIL_TOOLS": "1",
        "JOBO_TOOL_RESULT": str(TMP / "result.json"), "JOBO_TOOL_STATE": str(TMP / "state.json")})


def text_of(res: dict) -> str:
    return "\n".join(c.get("text", "") for c in res["content"])


def code_result(code: str | None, sender: str = "fedex.paradox.ai", minute: int = 0, error: str = "no mail"):
    if code is None:
        return otp_lookup.OtpResult(code=None, error=error)
    return otp_lookup.OtpResult(code=code, sender=sender, message_id=f"m{code}",
                                received_at=f"2026-12-20T10:{minute:02d}:00+00:00")


def ask(server, results: list, sender: str = "fedex.paradox.ai") -> list[str]:
    """One get_email_code call per stubbed lookup result; returns the reply texts."""
    out = []
    with patch.object(otp_lookup, "wait_for_code", side_effect=results):
        for _ in results:
            out.append(text_of(server.call_tool("get_email_code", {"sender_domain": sender})))
    return out


def click(server, label: str) -> str:
    with patch.object(agent_driver, "_resolve_click", return_value="CLICK_DONE: page changed"):
        return text_of(server.call_tool("click_button", {"label": label}))


def test_code_after_long_chat_grants_once():
    print("\n[1] 2244's shape: code arrives late, budget grows once")
    base = agent_driver.AGENT_STEPS_FIRST
    extra = agent_driver.ACCOUNT_SETUP_STEPS
    s = new_server()
    first, second = ask(s, [code_result("85251"), code_result("40711", minute=1)])
    st = s.snapshot_state()
    check("the code is handed over", "VERIFICATION_CODE: 85251" in first, first)
    check("the first code adds the step allowance, once", st["extra_steps"] == extra, str(st))
    check("total budget is the base budget plus the allowance",
          agent_driver.step_budget(is_retry=False, budget_boost=False) + st["extra_steps"] == base + extra)
    check("time is extended too", st["extra_sec"] == agent_driver.ACCOUNT_SETUP_SEC, str(st))
    check("the agent is told its allowance in the same reply as the code", f"{extra} model steps were added" in first, first)
    check("a second code is handed over", "VERIFICATION_CODE: 40711" in second, second)
    check("...and adds nothing more", st["extra_steps"] == extra)
    check("only the first grant is announced", "model steps were added" not in second, second)
    detail = opencode_driver._budget_detail(base, st)
    check("detail keeps the base budget number", f"({base} model steps)" in detail, detail)
    check("detail names the account allowance", f"plus {extra} granted for account setup" in detail, detail)
    check("runner still reads it as budget exhaustion", runner._is_budget_exhaustion(f"stuck:{detail}"))


def test_no_code_grants_nothing():
    print("\n[2] no code found, a refused lookup, or the same code again: nothing added")
    s = new_server()
    replies = ask(s, [code_result(None, error="no matching mail in the last 10 minutes"),
                      code_result(None, error="no matching mail")], sender="example.paradox.ai")
    st = s.snapshot_state()
    check("a miss hands over nothing", all("VERIFICATION_CODE" not in r for r in replies), str(replies))
    check("budget unchanged after two misses", st["extra_steps"] == 0 and st["extra_sec"] == 0, str(st))
    check("no allowance note", not any("model steps were added" in r for r in replies), str(replies))
    detail = opencode_driver._budget_detail(agent_driver.AGENT_STEPS_FIRST, st)
    check("detail has no allowance suffix", "account setup" not in detail and "plus" not in detail, detail)

    s = new_server()
    with patch.object(otp_lookup, "wait_for_code") as stub:
        refused = text_of(s.call_tool("get_email_code", {"sender_domain": "linkedin.com"}))
    check("a LinkedIn lookup is refused before the mailbox is asked", "OTP_REFUSED" in refused and not stub.called, refused)
    check("a refused lookup adds nothing", s.snapshot_state()["extra_steps"] == 0)

    s = new_server()
    first, again = ask(s, [code_result("111222"), code_result("111222", minute=1)], sender="example.paradox.ai")
    check("a repeated code is not handed over again", "VERIFICATION_CODE" not in again and "same code" in again, again)
    check("...and adds nothing beyond the first grant",
          s.snapshot_state()["extra_steps"] == agent_driver.ACCOUNT_SETUP_STEPS and "model steps were added" not in again)


def test_signin_then_code_bounded():
    print("\n[3] sign-in click then code: still one allowance")
    extra = agent_driver.ACCOUNT_SETUP_STEPS
    s = new_server()
    click(s, "Create Account")
    check("the sign-in click grants the allowance", s.snapshot_state()["extra_steps"] == extra)
    (reply,) = ask(s, [code_result("909090")], sender="example.myportal.com")
    st = s.snapshot_state()
    check("the code is handed over", "VERIFICATION_CODE: 909090" in reply, reply)
    check("the code after it adds nothing", st["extra_steps"] == extra and st["extra_sec"] == agent_driver.ACCOUNT_SETUP_SEC, str(st))
    check("...and is not announced as a grant", "model steps were added" not in reply, reply)

    s = new_server()
    (reply,) = ask(s, [code_result("909091")], sender="example.myportal.com")
    click(s, "Sign in")
    check("a code first, then a sign-in click: still one allowance", s.snapshot_state()["extra_steps"] == extra)


def main() -> int:
    try:
        test_code_after_long_chat_grants_once()
        test_no_code_grants_nothing()
        test_signin_then_code_bounded()
    finally:
        agent_driver._JOB = agent_driver._JobContext()
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{PASS}/{PASS + FAIL} passed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
