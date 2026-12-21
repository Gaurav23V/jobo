#!/usr/bin/env python3
"""module4/guards are shared singletons: one instance per process, reset between jobs.

The guards used to be loaded by path, so the tool server, the clicker and the Easy Apply
code each held a private copy with private state. They are ordinary imports now. That is
only safe if (a) every caller really sees the same module and (b) a process that serves
more than one job (tests; a future long-lived server) starts each job clean:

  [1] identity: tool_server / clicker / easy_apply / guards expose the same module objects
  [2] state written through one caller is visible through the others
  [3] ToolServer(...) for a new job clears captcha, sign-out, workday and ref-name state, so a
      wall or a signed-out flag from the previous job cannot veto the next job's first click
  [4] the pre-call chain blocks (cookie wipe, signed-out page, captcha-delivery page) and
      guards.pre_call skips account_guard for a direct type when asked
  [5] guards.reset_job_state clears everything on its own

No browser, no network.

Run: PYTHON_DOTENV_DISABLED=1 JOBO_PERSONAL_DIR=personal.example uv run python scripts/test_guards_shared.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from module4 import clicker, easy_apply, guards, tool_server  # noqa: E402
from module4.guards import account_guard, captcha_guard, workday_guard  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="jobo-guards-shared-"))
results: list[tuple[str, bool]] = []


def check(label: str, ok: bool, note: str = "") -> None:
    results.append((label, bool(ok)))
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  [{note}]" if note and not ok else ""))


def new_server(job_id: int) -> tool_server.ToolServer:
    return tool_server.ToolServer({"JOBO_TOOL_JOB_ID": str(job_id), "JOBO_TOOL_RESULT": str(TMP / f"r{job_id}.json"),
                                   "JOBO_TOOL_STATE": str(TMP / f"s{job_id}.json")})


def page(url: str, snapshot: str) -> str:
    return json.dumps({"success": True, "url": url, "title": "t", "snapshot": snapshot})


GUEST = '- link "Sign in" [ref=e1]\n- button "Join now" [ref=e2]\n- heading "Sign in to see who you already know"\n'


def dirty_state() -> None:
    """What a finished job leaves behind in the guards."""
    account_guard.observe_result("browser_navigate", page("https://www.linkedin.com/jobs/view/1/", GUEST))
    captcha_guard.observe("browser_navigate", page("https://geo.captcha-delivery.com/captcha/?x=1", "- heading \"x\"\n"))
    workday_guard._blocks[("https://acme.wd1.myworkdayjobs.com/x", "save")] = 2
    account_guard._REF_NAMES["e9"] = "button Submit application"


def t1_identity() -> None:
    print("[1] every caller sees the same guard modules")
    check("clicker.wd_guard is guards.workday_guard", clicker.wd_guard is guards.workday_guard)
    check("easy_apply.guard is guards.resume_guard", easy_apply.guard is guards.resume_guard)
    check("tool_server.account_guard / captcha_guard are the guards' modules",
          tool_server.account_guard is guards.account_guard and tool_server.captcha_guard is guards.captcha_guard)
    check("tool_server.resume_guard is easy_apply.guard", tool_server.resume_guard is easy_apply.guard)
    import importlib

    check("importing the package again hands back the same module objects",
          importlib.import_module("module4.guards.account_guard") is account_guard)


def t2_shared_state() -> None:
    print("[2] state written through one caller is visible through the others")
    guards.reset_job_state()
    clicker.wd_guard._blocks[("k",)] = 1
    check("a workday block counted through the clicker's reference shows in guards.workday_guard",
          guards.workday_guard._blocks.get(("k",)) == 1)
    account_guard.observe_result("browser_navigate", page("https://www.linkedin.com/jobs/view/1/", GUEST))
    check("a signed-out page seen by the observer is what the tool server's _observe reads",
          tool_server.account_guard._state["linkedin_signed_out"] is True)
    guards.reset_job_state()


def t3_new_job_starts_clean() -> None:
    print("[3] a ToolServer for a new job starts with clean guard state")
    guards.reset_job_state()
    dirty_state()
    check("setup: the previous job left every kind of state behind",
          bool(account_guard._state["linkedin_signed_out"] and captcha_guard._state["datadome"]
               and workday_guard._blocks and account_guard._REF_NAMES))
    blocked_before = guards.pre_call("browser_click", {"ref": "e1"})
    check("setup: its signed-out flag vetoes a click", bool(blocked_before), str(blocked_before))
    new_server(2)
    check("signed-out flag cleared", account_guard._state["linkedin_signed_out"] is False and not account_guard._state["host"])
    check("captcha state cleared", not captcha_guard._state["datadome"] and captcha_guard._state["walls"] == 0
          and captcha_guard._state["tracker_visits"] == 0)
    check("workday block counters cleared", not workday_guard._blocks)
    check("ref names cleared", not account_guard._REF_NAMES)
    check("the next job's first click is not vetoed by the last job's wall",
          guards.pre_call("browser_click", {"ref": "e1"}) is None)
    check("... nor its first navigation to the captcha host's page", guards.pre_call(
        "browser_navigate", {"url": "https://jobs.example.com/apply"}) is None)


def t4_chain_blocks() -> None:
    print("[4] the pre-call chain still blocks")
    guards.reset_job_state()
    wipe = guards.pre_call("browser_cdp", {"method": "Storage.clearCookies", "params": {}})
    check("a cookie wipe of the shared profile is refused", bool(wipe) and "BLOCKED" in wipe, str(wipe))
    account_guard.observe_result("browser_navigate", page("https://www.linkedin.com/jobs/view/1/", GUEST))
    signed_out = guards.pre_call("browser_click", {"ref": "e2"})
    check("a click on a signed-out LinkedIn page is refused", bool(signed_out), str(signed_out))
    guards.reset_job_state()
    wall = guards.pre_call("browser_navigate", {"url": "https://geo.captcha-delivery.com/captcha/?x=1"})
    check("a DataDome page is refused", bool(wall), str(wall))
    check("an ordinary page is not", guards.pre_call("browser_navigate", {"url": "https://jobs.lever.co/acme/1"}) is None)
    # Passwords: account_guard keeps no password state. A made-up password typed into a field is
    # refused by the tool server's own password refusal (type_text / set_field), not by a guard.
    account_guard._REF_NAMES["e5"] = 'textbox "Phone"'
    args = {"ref": "e5", "text": "Aa1!" + "x" * 10 + "Z9"}
    check("account_guard has no password state left",
          not any(hasattr(account_guard, n) for n in ("expected_password", "STANDARD_PASSWORD", "SITE_PASSWORDS")))
    check("a made-up password typed into a field is no longer judged by a guard (the tool server refuses it)",
          guards.pre_call("browser_type", args, include_account=True) is None
          and guards.pre_call("browser_type", args, include_account=False) is None)
    check("the shape detection the tool server uses is still there", account_guard._looks_invented_password(args["text"]))
    check("a guard that raises fails open (no tool is broken by a guard bug)", _fails_open())
    guards.reset_job_state()


def _fails_open() -> bool:
    real = guards.captcha_guard.check_tool_call

    def boom(*a, **k):
        raise RuntimeError("guard bug")

    guards.captcha_guard.check_tool_call = boom
    try:
        return guards.pre_call("browser_navigate", {"url": "https://jobs.example.com/x"}) is None
    finally:
        guards.captcha_guard.check_tool_call = real


def t5_reset_alone() -> None:
    print("[5] guards.reset_job_state clears everything on its own")
    dirty_state()
    guards.reset_job_state()
    check("all four stores empty", not (account_guard._state["linkedin_signed_out"] or captcha_guard._state["datadome"]
                                        or workday_guard._blocks or account_guard._REF_NAMES))


def main() -> int:
    os.environ.pop("JOBO_UPLOAD_RESUME_NAME", None)
    for t in (t1_identity, t2_shared_state, t3_new_job_starts_clean, t4_chain_blocks, t5_reset_alone):
        t()
    failed = [label for label, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    for label in failed:
        print(f"  FAILED: {label}")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        import shutil

        shutil.rmtree(TMP, ignore_errors=True)
