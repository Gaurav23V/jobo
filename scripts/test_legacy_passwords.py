#!/usr/bin/env python
"""Old job-site passwords in secrets.json are ignored: only Bitwarden holds them now.

Before, secrets.json `account_password` / `site_passwords` fed the account guard, the
field handoff, the password-reset reply and the scrubber (Wingtip 929 / 818, GHO-62).
Job-site passwords now live only in Bitwarden (module4/bitwarden.py) and the model never
types one. What is left of the old keys is ONE read-only helper for `jobo passwords
import` and the doctor warning. Covers:
  [1] policy.personal.legacy_secret_passwords / has_legacy_passwords: normalised exactly
      like the old site_passwords(); secrets.json only (no env var); old API removed
  [2] account guard: no password state left; the LinkedIn/Google guards still work
  [3] password reset reply: goes to the mailbox even for a host in `site_passwords`,
      carries no password and no PASSWORD_RESET_NOT_NEEDED branch
  [4] the tool-runner prompt carries no legacy password
  [5] nothing reads secrets.json into the scrubber; registered secrets are redacted
      (audit detail, verdict detail)

Offline. Run via
    bash scripts/run_regression_tests.sh test_legacy_passwords
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

HOST = "careers.wingtip.example"
KNOWN = "Wingtip@Known42"  # sentinel "old site password"
OLD_STD = "Sentinel-Old-Std-7!"  # sentinel "old standard password"
ENV_PW = "Sentinel-Env-Pw-9!"

# Fictional candidate dir: the example person plus old passwords in secrets.json.
_TMP = Path(tempfile.mkdtemp(prefix="jobo_legacy_pw_"))
shutil.copytree(REPO / "personal.example", _TMP / "personal")
SECRETS = _TMP / "personal" / "secrets.json"
SECRETS.write_text(json.dumps({
    "account_password": OLD_STD,
    "site_passwords": {f" {HOST.upper()}. ": KNOWN, "nodot": "Ignored@Pw99", "empty.example": ""},
}))
os.environ["JOBO_PERSONAL_DIR"] = str(_TMP / "personal")
os.environ["JOBO_ACCOUNT_PASSWORD"] = ENV_PW  # the retired env var must change nothing

from policy import personal  # noqa: E402

personal.reload()

from module4 import agent_driver, guards, password_reset, prompts_tools, submission_audit  # noqa: E402
from module4.guards import account_guard as g  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(label: str, ok: bool, note: str = "") -> None:
    results.append((label, ok, note))
    print(f"  {'PASS' if ok else 'FAIL'}  {label:66s} {note}")


def test_personal():
    print("\n[1] policy.personal legacy helper")
    standard, sites = personal.legacy_secret_passwords()
    check("old standard password is returned", standard == OLD_STD)
    check("site passwords: host lowercased and stripped", sites.get(HOST) == KNOWN, str(sorted(sites)))
    check("dotless host and empty password dropped", set(sites) == {HOST}, str(sorted(sites)))
    check("the retired env var is not read", standard != ENV_PW and ENV_PW not in sites.values())
    check("has_legacy_passwords is true", personal.has_legacy_passwords() is True)
    for name in ("account_password", "site_passwords", "site_password", "PASSWORD_ENV"):
        check(f"personal.{name} is gone", not hasattr(personal, name))

    saved = SECRETS.read_text()
    try:
        for label, body, want in (
            ("only account_password", {"account_password": OLD_STD}, (OLD_STD, {})),
            ("only site_passwords", {"site_passwords": {HOST: KNOWN}}, ("", {HOST: KNOWN})),
            ("empty object", {}, ("", {})),
            ("site_passwords not a dict", {"site_passwords": [HOST]}, ("", {})),
        ):
            SECRETS.write_text(json.dumps(body))
            personal.reload()
            check(f"{label}: {want[0] and 'standard' or 'no standard'}, {len(want[1])} site(s)",
                  personal.legacy_secret_passwords() == want)
        SECRETS.write_text("{}")
        personal.reload()
        check("empty secrets.json: has_legacy_passwords is false", personal.has_legacy_passwords() is False)
        SECRETS.write_text("not json")
        personal.reload()
        check("unreadable secrets.json: nothing, no crash", personal.legacy_secret_passwords() == ("", {}))
        check("the shipped example secrets.json holds no password",
              json.loads((REPO / "personal.example" / "secrets.json").read_text()) == {})
    finally:
        SECRETS.write_text(saved)
        personal.reload()


def _snap(url: str, ref_label: str = "Password") -> str:
    return json.dumps({"success": True, "url": url,
                       "snapshot": f'- textbox "{ref_label}" [required, ref=e17]\n- button "LOGIN" [ref=e19]'})


def test_account_guard():
    print("\n[2] account guard")
    for name in ("STANDARD_PASSWORD", "SITE_PASSWORDS", "site_password", "expected_password",
                 "_known_password", "_msg_password", "_load_secrets"):
        check(f"account_guard.{name} is gone", not hasattr(g, name))
    guards.reset_job_state()
    g.observe_result("browser_navigate", _snap(f"https://{HOST}/jobs/Login"))
    check("password field is still recognised by its label", g.is_password_ref("e17"))
    for text in (KNOWN, OLD_STD, ENV_PW, "Alex@Zeno2026!"):
        check("the guard no longer judges typed password values (the tool server refuses the field)",
              guards.pre_call("browser_type", {"ref": "e17", "text": text}) is None)
    check("invented-password shape detection is kept for the tool server",
          g._looks_invented_password("Alex@Zeno2026!") and not g._looks_invented_password("Python3.11"))
    msg = guards.pre_call("browser_navigate", {"url": "https://www.linkedin.com/login"}) or ""
    check("LinkedIn sign-in pages are still refused", "BLOCKED" in msg, msg[:40])
    msg = guards.pre_call("browser_cdp", {"method": "Storage.clearCookies", "params": {}}) or ""
    check("cookie wipes are still refused", "BLOCKED" in msg, msg[:40])
    guards.reset_job_state()


def test_password_reset_reply():
    print("\n[3] password reset reply")
    link = "https://" + HOST + "/reset?token=abc123"
    found = password_reset.ResetLinkResult(url=link, subject="Reset your password", sender=f"no-reply@{HOST}")
    with patch.object(password_reset, "find_reset_link", return_value=found) as lookup, \
            patch.object(agent_driver.time, "sleep"):
        msg = agent_driver._resolve_password_reset(f"NEED_PASSWORD_RESET: {HOST}", job_id=1481)
    check("a host listed in old site_passwords still reads the mailbox", lookup.called)
    check("reply hands the link", msg.startswith("PASSWORD_RESET_LINK: ") and link in msg, msg[:30])
    check("no PASSWORD_RESET_NOT_NEEDED / PASSWORD_TO_SET text",
          "PASSWORD_RESET_NOT_NEEDED" not in msg and "PASSWORD_TO_SET" not in msg)
    check("reply carries no old password", not any(p in msg for p in (KNOWN, OLD_STD, ENV_PW)))
    check("reply points at fill_password", "fill_password" in msg and "'reset'" in msg)
    check("no STANDARD_PASSWORD on the module or the result",
          not hasattr(password_reset, "STANDARD_PASSWORD") and not hasattr(found, "password"))

    with patch.object(password_reset, "find_reset_link",
                      return_value=password_reset.ResetLinkResult(error="no mail")), \
            patch.object(agent_driver.time, "sleep"):
        other = agent_driver._resolve_password_reset("NEED_PASSWORD_RESET: jobs.other.example", job_id=7)
    check("no mail: failure reply names no password",
          other.startswith("PASSWORD_RESET_FAILED") and not any(p in other for p in (KNOWN, OLD_STD, ENV_PW)),
          other[:40])
    with patch.object(password_reset, "find_reset_link") as lookup:
        li = agent_driver._resolve_password_reset("NEED_PASSWORD_RESET: www.linkedin.com", job_id=7)
    check("LinkedIn resets are still refused, no mailbox read",
          li.startswith("PASSWORD_RESET_REFUSED") and not lookup.called, li[:40])


def test_prompt():
    print("\n[4] tool-runner prompt")
    kw = dict(job_id=1481, company="Wingtip", title="Data Engineer", resume_path="/tmp/r.pdf", cover_path=None)
    texts = [prompts_tools.user_prompt(url=f"https://{HOST}/jobs/FolderDetail?folderId=109191", **kw),
             prompts_tools.user_prompt(url="https://jobs.other.example/apply/1", **kw),
             prompts_tools.system_prompt()]
    check("no prompt carries an old password", all(p not in t for t in texts for p in (KNOWN, OLD_STD, ENV_PW)))


def test_audit():
    print("\n[5] scrubber and audit")
    check("secrets.json passwords are not in the scrub set (nothing reads them)",
          not set(submission_audit._known_passwords()) & {KNOWN, OLD_STD, ENV_PW})
    submission_audit.forget_secrets()
    submission_audit.register_secret(KNOWN)
    try:
        out = submission_audit._redact_passwords({"Account": f"signed in with {KNOWN}", "Name": "Alex"})
        check("a registered password is redacted from audit fields",
              KNOWN not in json.dumps(out) and out["Name"] == "Alex", str(out)[:60])
        verdict = agent_driver.parse_verdict(
            "STATUS: submitted\n"
            f"DETAIL: Submitted via {HOST} after signing in (password {KNOWN}); confirmation page shown.\n"
            'FIELDS_FILLED_JSON: {"Name": "Alex"}\n')
        check("verdict detail scrubs a registered password",
              verdict.status == "submitted" and KNOWN not in verdict.detail
              and "confirmation page shown" in verdict.detail, verdict.detail[-60:])
        with tempfile.TemporaryDirectory() as d, patch.object(submission_audit, "AUDIT_DIR", Path(d)):
            path = submission_audit.write_audit_record(
                job_id=1481, company="Wingtip", title="Data Engineer", url=f"https://{HOST}/", status="submitted",
                detail=f"signed in with {KNOWN}", fields_filled={}, resume_path="/nonexistent.pdf",
                cover_path=None, attempt_number=1)
            check("audit detail redacted", path is not None and KNOWN not in path.read_text())
    finally:
        submission_audit.forget_secrets()


def main() -> int:
    try:
        for t in (test_personal, test_account_guard, test_password_reset_reply, test_prompt, test_audit):
            t()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
