#!/usr/bin/env python3
"""Offline tests for module4/tool_server.py, the OpenCode runner's MCP tool server.

No model, no network beyond 127.0.0.1. Part 1 needs no browser (protocol, one call at
a time, caps, scrubbing, password refusal, finish file, the emailed-code tool behind
a stub at the otp_lookup seam, never Gmail). Part 2 drives a real headless Chrome on
local fixture pages (stale refs, made-up values, password fields, the resume gate,
captcha flag, new tabs); it is skipped, loudly, when no Chrome is found.

Run: uv run python scripts/test_opencode_tool_server.py
(JOBO_CHROME_BIN picks the browser; the macOS Google Chrome app is found by default.)
"""
from __future__ import annotations

import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
os.environ["JOBO_PERSONAL_DIR"] = "personal.example"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

TMP = Path(tempfile.mkdtemp(prefix="jobo_oc_tools_"))
os.environ["JOBO_UPLOAD_COPY_DIR"] = str(TMP / "copies")

import bw_test_support  # noqa: E402,F401  (stub bw only; must come before any module that could run bw)
from module4 import (  # noqa: E402
    agent_driver, browser_session, constants, form_filler, otp_lookup, submission_audit, tool_server, uploader,
    upload_names)
from module4.guards import account_guard, captcha_guard  # noqa: E402
from policy import personal  # noqa: E402

def _never_launch_a_browser(*args, **kwargs):
    raise AssertionError("tests must never launch or recover the production browser (port 9333)")


# form_filler._ensure_browser would otherwise "recover" an unreachable CDP URL by starting Chrome on
# the production port with the default profile ($HOME/jobo-linkedin-profile).
browser_session.ensure_browser_running = browser_session.ensure_healthy = _never_launch_a_browser

PASS = FAIL = SKIP = 0
# A password the process "handled" (fetched from the vault / generated): in production
# tool_server.fill_password registers it; here it stands in for one.
PASSWORDS = ["Sentinel-Pw-7Kq!x9Zr"]
for _pw in PASSWORDS:
    submission_audit.register_secret(_pw)


def check(label: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


def rpc(server, method, params=None, mid=1):
    msg = {"jsonrpc": "2.0", "method": method}
    if mid is not None:
        msg["id"] = mid
    if params is not None:
        msg["params"] = params
    return server.handle(msg)


def call(server, name, **args):
    """tools/call -> (is_error, joined text)."""
    reply = rpc(server, "tools/call", {"name": name, "arguments": args})
    if "error" in reply:
        return True, f"RPC {reply['error']['code']}: {reply['error']['message']}"
    res = reply["result"]
    text = "\n".join(c.get("text", "[image]") for c in res["content"])
    return bool(res["isError"]), text


def new_server(**env):
    base = {"JOBO_TOOL_JOB_ID": "77001", "JOBO_TOOL_RESULT": str(TMP / "result.json"),
            "JOBO_TOOL_STATE": str(TMP / "state.json")}
    base.update({k: str(v) for k, v in env.items()})
    for key in ("JOBO_TOOL_RESULT", "JOBO_TOOL_STATE"):
        Path(base[key]).unlink(missing_ok=True)
    for guard in (captcha_guard, account_guard):
        guard.reset_state()
    return tool_server.ToolServer(base)


# --- part 1: no browser ------------------------------------------------------------


def test_protocol():
    print("\n[1] protocol")
    s = new_server()
    r = rpc(s, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {}})
    check("initialize answers with the client's protocol version", r["result"]["protocolVersion"] == "2025-03-26")
    check("initialize offers tools", "tools" in r["result"]["capabilities"])
    check("a notification gets no reply", rpc(s, "notifications/initialized", mid=None) is None)
    r = rpc(s, "server/discover", {})
    check("server/discover is answered", "result" in r and r["result"]["serverInfo"]["name"])
    r = rpc(s, "ping")
    check("ping is answered", r["result"] == {})
    r = rpc(s, "resources/list")
    check("an unknown method is method-not-found (-32601)", r["error"]["code"] == -32601, str(r))
    check("an unknown notification is ignored", rpc(s, "something/else", mid=None) is None)
    r = rpc(s, "tools/call", {"name": "reset_password", "arguments": {}})
    check("reset_password is not a tool (-32602)", r["error"]["code"] == -32602, str(r))
    r = rpc(s, "tools/call", {"name": "no_such_tool", "arguments": {}})
    check("an unknown tool is an error", "error" in r)
    r = s.handle([1, 2])
    check("a non-object message is invalid-request", r["error"]["code"] == -32600)

    out = io.StringIO()
    tool_server.serve(s, io.StringIO('not json\n\n{"jsonrpc":"2.0","id":9,"method":"ping"}\n'), out)
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    check("stdout carries protocol only: a parse error, then the next request is still served",
          [x.get("id") for x in lines] == [None, 9] and lines[0]["error"]["code"] == -32700, out.getvalue())


def test_tool_list():
    print("\n[2] tools/list")
    s = new_server()
    names = [t["name"] for t in rpc(s, "tools/list")["result"]["tools"]]
    expected = {"open_url", "view_page", "click", "type_text", "press_key", "scroll", "screenshot", "list_fields",
                "set_field", "upload_file", "click_button", "solve_slider", "finish", "get_email_code",
                "fill_password", "open_reset_link"}
    check("the browser, helper, email-code and finish tools are offered", set(names) == expected, str(names))
    check("get_email_code is offered by default (JOBO_MAIL_TOOLS unset)", "get_email_code" in names)
    check("no tool hands the model a password (only fill_password and open_reset_link exist)",
          [n for n in names if "reset" in n or "password" in n] == ["fill_password", "open_reset_link"])
    for off in ("0", "false", "off"):
        names = [t["name"] for t in rpc(new_server(JOBO_MAIL_TOOLS=off), "tools/list")["result"]["tools"]]
        check(f"JOBO_MAIL_TOOLS={off} turns get_email_code and open_reset_link off, fill_password stays",
              "get_email_code" not in names and "open_reset_link" not in names and "fill_password" in names
              and len(names) == len(expected) - 2)
    names = [t["name"] for t in rpc(new_server(JOBO_MAIL_TOOLS="1"), "tools/list")["result"]["tools"]]
    check("JOBO_MAIL_TOOLS=1 still offers it", "get_email_code" in names)
    tools = rpc(s, "tools/list")["result"]["tools"]
    check("every tool has an object input schema", all(t["inputSchema"]["type"] == "object" for t in tools))
    fin = next(t for t in tools if t["name"] == "finish")
    check("finish's status enum is agent_driver.VALID_STATUSES",
          set(fin["inputSchema"]["properties"]["status"]["enum"]) == agent_driver.VALID_STATUSES)


def test_one_at_a_time():
    print("\n[3] one call at a time, replies in request order")
    s = new_server()
    spans: list[tuple[str, float, float]] = []

    def slow(self, a):
        start = time.monotonic()
        time.sleep(0.15)
        spans.append((a.get("tag", ""), start, time.monotonic()))
        return tool_server._text("ok " + a.get("tag", ""))

    msgs = [{"jsonrpc": "2.0", "id": i, "method": "tools/call",
             "params": {"name": "view_page", "arguments": {"tag": str(i)}}} for i in (1, 2, 3)]
    out = io.StringIO()
    with patch.object(tool_server.ToolServer, "t_view_page", slow):
        tool_server.serve(s, io.StringIO("\n".join(json.dumps(m) for m in msgs) + "\n"), out)
    check("three calls issued at once were all answered, in order",
          [json.loads(x)["id"] for x in out.getvalue().splitlines()] == [1, 2, 3])
    check("they never overlapped", all(spans[i][2] <= spans[i + 1][1] for i in range(2)), str(spans))


def test_finish_and_scrubbing():
    print("\n[4] finish writes the result file; every reply is scrubbed")
    s = new_server()
    err, text = call(s, "finish", status="banana", detail="x")
    check("an unknown status is refused and writes nothing", err and not (TMP / "result.json").exists(), text)
    err, text = call(s, "finish", status="submitted", detail=f"Submitted; signed in with {PASSWORDS[0]}.",
                     fields_filled={"Name": "Alex", "Password": PASSWORDS[0], "Note": f"pw {PASSWORDS[0]}"})
    result = json.loads((TMP / "result.json").read_text())
    check("finish wrote the result file", result["status"] == "submitted" and result["fields_filled"]["Name"] == "Alex")
    check("the password is scrubbed from the detail and the fields",
          not any(pw in json.dumps(result) for pw in PASSWORDS), json.dumps(result))
    check("finish replies that the job is over", not err and "stop now" in text.lower())
    err, text = call(s, "finish", status="stuck", detail="second")
    check("a second finish does not overwrite the record",
          json.loads((TMP / "result.json").read_text())["status"] == "submitted" and not err)
    err, text = call(s, "view_page")
    check("tools after finish are refused", err and "finished" in text.lower(), text)
    state = json.loads((TMP / "state.json").read_text())
    check("the state file says finished and counts the calls", state["finished"] and state["calls"] >= 4, str(state))

    s = new_server()
    with patch.object(tool_server.ToolServer, "t_view_page",
                      lambda self, a: tool_server._text(f"Password: {PASSWORDS[0]} and NEED_FIELDS")):
        err, text = call(s, "view_page")
    check("a tool reply is scrubbed of the account password", not any(pw in text for pw in PASSWORDS), text)
    check("a reply says NEED_* lines in tool words", "NEED_" not in text and "list_fields" in text, text)
    call(new_server(), "finish", status="email_apply", detail="mail only", mailto="mailto:jobs@example.org")
    check("email_apply keeps its mailto",
          json.loads((TMP / "result.json").read_text())["mailto"] == "mailto:jobs@example.org")


def test_tool_words():
    print("\n[5] NEED_* wording becomes tool wording")
    w = tool_server.tool_words
    got = w("end your turn with exactly\nNEED_UPLOAD: resume | Manual CV Upload\nthen")
    check("NEED_UPLOAD with a hint", got == 'call upload_file(kind="resume", hint="Manual CV Upload")\nthen', got)
    check("a STATUS block becomes a finish call",
          'finish(status="captcha_failed", detail="DataDome wall")' in w(
              "End NOW with:\nSTATUS: captcha_failed\nDETAIL: DataDome wall\nFIELDS_FILLED_JSON: {}]"))
    check("NEED_FIELDS / NEED_CLICK / NEED_SLIDER / browser_* are renamed",
          w("print NEED_FIELDS then NEED_CLICK and NEED_SLIDER; browser_navigate") ==
          "call list_fields then click_button and solve_slider; open_url")
    check("a plain sentence is left alone", w("Nothing to see.") == "Nothing to see.")


def test_caps_and_budget():
    print("\n[6] per-tool caps and the overall call budget")
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534", JOBO_TOOL_RESUME=str(REPO / "personal.example/resume.pdf"))
    with patch.object(agent_driver, "_resolve_upload", return_value="UPLOAD_FAILED: nothing"):
        res = [call(s, "upload_file", kind="resume")[0] for _ in range(agent_driver.MAX_UPLOAD_ROUNDS + 1)]
    check(f"upload_file stops after {agent_driver.MAX_UPLOAD_ROUNDS}", res == [False] * 4 + [True], str(res))
    with patch.object(agent_driver, "_resolve_upload", return_value="UPLOAD_DONE: ALREADY_ATTACHED x"):
        s2 = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
        res = [call(s2, "upload_file", kind="resume")[0] for _ in range(10)]
    check("'already attached' answers are refunded, up to MAX_ALREADY_REFUNDS",
          res.count(True) == 10 - (agent_driver.MAX_UPLOAD_ROUNDS + agent_driver.MAX_ALREADY_REFUNDS), str(res))
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    with patch.object(agent_driver, "_resolve_click", return_value="CLICKED: x"):
        res = [call(s, "click_button", label="Next")[0] for _ in range(agent_driver.MAX_CLICK_ROUNDS + 1)]
    check(f"click_button stops after {agent_driver.MAX_CLICK_ROUNDS}", res == [False] * 5 + [True], str(res))
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    with patch.object(agent_driver, "_resolve_slider", return_value="SLIDER_SOLVED"):
        res = [call(s, "solve_slider")[0] for _ in range(3)]
    check("solve_slider stops after 2", res == [False, False, True], str(res))
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    with patch.object(agent_driver, "_resolve_fields_listing", return_value="FIELDS_LISTED: 3 control(s)"):
        res = [call(s, "list_fields")[0] for _ in range(agent_driver.MAX_FIELD_LIST_ROUNDS + 1)]
    check(f"list_fields stops after {agent_driver.MAX_FIELD_LIST_ROUNDS}",
          res == [False] * agent_driver.MAX_FIELD_LIST_ROUNDS + [True], str(res))
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534", JOBO_TOOL_MAX_CALLS="3")
    with patch.object(tool_server.ToolServer, "t_view_page", lambda self, a: tool_server._text("a page")):
        res = [call(s, "view_page")[0] for _ in range(4)]
    err, text = call(s, "finish", status="stuck", detail="out of calls")
    check("past JOBO_TOOL_MAX_CALLS everything is refused except finish",
          res == [False] * 3 + [True] and not err, str(res))
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    long_text = "y" * 30000
    with patch.object(tool_server.ToolServer, "t_view_page", lambda self, a: tool_server._text(long_text)):
        err, text = call(s, "view_page")
    check("a long reply is cut with a note", len(text) < 25000 and "reply cut" in text, str(len(text)))
    err, text = call(s, "open_url", url="file:///etc/passwd")
    check("only http(s) URLs open (no browser needed to refuse)", err and "http" in text.lower(), text)


def test_password_refusal_and_listing_helpers():
    print("\n[7] set_field refuses password fields and never leaks the standard password")
    from module4 import form_filler

    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    boom = patch.object(agent_driver, "_resolve_field", side_effect=AssertionError("must not run"))
    with boom, patch.object(form_filler, "listed_field", return_value=("password", "Password *")):
        err, text = call(s, "set_field", number=4, value="Whatever1!")
    check("a listed type=password control is refused before any handler runs",
          err and "password" in text.lower(), text)
    with boom, patch.object(form_filler, "listed_field", return_value=("text", "Confirm password")):
        err, text = call(s, "set_field", number=5, value="x")
    check("a text box labelled as a password is refused too", err and "REFUSED" in text, text)
    with patch.object(form_filler, "listed_field", return_value=("textarea", "Why Acme Password Manager?")), \
            patch.object(agent_driver, "_resolve_field", return_value="FIELD_SET: Why | field | x = 'y'") as handler:
        err, text = call(s, "set_field", number=6, value="Because I like the product")
    check("an essay question mentioning 'Password' is NOT refused (GHO-115)", not err and handler.called, text)
    with boom, patch.object(form_filler, "listed_field", return_value=("text", "Notes")):
        err, text = call(s, "set_field", number=7, value=PASSWORDS[0])
    check("the account password as a value is refused anywhere", err and "REFUSED" in text, text)
    leak = f"NOTE: this field was set to the pipeline's standard password {PASSWORDS[0]} instead of your value."
    with patch.object(form_filler, "listed_field", return_value=("text", "Notes")), \
            patch.object(agent_driver, "_resolve_field", return_value=leak):
        err, text = call(s, "set_field", number=8, value="plain")
    check("a handler reply that names the password is scrubbed", not any(pw in text for pw in PASSWORDS), text)
    with patch.object(form_filler, "listed_field", return_value=("text", "Notes")), \
            patch.object(agent_driver, "_resolve_field", return_value="FIELD_SET: a") as handler:
        call(s, "set_field", number=9, value="line one\nline two")
    line = handler.call_args.args[0]
    check("a multi-line value becomes one line for the NEED_FIELD adapter",
          "line one line two" in line and "\n" not in line, line)
    with patch.object(form_filler, "listed_field", return_value=("text", "Notes")), \
            patch.object(agent_driver, "_resolve_field", return_value="FIELD_SET: a") as handler:
        call(s, "set_field", number=3, value="")
    check("an empty value is sent as the clear token", handler.call_args.args[0].endswith('= ""'),
          handler.call_args.args[0])


def test_email_code_stub():
    print("\n[8] get_email_code at the otp_lookup seam (stub, never Gmail)")
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")  # JOBO_MAIL_TOOLS unset: on by default
    calls: list[dict] = []

    def fake(**kw):
        calls.append(kw)
        return otp_lookup.OtpResult(code="482913", sender="mail.acme-ats.com",
                                    received_at="2026-12-20T10:00:00+00:00", message_id="m1")

    with patch.object(otp_lookup, "wait_for_code", side_effect=fake):
        err, text = call(s, "get_email_code", sender_domain="acme-ats.com", subject_hint="Verify")
        check("the stubbed code comes back", not err and "VERIFICATION_CODE: 482913" in text, text)
        check("the lookup got the sender and hint",
              calls[0]["sender"] == "acme-ats.com" and calls[0]["subject_hint"] == "Verify")
        err, text = call(s, "get_email_code", sender_domain="acme-ats.com")
        check("the same code is never handed over twice", "same code" in text, text)
        check("... and the code itself is not in that reply", "482913" not in text, text)
        err, text = call(s, "get_email_code", sender_domain="linkedin.com")
        check("a LinkedIn lookup is refused before the stub is asked",
              "OTP_REFUSED" in text and len(calls) == 2, text)
        err, text = call(s, "get_email_code", sender_domain="acme-ats.com")
        check("after a refusal no further codes are given", err and "limit" in text.lower(), text)
    s = new_server(JOBO_MAIL_TOOLS="0", JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    err, text = call(s, "get_email_code", sender_domain="acme-ats.com")
    check("with JOBO_MAIL_TOOLS=0 the tool does not exist", err and "Unknown tool" in text, text)
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    with patch.object(otp_lookup, "wait_for_code", return_value=otp_lookup.OtpResult(code=None, error="no mail")):
        err, text = call(s, "get_email_code", sender_domain="acme-ats.com")
    check("no mail -> a plain 'could not be retrieved' reply", "No verification code could be retrieved" in text, text)


def state_of() -> dict:
    return json.loads((TMP / "state.json").read_text())


def test_action_counting():
    print("\n[8b] every call that could send the application is counted (the fallback re-run depends on it)")
    for label in ("Next", "Confirm", "Done", "Review", "Complete", "Submit application", "Continue"):
        s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
        with patch.object(agent_driver, "_resolve_click", return_value="CLICKED: x"):
            call(s, "click_button", label=label)
        st = state_of()
        check(f"click_button {label!r} is counted", st["actions"].get("click_button") == 1 and st["action_total"] == 1, str(st["actions"]))
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    with patch.object(agent_driver, "_resolve_click", return_value="Submit refused, resume not verified: x"):
        call(s, "click_button", label="Submit application")
    st = state_of()
    check("a submit the resume gate refused sent nothing and is not counted", st["action_total"] == 0, str(st))
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    with patch.object(agent_driver, "_resolve_slider", return_value="SLIDER_SOLVED"):
        call(s, "solve_slider")
    check("solve_slider is counted", state_of()["actions"] == {"solve_slider": 1})
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    with patch.object(agent_driver, "_resolve_upload", return_value="UPLOAD_FAILED: none"):
        call(s, "upload_file", kind="resume")
    check("upload_file is counted", state_of()["actions"] == {"upload_file": 1})
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    with patch.object(agent_driver, "_resolve_fields_listing", return_value="FIELDS_LISTED: 1 control(s)"), \
            patch.object(agent_driver, "_resolve_field", return_value="FIELD_SET: a | text | a = 'b'"), \
            patch.object(form_filler, "listed_field", return_value=("text", "Notes")):
        call(s, "list_fields")
        call(s, "set_field", number=1, value="plain text")
    check("list_fields and a set_field that sent no key or click count nothing", state_of()["action_total"] == 0, str(state_of()))
    check("the state file names the tool server's pid (the driver kills it by pid)", state_of()["pid"] == os.getpid())

    # set_field's widget driver sends real keys and mouse presses through the helpers' CDP clients.
    class FakeWS:
        def __init__(self):
            self.owner = None
        def settimeout(self, t): pass
        def send(self, m): pass
        def recv(self):
            return json.dumps({"id": self.owner._id})
        def close(self): pass

    def fake_cdp(cls):
        c = object.__new__(cls)
        c.ws = FakeWS()
        c.ws.owner = c
        c._id = 0
        c.deadline = None
        return c

    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    check("all three CDP helper clients are counted", all(getattr(c, "_jobo_counted", False)
                                                         for c in (uploader._Cdp, form_filler._Cdp, tool_server.clicker._Cdp)))
    for cls in (form_filler._Cdp, uploader._Cdp):
        s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
        cdp = fake_cdp(cls)
        cdp.call("Input.insertText", {"text": "typing"})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter"})
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": 1, "y": 1})
        check(f"{cls.__module__.split('.')[-1]}: typing, key-up and mouse-up are not actions", s.snapshot_state()["action_total"] == 0)
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "text": "\r"})
        cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": 1, "y": 1})
        acts = s.snapshot_state()["actions"]
        check(f"{cls.__module__.split('.')[-1]}: an Enter key-down and a mouse press are counted",
              acts.get("helper_key") == 1 and acts.get("helper_mouse") == 1, str(acts))
        check("... and the first one is on disk at once (a crash mid-call still counts)", state_of()["action_total"] >= 1)


def test_hardening():
    print("\n[8c] scrubbing variants, protocol hardening, stop file, stdout discipline")
    pw = PASSWORDS[0]
    from urllib.parse import quote

    scrub = submission_audit.scrub_passwords
    check("scrub: exact, upper-case and lower-case forms", all(pw not in scrub(f"x {v} y") for v in (pw, pw.upper(), pw.lower())))
    check("scrub: URL-encoded forms (mailto body, query string)",
          all(quote(pw, safe="") not in scrub(f"mailto:a@b.c?body={v}") for v in (quote(pw, safe=""), quote(pw))))
    check("scrub: the JSON-escaped form", "[redacted]" in scrub(json.dumps({"k": 'say "' + pw + '"'})) and pw not in scrub(json.dumps(pw)))
    check("scrub: unrelated text is untouched", scrub("Backend Engineer, Remote") == "Backend Engineer, Remote")
    odd = 'Zq"9\\x!Pw'
    with patch.object(submission_audit, "_known_passwords", return_value=[odd]):
        check("scrub_obj scrubs values and keys BEFORE they are serialized (quote/backslash passwords)",
              odd not in json.dumps(submission_audit.scrub_obj({odd: ["a " + odd, {"n": odd}]})) and
              json.dumps(odd)[1:-1] not in json.dumps(submission_audit.scrub_obj({odd: [odd]})))
        log = TMP / "tools.log"
        log.unlink(missing_ok=True)
        s = new_server(JOBO_TOOL_LOG=log)
        call(s, "open_url", url="http://x.example/?p=" + odd)
        text = log.read_text()
        check("tools.log never holds a password with a quote or backslash in it",
              odd not in text and json.dumps(odd)[1:-1] not in text and "[redacted]" in text, text)
    s = new_server()
    call(s, "finish", status="email_apply", detail="mail", mailto="mailto:j@x.org?body=" + quote(pw, safe=""),
         fields_filled={"Password " + pw: "x", "Note": pw.upper()})
    saved = json.dumps(json.loads((TMP / "result.json").read_text()))
    check("finish scrubs the mailto, the field keys and case-changed values",
          pw not in saved and quote(pw, safe="") not in saved and pw.upper() not in saved, saved)

    # a lone surrogate in finish is replaced, so the result file and everything downstream is storable
    s = new_server()
    call(s, "finish", status="stuck", detail="could not go on \ud800 here", mailto="mailto:a@b.c?subject=\udfff",
         fields_filled={"Na\udc00me": "va\ud800lue"})
    raw = (TMP / "result.json").read_bytes()
    res = json.loads(raw)
    flat = json.dumps(res, ensure_ascii=False)
    check("finish: lone surrogates in detail, mailto and fields are replaced before the result file is written",
          b"\\ud8" not in raw and b"\\udc" not in raw and b"\\udf" not in raw and flat.encode("utf-8")
          and "could not go on" in res["detail"] and "Name" in "".join(res["fields_filled"]).replace("?", ""), raw.decode()[:300])

    # N3 protocol hardening
    s = new_server()
    for bad in ([], {}, None, 7, ["finish"]):
        r = rpc(s, "tools/call", {"name": bad, "arguments": {}})
        check(f"a non-string tool name {bad!r} is an error reply, not a crash", r.get("error", {}).get("code") == -32602, str(r))
    with patch.object(tool_server.ToolServer, "t_view_page", lambda self, a: tool_server._text("bad \ud800 text \udfff")):
        out = io.StringIO()
        msgs = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "view_page", "arguments": {}}} for i in (1, 2)]
        tool_server.serve(new_server(), io.StringIO("\n".join(json.dumps(m) for m in msgs) + "\n"), out)
    replies = [json.loads(x) for x in out.getvalue().splitlines()]
    check("a lone surrogate in page text is replaced; the reply is valid, encodable JSON; the server stays up",
          len(replies) == 2 and "text" in replies[0]["result"]["content"][0]["text"]
          and out.getvalue().encode("utf-8"), out.getvalue()[:200])
    with patch.object(submission_audit, "scrub_passwords", side_effect=ValueError("malformed secrets.json")), \
            patch.object(tool_server.ToolServer, "t_view_page", lambda self, a: tool_server._text("a page " + pw)):
        r = rpc(new_server(), "tools/call", {"name": "view_page", "arguments": {}})
    body = r["result"]["content"][0]["text"]
    check("if scrubbing itself fails the reply is withheld (never sent unscrubbed) and is an error",
          r["result"]["isError"] and pw not in body and "withheld" in body, body)
    with patch.object(agent_driver._JobContext, "absorb_page_evidence", side_effect=ValueError("bad json")):
        s = new_server(JOBO_RESUME_GUARD_FILE=TMP / "g.json", JOBO_TOOL_RESUME=REPO / "personal.example/resume.pdf")
        with patch.object(tool_server.ToolServer, "t_view_page", lambda self, a: tool_server._text("a page")):
            err, text = call(s, "view_page")
        check("an error in post-call bookkeeping still yields the reply", not err and text == "a page", text)
    with patch.object(tool_server.ToolServer, "handle", side_effect=RuntimeError("boom")):
        out = io.StringIO()
        tool_server.serve(new_server(), io.StringIO('{"jsonrpc":"2.0","id":5,"method":"ping"}\n'), out)
    r = json.loads(out.getvalue())
    check("an exception while handling a request is answered as an internal error with the request's id",
          r["id"] == 5 and r["error"]["code"] == -32603, out.getvalue())
    class Unencodable(io.StringIO):
        hit = False

        def write(self, text):
            if "SURR" in text and not self.hit:
                Unencodable.hit = True
                raise UnicodeEncodeError("utf-8", "x", 0, 1, "surrogates not allowed")
            return super().write(text)

    out = Unencodable()
    reqs = ('{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"view_page","arguments":{}}}\n'
            '{"jsonrpc":"2.0","id":7,"method":"ping"}\n')
    with patch.object(tool_server.ToolServer, "t_view_page", lambda self, a: tool_server._text("SURR")):
        tool_server.serve(new_server(), io.StringIO(reqs), out)
    got = [json.loads(x) for x in out.getvalue().splitlines()]
    check("a reply that cannot be written is answered with an error and the loop goes on",
          [g["id"] for g in got] == [6, 7] and got[0]["error"]["code"] == -32603, out.getvalue())

    # S5: the stop file
    stop = TMP / "job.stop"
    stop.unlink(missing_ok=True)
    s = new_server(JOBO_TOOL_STOP=stop)
    with patch.object(tool_server.ToolServer, "t_view_page", lambda self, a: tool_server._text("a page")):
        err, text = call(s, "view_page")
    check("no stop file: calls run", not err and text == "a page", text)
    stop.write_text("stop")
    with patch.object(agent_driver, "_resolve_slider", side_effect=AssertionError("must not run")):
        err, text = call(s, "solve_slider")
    check("with the stop file present a call is refused and runs nothing", err and "stopped by the driver" in text, text)
    out = io.StringIO()
    s = new_server(JOBO_TOOL_STOP=stop)
    reqs = "\n".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "view_page", "arguments": {}}}) for i in (1, 2, 3))
    tool_server.serve(s, io.StringIO(reqs + "\n"), out)
    check("... and the server then exits instead of waiting for more requests", len(out.getvalue().splitlines()) == 1, out.getvalue())
    stop.unlink()

    # S8d: stdout carries protocol only, even if a helper prints
    def noisy(self, a):
        print("NOISE FROM A HELPER")
        sys.stdout.write("MORE NOISE\n")
        return tool_server._text("clean reply")

    fake_in = io.StringIO('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"view_page","arguments":{}}}\n')
    fake_out = io.StringIO()
    new_server()  # resets the guards' module state
    real_in, real_out = sys.stdin, sys.stdout
    sys.stdin, sys.stdout = fake_in, fake_out
    try:
        with patch.object(tool_server.ToolServer, "t_view_page", noisy), patch.dict(os.environ, {
                "JOBO_TOOL_JOB_ID": "77001", "JOBO_TOOL_RESULT": str(TMP / "result.json"), "JOBO_TOOL_STATE": str(TMP / "state.json")}):
            rc = tool_server.main()
        restored = sys.stdout is fake_out
    finally:
        sys.stdin, sys.stdout = real_in, real_out
    lines = fake_out.getvalue().splitlines()
    check("main(): stdout holds protocol lines only (a helper's print goes to stderr)",
          rc == 0 and len(lines) == 1 and json.loads(lines[0])["result"]["content"][0]["text"] == "clean reply"
          and "NOISE" not in fake_out.getvalue(), fake_out.getvalue())
    check("main() puts sys.stdout back", restored)


# --- startup: the MCP handshake must not wait for the heavy imports ----------------

PROBE = REPO / "scripts" / "mcp_startup_probe.py"
SLOW_IMPORT_SEC = 3.0
HANDSHAKE = ({"jsonrpc": "2.0", "id": 1, "method": "server/discover"},
             {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})


def test_startup():
    print("\n[startup] the MCP handshake is answered before the heavy imports (opencode waits ~1.6 s)")
    env = {k: v for k, v in os.environ.items() if k != "JOBO_TOOL_CDP_URL"}
    got = json.loads(subprocess.run([sys.executable, str(PROBE), "imports"], env=env, cwd=TMP, capture_output=True,
                                    text=True, timeout=60).stdout or "{}")
    check("importing module4.tool_server loads no heavy module (sqlalchemy, agent_driver, ...)",
          got.get("loaded") == [], str(got))
    check("module4 still exports Module4Result and run_module4 (now on demand)", got.get("exports") is True, str(got))
    check("the finish statuses are one set", agent_driver.VALID_STATUSES is constants.FINISH_STATUSES)

    state = TMP / "startup.state.json"
    env.update({"JOBO_TOOL_STATE": str(state), "JOBO_TOOL_JOB_ID": "77002", "JOBO_MAIL_TOOLS": "1"})
    start = time.monotonic()
    proc = subprocess.Popen([sys.executable, str(PROBE), "serve", str(SLOW_IMPORT_SEC), "--job-state", str(state)],
                            env=env, cwd=TMP, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=lambda: [lines.put(line) for line in proc.stdout], daemon=True).start()

    def send(*msgs):
        proc.stdin.write("".join(json.dumps(m) + "\n" for m in msgs))
        proc.stdin.flush()

    try:
        send(*HANDSHAKE)
        replies = [json.loads(lines.get(timeout=30)) for _ in range(3)]
        took = time.monotonic() - start
        check(f"discover, initialize and tools/list are answered in under 0.6 s from process start "
              f"(imports slowed by {SLOW_IMPORT_SEC:.0f} s)", took < 0.6, f"{took:.2f}s")
        full = new_server(JOBO_MAIL_TOOLS="1")
        check("... with exactly the replies the built ToolServer gives",
              replies == [full.handle(m) for m in HANDSHAKE if "id" in m], str(replies)[:200])
        deadline = time.monotonic() + SLOW_IMPORT_SEC + 20
        while not state.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        saved = json.loads(state.read_text()) if state.exists() else {}
        check("the ToolServer is then built without waiting for a call: the state file names this pid",
              saved.get("pid") == proc.pid and saved.get("calls") == 0, str(saved)[:200])
        send({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "view_page", "arguments": {}}})
        reply = json.loads(lines.get(timeout=30))
        text = reply.get("result", {}).get("content", [{}])[0].get("text", "")
        check("a tool call is then handled by the ToolServer", reply.get("id") == 4 and "no browser is configured" in text,
              str(reply)[:200])
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
    check("the server exits cleanly when stdin closes", proc.returncode == 0, str(proc.returncode))

    with patch.dict(os.environ, {"JOBO_MAIL_TOOLS": "0"}):
        lazy = tool_server.LazyToolServer()
    listed = rpc(lazy, "tools/list")
    check("JOBO_MAIL_TOOLS=0 reaches the early tools/list too, before any ToolServer exists",
          lazy.server is None and listed == rpc(new_server(JOBO_MAIL_TOOLS="0"), "tools/list"))


# --- part 2: a real headless Chrome ---------------------------------------------------

PAGES = {
    "/form": """<!doctype html><title>Apply</title><h1>Apply to Acme</h1>
<form id=f onsubmit="event.preventDefault(); window.submitted=(window.submitted||0)+1; document.getElementById('res').textContent='Application submitted'">
<label for=n>First name</label><input id=n>
<label for=pc>Postal code</label><input id=pc>
<label for=pw>Password</label><input id=pw type=password>
<label for=em>Email</label><input id=em>
<label for=sel>Years of experience</label><select id=sel><option>Select</option><option>0-1</option><option>2-4</option></select>
<label for=cv>Resume</label><input id=cv type=file>
<button type=submit>Submit application</button></form><p role=status id=res></p>""",
    "/wall": "<!doctype html><title>Verification</title><h1>Verification Required</h1>"
             "<p>Slide right to secure your access</p><button>Retry</button>",
    "/listing": '<!doctype html><title>Listing</title><h1>Job listing</h1>'
                '<a href="/form" target="_blank">Apply on company website</a>',
    "/plain": "<!doctype html><title>Plain</title><h1>Plain</h1>"
              "<button id=b onclick=\"this.textContent='done'\">Press me</button>",
    "/pw": """<!doctype html><title>Account</title><h1>Create account</h1>
<label for=n1>Nickname</label><input id=n1>
<label for=p1>Password</label><input id=p1 type=password value="hunter2secret">
<label for=p2>Show password</label><input id=p2 type=password>
<input id=p3 type=password aria-label="Email address">
<label for=t1>Show password</label><input id=t1>
<label for=t2>Confirm password</label><input id=t2>""",
    "/one": """<!doctype html><title>One field</title><h1>One field</h1>
<form onsubmit="event.preventDefault(); window.submitted=(window.submitted||0)+1">
<label for=q>Full name</label><input id=q></form>""",
    "/relabel": """<!doctype html><title>Wizard</title><h1>Step</h1>
<label for=cv>Resume</label><input id=cv type=file>
<button type=button id=b onclick="window.clicked=(window.clicked||0)+1">Next</button>""",
    "/steps": """<!doctype html><title>Apply at Acme Widgets</title>
<h1 id=h>Application step 1</h1>
<form id=f method=post action=/posted>
<p>Answer a couple of questions for the Acme Widgets backend role.</p>
<button type=button id=next onclick="nextStep()">Next</button>
<button type=submit id=submit style="display:none">Submit application</button>
</form>
<script>
let step = 1;
function nextStep() {
  step++;
  if (step <= 8) {
    document.getElementById('h').textContent = 'Application step ' + step;
  }
  if (step === 9) {
    document.getElementById('h').textContent = 'Review and submit';
    document.getElementById('next').style.display = 'none';
    document.getElementById('submit').style.display = '';
  }
}
</script>""",
    "/posted": """<!doctype html><title>Application submitted</title>
<h1>Application submitted</h1><p>Thank you for applying to Acme Widgets.</p>""",
}


class Env:
    chrome = None
    cdp = ""
    site = ""
    http = None
    posts = 0


def chrome_binary() -> str | None:
    explicit = os.environ.get("JOBO_CHROME_BIN", "").strip()
    if explicit and Path(explicit).exists():
        return explicit
    mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if Path(mac).exists():
        return mac
    for name in ("chromium", "chromium-browser", "chrome", "google-chrome", "google-chrome-stable"):
        found = shutil.which(name)
        if found:
            return found
    return None


def start_browser() -> bool:
    binary = chrome_binary()
    if not binary:
        return False

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = PAGES.get(self.path.split("?")[0])
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write((body or "nope").encode())

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            if self.path.split("?")[0] != "/posted":
                self.send_response(404)
                self.end_headers()
                return
            Env.posts += 1
            body = PAGES["/posted"].encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    Env.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=Env.http.serve_forever, daemon=True).start()
    Env.site = f"http://127.0.0.1:{Env.http.server_port}"
    profile = TMP / "profile"
    Env.chrome = subprocess.Popen(
        [binary, "--headless=new", "--use-mock-keychain", "--remote-debugging-address=127.0.0.1",
         "--remote-debugging-port=0", f"--user-data-dir={profile}", "--no-first-run",
         "--window-size=1000,720", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    port_file = profile / "DevToolsActivePort"
    for _ in range(100):
        if port_file.exists() and port_file.read_text().strip():
            Env.cdp = f"http://127.0.0.1:{int(port_file.read_text().splitlines()[0])}"
            return True
        time.sleep(0.2)
    return False


def stop_browser():
    if Env.chrome:
        Env.chrome.terminate()
    if Env.http:
        Env.http.shutdown()


def browser_server(**env):
    return new_server(JOBO_TOOL_CDP_URL=Env.cdp, **env)


def ref_of(text: str, role: str, name: str) -> str:
    m = re.search(rf'- {role} "{re.escape(name)}"[^\n]*?\[ref=(e\d+)\]', text)
    assert m, f"no {role} {name!r} in view:\n{text}"
    return m.group(1)


def value_of(server, element_id: str) -> str:
    return server.browser._s().evaluate(f"document.getElementById('{element_id}').value")


def test_stale_refs():
    print("\n[9] versioned refs: a stale ref is refused")
    s = browser_server()
    call(s, "open_url", url=Env.site + "/plain")
    _, v1 = call(s, "view_page")
    old = ref_of(v1, "button", "Press me")
    _, v2 = call(s, "view_page")
    new = ref_of(v2, "button", "Press me")
    err, text = call(s, "click", ref=old)
    check("the ref from the previous view is refused as stale", err and "stale" in text.lower(), text)
    check("a fresh view hands out new numbers", old != new)
    err, text = call(s, "click", ref=new)
    check("the fresh ref clicks (real mouse click)", not err and "done" in text, text)
    err, text = call(s, "click", ref="e99999")
    check("a ref that was never issued is refused", err and "does not exist" in text, text)
    err, text = call(s, "click", ref="banana")
    check("a non-ref is refused", err and "not a ref" in text)


def test_typing_guards():
    print("\n[10] typing: made-up values, password fields, password-shaped text")
    s = browser_server()
    call(s, "open_url", url=Env.site + "/form")
    _, v = call(s, "view_page")
    err, text = call(s, "type_text", ref=ref_of(v, "textbox", "Postal code"), text="560001")
    check("a postal code the facts do not give is refused", err and "BLOCKED" in text, text)
    check("... and nothing was typed", value_of(s, "pc") == "")
    _, v = call(s, "view_page")
    err, text = call(s, "type_text", ref=ref_of(v, "textbox", "First name"), text="Alex")
    check("an ordinary fact is typed and read back", not err and "'Alex'" in text and value_of(s, "n") == "Alex", text)
    _, v = call(s, "view_page")
    err, text = call(s, "type_text", ref=ref_of(v, "textbox", "Password"), text="Whatever12!")
    check("a password field is refused", err and "password field" in text.lower(), text)
    check("... and stayed empty", value_of(s, "pw") == "")
    err, text = call(s, "type_text", ref=ref_of(v, "textbox", "Password"), text=PASSWORDS[0])
    check("... even with the real account password", err and not any(pw in text for pw in PASSWORDS), text)
    check("... which was never typed", value_of(s, "pw") == "")
    err, text = call(s, "type_text", ref=ref_of(v, "textbox", "Email"), text="Alex@Zeno2026!")
    check("password-shaped text into an ordinary field is refused",
          err and "looks like a password" in text and not any(pw in text for pw in PASSWORDS), text)
    err, text = call(s, "type_text", ref=ref_of(v, "textbox", "Email"), text="alex.example@example.com")
    check("an email address is not password-shaped", not err, text)
    err, text = call(s, "type_text", ref=ref_of(v, "combobox", "Years of experience"), text="2-4")
    check("a native <select> takes an option by its text", not err and "2-4" in text, text)
    err, text = call(s, "type_text", ref=ref_of(v, "combobox", "Years of experience"), text="40 years")
    check("an unknown option lists the real ones", err and "0-1" in text, text)
    err, text = call(s, "click", ref=ref_of(v, "button", "Resume"))
    check("a file input is never clicked (it would open the OS chooser)", err and "upload_file" in text, text)


def test_resume_gate():
    print("\n[11] the resume gate: no submit before this job's resume is uploaded")
    resume = upload_names.prepare(77001, str(REPO / "personal.example/resume.pdf"), "resume")
    guard_file = str(upload_names.copies_dir() / "77001" / "resume_guard.json")
    s = browser_server(JOBO_TOOL_RESUME=resume, JOBO_RESUME_GUARD_FILE=guard_file)
    call(s, "open_url", url=Env.site + "/form")
    _, v = call(s, "view_page")
    err, text = call(s, "click", ref=ref_of(v, "button", "Submit application"))
    check("a ref click on Submit is blocked before the upload", err and "Submit refused" in text, text)
    check("... and the page was not submitted", s.browser._s().evaluate("window.submitted||0") == 0)
    check("... and the blocked click is not counted as a send",
          json.loads((TMP / "state.json").read_text())["action_total"] == 0)
    err, text = call(s, "click_button", label="Submit application")
    check("click_button (the driver-side gate) refuses it too", "refused" in text.lower(), text)
    check("... still not submitted", s.browser._s().evaluate("window.submitted||0") == 0)
    err, text = call(s, "upload_file", kind="resume")
    check("upload_file attaches and verifies this job's copy",
          "UPLOAD_DONE" in text and Path(resume).name in text, text)
    _, v = call(s, "view_page")
    err, text = call(s, "click", ref=ref_of(v, "button", "Submit application"))
    check("after the verified upload the same click goes through",
          not err and s.browser._s().evaluate("window.submitted||0") == 1, text)
    state = json.loads((TMP / "state.json").read_text())
    check("the state file carries the resume evidence and the click",
          state["resume"]["uploads_ok"] == 1 and state["actions"].get("click", 0) >= 1, str(state))


def test_captcha_flag():
    print("\n[12] a bot wall is flagged: input refused, reported in the state")
    s = browser_server()
    err, text = call(s, "open_url", url=Env.site + "/wall")
    check("the wall's notice is shown", "DataDome" in text, text[:300])
    err, text = call(s, "click", ref="e1")
    check("clicking is refused while the wall is flagged", err and "REFUSED" in text and "wall" in text, text)
    err, text = call(s, "screenshot")
    check("screenshots are refused too (the guard bans them)", err and "BLOCKED" in text, text)
    state = json.loads((TMP / "state.json").read_text())
    check("the state file flags the wall for the driver",
          state["captcha"]["active"] and state["captcha"]["kind"] == "datadome", str(state["captcha"]))
    err, text = call(s, "open_url", url=Env.site + "/plain")
    check("opening another page clears the flag",
          not err and not json.loads((TMP / "state.json").read_text())["captcha"]["active"], text)


def test_new_tab_and_screenshot():
    print("\n[13] a tab the page opens is followed; the listing tab is closed; screenshots are images")
    s = browser_server(JOBO_TOOL_SOURCE_URL=Env.site + "/listing")
    call(s, "open_url", url=Env.site + "/listing")
    _, v = call(s, "view_page")
    err, text = call(s, "click", ref=ref_of(v, "link", "Apply on company website"))
    check("the click result is the NEW tab's form", not err and "Apply to Acme" in text, text[:300])
    for _ in range(30):  # /json/close is asynchronous; a loaded machine can take a moment
        if len(s.browser.pages()) == 1:
            break
        time.sleep(0.1)
    check("the listing tab was closed (one tab left)", len(s.browser.pages()) == 1,
          str([p["url"] for p in s.browser.pages()]))
    reply = rpc(s, "tools/call", {"name": "screenshot", "arguments": {}})["result"]
    img = reply["content"][0]
    check("screenshot returns an image content block",
          img["type"] == "image" and img["mimeType"] == "image/jpeg" and len(img["data"]) > 500)


def listed_number(listing: str, label: str) -> int:
    m = re.search(rf"#(\d+)\s+{re.escape(label)}\b", listing)
    assert m, f"no #{label!r} in:\n{listing}"
    return int(m.group(1))


def test_browser_action_counting():
    print("\n[14] real browser: clicks and keys are counted, plain typing and reading are not")
    s = browser_server()
    call(s, "open_url", url=Env.site + "/form")
    _, v = call(s, "view_page")
    call(s, "scroll", direction="down")
    call(s, "screenshot")
    call(s, "type_text", ref=ref_of(v, "textbox", "First name"), text="Alex")
    check("opening, viewing, scrolling, a screenshot and typing count nothing", state_of()["action_total"] == 0, str(state_of()["actions"]))
    _, v = call(s, "view_page")
    call(s, "click", ref=ref_of(v, "button", "Submit application"))
    check("a ref click is counted", state_of()["actions"].get("click") == 1, str(state_of()["actions"]))
    for key, name in (("Enter", "Enter before anything was typed"), ("Space", "Space on a focused button"), ("Tab", "Tab")):
        s = browser_server()
        call(s, "open_url", url=Env.site + "/plain")
        call(s, "press_key", key=key)
        check(f"press_key {name} is counted", state_of()["actions"].get("press_key") == 1 and state_of()["action_total"] == 1,
              str(state_of()["actions"]))

    # set_field on a one-field form: setting its value never submits, and sends no key
    s = browser_server()
    call(s, "open_url", url=Env.site + "/one")
    err, listing = call(s, "list_fields")
    n = listed_number(listing, "Full name")
    err, text = call(s, "set_field", number=n, value="Alex Example")
    check("set_field filled the one-field form", not err and s.browser._s().evaluate("document.getElementById('q').value") == "Alex Example", text)
    check("... and did NOT submit it (a text box is set by value, not by an Enter key)",
          s.browser._s().evaluate("window.submitted||0") == 0)
    check("... and no key or mouse press was sent", state_of()["action_total"] == 0, str(state_of()["actions"]))


def test_password_inputs_live():
    print("\n[15] password inputs: the live type decides (type_text, set_field), listings hide their values")
    s = browser_server()
    call(s, "open_url", url=Env.site + "/pw")
    err, listing = call(s, "list_fields")
    check("list_fields masks the value of a password input", "hunter2secret" not in listing and "[hidden]" in listing, listing)
    _, v = call(s, "view_page", full=True)
    check("view_page never prints a password input's value", "hunter2secret" not in v, v)
    pw_num = listed_number(listing, "Password")
    boom = patch.object(agent_driver, "_resolve_field", side_effect=AssertionError("handler must not run"))

    # S2: set_field checks the LIVE input type, with a missing or a stale listing
    with boom:
        err, text = call(s, "set_field", number=pw_num, value="hello")
    check("set_field refuses a password input (listing says password)", err and "password field" in text.lower(), text)
    with boom, patch.object(form_filler, "listed_field", return_value=None):
        err, text = call(s, "set_field", number=pw_num, value="hello")
    check("... also with no listing at all", err and "password field" in text.lower(), text)
    with boom, patch.object(form_filler, "listed_field", return_value=("text", "Nickname")):
        err, text = call(s, "set_field", number=pw_num, value="hello")
    check("... also when a stale listing calls that number a text box", err and "password field" in text.lower(), text)
    other = listed_number(listing, "Email address") if "Email address" in listing else None
    if other:
        with boom, patch.object(form_filler, "listed_field", return_value=None):
            err, text = call(s, "set_field", number=other, value="hello")
        check("... also a password input that carries a non-password label", err and "password field" in text.lower(), text)
    check("... and the password input is still the way it was", s.browser._s().evaluate("document.getElementById('p1').value") == "hunter2secret")
    nick = listed_number(listing, "Nickname")
    with patch.object(agent_driver, "_resolve_field", return_value="FIELD_SET: Nickname = 'x'") as handler:
        err, text = call(s, "set_field", number=nick, value="hello")
    check("a normal text box still goes through to the handler", not err and handler.called, text)

    # S3 + S8a: type_text, the live type first, the label exception only for non-password inputs
    _, v = call(s, "view_page")
    for name, ident in (("Password", "p1"), ("Show password", "p2"), ("Email address", "p3")):
        _, v = call(s, "view_page")
        ref = ref_of(v, "textbox", name) if name != "Show password" else re.findall(r'textbox "Show password"[^\n]*?\[ref=(e\d+)\]', v)[0]
        err, text = call(s, "type_text", ref=ref, text="hello")
        check(f"type_text refuses the type=password input labelled {name!r} even for a plain value",
              err and "password field" in text.lower() and s.browser._s().evaluate(f"document.getElementById('{ident}').value") in ("", "hunter2secret"), text)
    _, v = call(s, "view_page")
    refs = re.findall(r'textbox "Show password"[^\n]*?\[ref=(e\d+)\]', v)
    err, text = call(s, "type_text", ref=refs[-1], text="hello")
    check("a plain text box whose label says 'Show password' is not a password input: typing is allowed",
          not err and s.browser._s().evaluate("document.getElementById('t1').value") == "hello", text)
    _, v = call(s, "view_page")
    err, text = call(s, "type_text", ref=ref_of(v, "textbox", "Confirm password"), text="hello")
    check("a type=text box labelled 'Confirm password' (a password box after its show toggle) is refused by its label",
          err and "password field" in text.lower() and s.browser._s().evaluate("document.getElementById('t2').value") == "", text)
    _, v = call(s, "view_page")
    err, text = call(s, "type_text", ref=ref_of(v, "textbox", "Nickname"), text="hello")
    check("an ordinary box takes an ordinary value", not err, text)


def test_live_labels_tabs_and_reconnect():
    print("\n[16] labels read live at action time, tabs opened between views, a dropped websocket")
    # S7a: a control relabelled in place between the view and the click
    resume = upload_names.prepare(77002, str(REPO / "personal.example/resume.pdf"), "resume")
    guard_file = str(upload_names.copies_dir() / "77002" / "resume_guard.json")
    s = browser_server(JOBO_TOOL_RESUME=resume, JOBO_RESUME_GUARD_FILE=guard_file, JOBO_TOOL_JOB_ID="77002")
    call(s, "open_url", url=Env.site + "/relabel")
    _, v = call(s, "view_page")
    ref = ref_of(v, "button", "Next")
    s.browser._s().evaluate("document.getElementById('b').textContent = 'Submit application'")
    err, text = call(s, "click", ref=ref)
    check("a button relabelled to 'Submit application' after the view is gated as a submit (resume not uploaded)",
          err and "Submit refused" in text, text)
    check("... and it was not clicked", s.browser._s().evaluate("window.clicked||0") == 0)
    s = browser_server(JOBO_TOOL_JOB_ID="77003")
    call(s, "open_url", url=Env.site + "/relabel")
    _, v = call(s, "view_page")
    ref = ref_of(v, "button", "Next")
    s.browser._s().evaluate("document.getElementById('b').textContent = 'Submit application'")
    err, text = call(s, "click", ref=ref)
    check("the reply names the label the control has now", "Submit application" in text, text[:200])

    # S7b: a tab opened between two views is followed, even though an action ran in between
    s = browser_server()
    call(s, "open_url", url=Env.site + "/plain")
    _, v = call(s, "view_page")
    s.browser._s().call("Runtime.evaluate", {"expression": f"window.open('{Env.site}/form'); 1", "userGesture": True})
    time.sleep(0.6)
    err, text = call(s, "click", ref=ref_of(v, "button", "Press me"))
    _, v = call(s, "view_page")
    check("a tab that opened before the click is the page of the next view", "Apply to Acme" in v, v[:200])
    check("... which says how many tabs there are", "2 tabs are open" in v, v[:200])

    # S7c: the page websocket dropped
    s = browser_server()
    call(s, "open_url", url=Env.site + "/plain")
    s.browser.session.ws.close()
    err, text = call(s, "view_page")
    check("view_page after a dropped websocket reconnects and answers", not err and "Press me" in text, text[:200])
    _, v = call(s, "view_page")
    s.browser.session.ws.close()
    err, text = call(s, "click", ref=ref_of(v, "button", "Press me"))
    err2, text2 = call(s, "view_page")
    check("an action after a drop reconnects (its first reply may be an error, the next call works)",
          not err2 and ("Press me" in text2 or "done" in text2), text + " | " + text2[:100])
    s = browser_server()
    call(s, "open_url", url=Env.site + "/plain")
    s.browser.session.ws.close()
    first = call(s, "scroll", direction="down")
    second = call(s, "scroll", direction="down")
    check("a tool that talks to the page directly (scroll) recovers on the call after a drop", not second[0], f"{first} {second}")


# --- section [8d]: emailed-code handoff rules (ported from the deleted test_otp_handoff) -------
# Appended section. The rest of get_email_code is [8] above; these are the rules the old
# handoff-loop suite covered that [8] does not: the lookup only accepts mail from this job's
# own timeline (not_before), each later lookup starts after the previous code's mail, the
# plain round cap, and nothing is looked up once the job is finished.


def test_otp_handoff_rules():
    print("\n[8d] get_email_code: not_before, clock advance, round cap, nothing after finish")
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)

    def fresh(code, minutes):
        return otp_lookup.OtpResult(code=code, sender="mail.acme-ats.com", message_id=f"id{code}",
                                    received_at=(now + timedelta(minutes=minutes)).isoformat())

    s = new_server(JOBO_MAIL_TOOLS="1", JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    seen_kw: list[dict] = []
    codes = [fresh("100001", 1), fresh("100002", 2), fresh("100003", 3), fresh("100004", 4)]

    def fake(**kw):
        seen_kw.append(kw)
        return codes[len(seen_kw) - 1]

    with patch.object(otp_lookup, "wait_for_code", side_effect=fake):
        replies = [call(s, "get_email_code", sender_domain="acme-ats.com") for _ in range(agent_driver.MAX_OTP_ROUNDS + 1)]
    first_nb = seen_kw[0]["not_before"]
    check("the first lookup only accepts mail from this job's own timeline (not_before is set, and recent)",
          first_nb is not None and 0 <= (datetime.now(timezone.utc) - first_nb).total_seconds() < 600, str(first_nb))
    check("the lookup is not asked for older mail than the job's own start (clock slack only)",
          (now - first_nb).total_seconds() <= agent_driver.OTP_CLOCK_SLACK_SEC + 5, str(first_nb))
    nbs = [kw["not_before"] for kw in seen_kw]
    check("each later lookup starts after the previous code's mail (a code is never handed over twice)",
          len(nbs) >= 2 and all(b is not None and a is not None and b > a for a, b in zip(nbs, nbs[1:])), str(nbs))
    check(f"{agent_driver.MAX_OTP_ROUNDS} lookups are made, each handing over its own code",
          len(seen_kw) == agent_driver.MAX_OTP_ROUNDS
          and all(f"VERIFICATION_CODE: 10000{i + 1}" in replies[i][1] for i in range(agent_driver.MAX_OTP_ROUNDS)),
          str([r[1][:40] for r in replies]))
    err, text = replies[-1]
    check("the next request is refused with the limit message, without asking the mailbox",
          err and "request limit reached" in text and len(seen_kw) == agent_driver.MAX_OTP_ROUNDS, text)

    s = new_server(JOBO_MAIL_TOOLS="1", JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")
    with patch.object(otp_lookup, "wait_for_code", return_value=fresh("200001", 1)) as stub:
        call(s, "finish", status="stuck", detail="gave up")
        err, text = call(s, "get_email_code", sender_domain="acme-ats.com")
    check("once finish was called, a code request is refused and no lookup is made (the verdict beats the request)",
          err and "finished" in text.lower() and not stub.called, text)


class FakeBrowser:
    """Just enough of cdp_browser.Browser for click / view_page: one control, one page text."""

    def __init__(self, label="Save and Continue", url="https://acme.wd1.myworkdayjobs.com/apply", text=""):
        self.label, self.url, self.text = label, url, text
        self.clicks = 0

    def ref_info(self, ref):
        return {"backend": 1, "role": "button", "name": self.label}

    def live_label(self, ref):
        return "button", self.label

    def click(self, ref):
        self.clicks += 1
        return ""

    def snapshot(self, *, full=False):
        from module4 import cdp_browser
        return cdp_browser.Snapshot(text=self.text or f'- button "{self.label}" [ref=e9]\n',
                                    refs={9: {"backend": 1, "role": "button", "name": self.label}},
                                    url=self.url, title="Apply")

    def take_dialogs(self):
        return []

    def pages(self):
        return [{}]


def fake_server(browser: FakeBrowser, *, resume: bool = True):
    resume_file = TMP / "resume_for_gate.pdf"
    resume_file.write_bytes(b"%PDF-1.4 stub")
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534", **({"JOBO_TOOL_RESUME": str(resume_file)} if resume else {}))
    s.browser = browser
    return s


def test_workday_gate_through_server():
    print("\n[8e] the Workday guard through the tool server's own guard chain (click -> _gate -> guards.pre_call)")
    from module4.guards import workday_guard

    page = {"workday": True, "url": "https://acme.wd1.myworkdayjobs.com/apply",
            "footer": {"label": "Save and Continue", "disabled": False},
            "missing": [{"label": "How Did You Hear About Us?", "why": "empty"}]}
    answered = dict(page, missing=[])
    state = {"now": page}
    with patch.object(workday_guard, "inspect_pages", side_effect=lambda base: [state["now"]]):
        browser = FakeBrowser()
        s = fake_server(browser)
        workday_guard._blocks.clear()
        err, text = call(s, "click", ref="e9")
        check("a click on Save and Continue with a required field empty is refused by the guard chain",
              err and text.startswith("BLOCKED by jobo") and "How Did You Hear About Us?" in text and browser.clicks == 0, text[:200])
        check("... and is not counted as an action (nothing was sent)", state_of()["actions"].get("click", 0) == 0, str(state_of()["actions"]))
        err, text = call(s, "click", ref="e9")
        check("a second try is refused too", err and text.startswith("BLOCKED by jobo") and browser.clicks == 0, text[:120])
        err, text = call(s, "click", ref="e9")
        check("the third try passes, so a misread cannot wall the form", not err and browser.clicks == 1, text[:160])
        workday_guard._blocks.clear()
        state["now"] = answered
        err, text = call(s, "click", ref="e9")
        check("once every required field is answered the click passes", not err and browser.clicks == 2, text[:160])
        state["now"] = page
        workday_guard._blocks.clear()
        other = FakeBrowser(label="Back")
        s2 = fake_server(other)
        err, text = call(s2, "click", ref="e9")
        check("a button that is not the page footer is not touched by the guard", not err and other.clicks == 1, text[:160])
        s3 = fake_server(FakeBrowser(), resume=False)  # no resume file: not inside a jobo apply run
        err, text = call(s3, "click", ref="e9")
        check("outside an apply run (no resume) the Workday guard stays out of the way", not err, text[:160])
    new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534")  # clears JOBO_UPLOAD_RESUME_NAME again


def test_view_page_filtering():
    print("\n[8f] view_page: long pages are cut to form controls, full=true and short pages never are")
    from module4.guards import snapshot_filter

    prose = "\n".join(f'- paragraph "Long marketing sentence number {i} about the company and its benefits."' for i in range(60))
    long_text = prose + '\n- textbox "Full name" [ref=e1]\n- button "Submit application" [ref=e2]\n'
    short_prose = "\n".join(f'- paragraph "Short page sentence number {i} that the filter would drop."' for i in range(14))
    short_text = short_prose + '\n- textbox "Full name" [ref=e1]\n'
    check("setup: the long page is over the filter threshold, the short one under it",
          len(long_text) >= snapshot_filter.MIN_FILTER_CHARS > len(short_text))
    check("setup: the filter WOULD make the short page smaller, so only the threshold keeps it whole",
          len(snapshot_filter.filter_snapshot(short_text)) < len(short_text))
    s = fake_server(FakeBrowser(text=long_text), resume=False)
    err, view = call(s, "view_page")
    check("a long page is cut: the controls stay, the prose goes", 'textbox "Full name"' in view
          and "Long marketing sentence number 5 " not in view, view[:300])
    check("... and the cut view tells the agent how to get the whole text (view_page(full=true))",
          "[jobo: form view" in view and "Call view_page(full=true)" in view and "view_page with full=true" not in view, view[:300])
    err, full = call(s, "view_page", full=True)
    check("full=true returns the page unfiltered, marked as a full view", full.startswith("[full view]")
          and "Long marketing sentence number 5 " in full and "[jobo: form view" not in full, full[:200])
    s = fake_server(FakeBrowser(text=short_text), resume=False)
    err, view = call(s, "view_page")
    check("a short page is never filtered", "Short page sentence number 5 " in view and "[jobo: form view" not in view, view)
    # the marker the filter writes is the only text: nothing else rewrites it
    check("the filter's own marker is what the agent sees", snapshot_filter.MARKER in call(
        fake_server(FakeBrowser(text=long_text), resume=False), "view_page")[1])


class StepBrowser:
    """A fake multi-step form browser for the click-limit and halt tests."""

    def __init__(self, steps=8, advance=True):
        self.steps = steps
        self.advance = advance
        self.step = 0
        self.state_text = "Step 0"
        self.url = "https://apply.example/form/step/0"
        self.clicks = 0
        self.keys: list[str] = []
        self.typed: list[tuple] = []
        self.nav: list[str] = []
        self.scrolled: list[str] = []
        self.screenshots = 0

    def _label(self):
        return "Submit application" if self.step >= self.steps else "Next"

    def ref_info(self, ref):
        return {"backend": 1, "role": "button", "name": self._label()}

    def live_label(self, ref):
        return "button", self._label()

    def node_info(self, ref):
        return {"tag": "input", "type": "text", "label": self._label(), "role": "textbox"}

    def is_secret(self, ref):
        return False

    def click(self, ref=None):
        self.clicks += 1
        if self.advance:
            self.step += 1
            if self.step > self.steps:
                self.state_text = "Application submitted"
                self.url = "https://apply.example/form/done"
            else:
                self.state_text = f"Step {self.step}"
                self.url = f"https://apply.example/form/step/{self.step}"
        return ""

    def click_button(self, label):
        self.clicks += 1
        if self.advance:
            if "submit" in (label or "").lower() or self.step >= self.steps:
                self.step = self.steps + 1
                self.state_text = "Application submitted"
                self.url = "https://apply.example/form/done"
            else:
                self.step += 1
                self.state_text = f"Step {self.step}"
                self.url = f"https://apply.example/form/step/{self.step}"
        return ""

    def type_text(self, ref, text):
        self.typed.append((ref, text))
        return "typed"

    def press(self, key):
        self.keys.append(key)

    def navigate(self, url):
        self.nav.append(url)

    def scroll(self, direction):
        self.scrolled.append(direction)

    def screenshot(self):
        self.screenshots += 1
        return b"\xff\xd8step"

    def snapshot(self, *, full=False):
        from module4 import cdp_browser
        return cdp_browser.Snapshot(
            text=f'- heading "{self.state_text}"\n- button "Next" [ref=e9]\n',
            refs={9: {"backend": 1, "role": "button", "name": "Next"}},
            url=self.url, title="Apply at Acme Widgets")

    def take_dialogs(self):
        return []

    def pages(self):
        return [{}]

    def current_page(self):
        return {"url": self.url, "title": "Apply at Acme Widgets"}


def _step_server(browser: StepBrowser, **env):
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:65534", **env)
    s.browser = browser
    return s


def test_refused_state_names():
    print("\n[8f] state names the provider refuses: shortened for the model, restored in its arguments")
    page = '- option "Andhra Pradesh"\n- option "ARUNACHAL PRADESH"\n- option "Himachal Pradesh"\n- option "Karnataka"'
    s = new_server()
    seen = {}

    def fake(args):
        seen.update(args)
        return tool_server._text(page)

    s.t_view_page = fake
    out = s.call_tool("view_page", {"value": "Andhra P.", "more": ["Arunachal P.", {"x": "Karnataka"}], "n": 3})
    text = out["content"][0]["text"]
    check("neither full name reaches the model", "andhra pradesh" not in text.lower() and "arunachal pradesh" not in text.lower(), text)
    check("both stay recognisable and other states are untouched",
          all(x in text for x in ('"Andhra P."', '"Arunachal P."', '"Himachal Pradesh"', '"Karnataka"')), text)
    check("the tool gets the full names back", seen == {"value": "Andhra Pradesh",
                                                         "more": ["Arunachal Pradesh", {"x": "Karnataka"}], "n": 3}, str(seen))
    s.t_view_page = lambda a: tool_server._error('no option "Andhra Pradesh"')
    text = s.call_tool("view_page", {})["content"][0]["text"]
    check("error replies are shortened too", text == 'no option "Andhra P."', text)


def test_click_limit_progress_and_halt():
    print("\n[8g] click limit counts loops, not progress; hitting any limit halts the job for good")
    # 1. an 8-step form + final submit: every click changes the page, so none is charged
    b = StepBrowser(steps=8)
    s = _step_server(b)

    def resolve(line, **kw):
        b.click_button(line.split("NEED_CLICK:", 1)[-1].strip())
        return "CLICKED: x"

    with patch.object(agent_driver, "_resolve_click", side_effect=resolve):
        first8 = [call(s, "click_button", label="Next") for _ in range(8)]
        err, text = call(s, "click_button", label="Submit application")
    check("8 changing Next steps all succeed (old code refused the 6th)",
          [e for e, _ in first8] == [False] * 8, str([e for e, _ in first8]))
    check("every changing step was refunded from click_rounds",
          s.click_rounds == 0 and s.refunds["click_progress"] == 9, f"{s.click_rounds} {s.refunds}")
    check("the final Submit click succeeds and is recorded as a confirmed submission",
          not err and b.step == 9 and s.submit_maybe and s.submit_confirmed,
          f"{err} step={b.step} maybe={s.submit_maybe} confirmed={s.submit_confirmed}")

    # 2. repeating the same click on an unchanged page charges each one; the 6th trips the limit
    b2 = StepBrowser(advance=False)
    s2 = _step_server(b2)
    seen: list[str] = []

    def unchanged(line, **kw):
        seen.append(line)
        return "CLICKED: x"

    with patch.object(agent_driver, "_resolve_click", side_effect=unchanged):
        res = [call(s2, "click_button", label="Next") for _ in range(agent_driver.MAX_CLICK_ROUNDS + 1)]
    check(f"an unchanged page charges every click: {agent_driver.MAX_CLICK_ROUNDS} allowed, the next refused",
          [e for e, _ in res] == [False] * agent_driver.MAX_CLICK_ROUNDS + [True],
          str([e for e, _ in res]))
    err, text = res[-1]
    check("the refusal says a limit was reached, the job is stopped, no further actions, call finish",
          err and all(w in text.lower() for w in ("limit", "stopped", "no further actions", "finish")), text)
    check("the refused click never reached the click handler", len(seen) == agent_driver.MAX_CLICK_ROUNDS, str(len(seen)))
    check("the server is halted and the state file records the halt",
          bool(s2.halted) and state_of()["halted"] and state_of()["halt_reason"] == s2.halted,
          f"{s2.halted} {state_of().get('halted')} {state_of().get('halt_reason')}")

    # 3. once halted, every acting tool is refused with zero browser/handler/network activity
    before = (b2.clicks, len(b2.typed), len(b2.keys), len(b2.nav), b2.screenshots, dict(s2.actions))
    boom = AssertionError("must not run")
    with patch.object(agent_driver, "_resolve_click", side_effect=boom), \
            patch.object(agent_driver, "_resolve_field", side_effect=boom), \
            patch.object(agent_driver, "_resolve_upload", side_effect=boom), \
            patch.object(agent_driver, "_resolve_slider", side_effect=boom), \
            patch.object(agent_driver, "_resolve_fields_listing", side_effect=boom), \
            patch.object(agent_driver, "_resolve_password_reset", side_effect=boom), \
            patch.object(otp_lookup, "wait_for_code", side_effect=boom):
        blocked = {
            "click": call(s2, "click", ref="e9"),
            "click_button": call(s2, "click_button", label="Submit application"),
            "press_key": call(s2, "press_key", key="Enter"),
            "type_text newline": call(s2, "type_text", ref="e9", text="hi\nthere"),
            "type_text": call(s2, "type_text", ref="e9", text="hi"),
            "set_field": call(s2, "set_field", number=1, value="x"),
            "upload_file": call(s2, "upload_file", kind="resume"),
            "solve_slider": call(s2, "solve_slider"),
            "fill_password": call(s2, "fill_password", ref="e9", purpose="sign_in"),
            "open_reset_link": call(s2, "open_reset_link", domain="x.example"),
            "open_url": call(s2, "open_url", url="https://x.example/next"),
            "get_email_code": call(s2, "get_email_code", sender_domain="x.example"),
            "list_fields": call(s2, "list_fields"),
        }
    for name, (err, text) in blocked.items():
        check(f"after halt {name} is refused with the stop notice",
              err and "request limit reached" in text.lower() and "this job is stopped" in text.lower()
              and "call finish" in text.lower(), f"{name}: {text[:140]}")
    after = (b2.clicks, len(b2.typed), len(b2.keys), len(b2.nav), b2.screenshots, dict(s2.actions))
    check("none of the refused calls touched the browser or counted an action", after == before, f"{before} -> {after}")
    err, text = call(s2, "view_page")
    check("view_page still works after the halt", not err and "Step 0" in text, text[:120])
    err, text = call(s2, "scroll", direction="down")
    check("scroll still works after the halt", not err and b2.scrolled == ["down"], text[:120])
    reply = rpc(s2, "tools/call", {"name": "screenshot", "arguments": {}})["result"]
    check("screenshot still works after the halt",
          not reply["isError"] and reply["content"][0]["type"] == "image" and b2.screenshots == 1, str(reply)[:120])
    err, text = call(s2, "finish", status="submitted", detail="I submitted it")
    saved = json.loads((TMP / "result.json").read_text())
    check("finish(submitted) after a halt records stuck with a truthful not-sent detail",
          not err and saved["status"] == "stuck" and "stopped at" in saved["detail"]
          and "before submitting; not sent" in saved["detail"], json.dumps(saved))
    check("... and no submit action was on record", not s2.submit_maybe and not s2.submit_confirmed, str(state_of()))


def test_each_limit_halts_and_blocks_click():
    print("\n[8h] every per-tool limit sets halted and blocks a later click")
    boom = AssertionError("must not run")

    def case(name, setup, invoke, **env):
        b = StepBrowser(advance=False)
        s = _step_server(b, **env)
        setup(s)
        with patch.object(agent_driver, "_resolve_click", side_effect=boom), \
                patch.object(agent_driver, "_resolve_field", side_effect=boom), \
                patch.object(agent_driver, "_resolve_upload", side_effect=boom), \
                patch.object(agent_driver, "_resolve_slider", side_effect=boom), \
                patch.object(agent_driver, "_resolve_fields_listing", side_effect=boom), \
                patch.object(agent_driver, "_resolve_password_reset", side_effect=boom), \
                patch.object(otp_lookup, "wait_for_code", side_effect=boom):
            err, text = invoke(s)
            hit = bool(s.halted) and state_of()["halted"]
            err2, text2 = call(s, "click", ref="e9")
        check(f"{name}: the limit refusal halts the job", err and hit, f"{err} {s.halted} {text[:120]}")
        check(f"{name}: a later click is refused and clicks nothing",
              err2 and "request limit reached" in text2.lower() and b.clicks == 0,
              f"{text2[:120]} clicks={b.clicks}")

    case("set_field", lambda s: setattr(s, "field_rounds", agent_driver.MAX_FIELD_ROUNDS),
         lambda s: call(s, "set_field", number=1, value="x"))
    case("upload_file", lambda s: setattr(s, "upload_rounds", agent_driver.MAX_UPLOAD_ROUNDS),
         lambda s: call(s, "upload_file", kind="resume"))
    case("list_fields", lambda s: s.counts.__setitem__("list_fields", agent_driver.MAX_FIELD_LIST_ROUNDS),
         lambda s: call(s, "list_fields"))
    case("solve_slider", lambda s: s.counts.__setitem__("solve_slider", agent_driver.MAX_SLIDER_ROUNDS),
         lambda s: call(s, "solve_slider"))
    case("get_email_code", lambda s: s.counts.__setitem__("get_email_code", agent_driver.MAX_OTP_ROUNDS),
         lambda s: call(s, "get_email_code", sender_domain="x.example"))
    case("open_reset_link", lambda s: s.counts.__setitem__("open_reset_link", agent_driver.MAX_PASSWORD_RESET_ROUNDS),
         lambda s: call(s, "open_reset_link", domain="x.example"))
    case("fill_password", lambda s: setattr(s, "password_fills", tool_server.MAX_PASSWORD_FILLS),
         lambda s: call(s, "fill_password", ref="e9", purpose="sign_in"))
    # the global tool-call cap: the first call runs, the next one halts
    b = StepBrowser(advance=False)
    s = _step_server(b, JOBO_TOOL_MAX_CALLS="1")
    err1, _ = call(s, "view_page")
    err2, text2 = call(s, "view_page")
    err3, text3 = call(s, "click", ref="e9")
    check("tool-call cap: past JOBO_TOOL_MAX_CALLS the call is refused and the job halts",
          not err1 and err2 and s.halted and "tool-call limit" in s.halted and state_of()["halted"], f"{err1} {err2} {s.halted}")
    check("tool-call cap: a later click is refused and clicks nothing",
          err3 and "stopped" in text3.lower() and b.clicks == 0, f"{text3[:120]} clicks={b.clicks}")


def test_submit_maybe_and_confirmation():
    print("\n[8i] submit_maybe: a submit-like action before a halt may have been sent; confirmation keeps submitted")
    # a delivered Submit click, then a no-progress loop to the limit
    b = StepBrowser(advance=False)
    s = _step_server(b)
    with patch.object(agent_driver, "_resolve_click", return_value="CLICKED: x"):
        call(s, "click_button", label="Submit application")
        res = [call(s, "click_button", label="Next") for _ in range(agent_driver.MAX_CLICK_ROUNDS)]
    st = state_of()
    check("a delivered Submit click sets submit_maybe; no confirmation was seen",
          st["submit_maybe"] and not st["submit_confirmed"],
          str({k: st.get(k) for k in ("submit_maybe", "submit_confirmed")}))
    check("the loop after it hits the click limit and halts", bool(s.halted) and res[-1][0], f"{s.halted} {res[-1][1][:100]}")
    err, text = call(s, "finish", status="submitted", detail="done")
    saved = json.loads((TMP / "result.json").read_text())
    check("finish(submitted) after that stop records stuck and says it may already have been sent",
          saved["status"] == "stuck" and "stopped at" in saved["detail"]
          and "may already have been sent" in saved["detail"], json.dumps(saved))

    # a refused Submit click (nothing sent) does not set submit_maybe
    b_ref = StepBrowser(advance=False)
    s_ref = _step_server(b_ref)
    with patch.object(agent_driver, "_resolve_click",
                      return_value="CLICK_FAILED: BLOCKED by jobo: Submit refused, resume not verified.\nNo click was sent."):
        call(s_ref, "click_button", label="Submit application")
    check("a Submit click the resume gate refused sent nothing and did not set submit_maybe",
          not s_ref.submit_maybe, str(state_of().get("submit_maybe")))

    # a real confirmation page sets submit_confirmed; a later halt keeps the submitted verdict
    b3 = StepBrowser(steps=1)
    s3 = _step_server(b3)

    def resolve(line, **kw):
        b3.click_button(line.split("NEED_CLICK:", 1)[-1].strip())
        return "CLICKED: x"

    with patch.object(agent_driver, "_resolve_click", side_effect=resolve):
        call(s3, "click_button", label="Next")
        call(s3, "click_button", label="Submit application")
        b3.advance = False
        res = [call(s3, "click_button", label="Next") for _ in range(agent_driver.MAX_CLICK_ROUNDS + 1)]
    check("the confirmation page sets submit_confirmed", s3.submit_maybe and s3.submit_confirmed,
          f"{s3.submit_maybe} {s3.submit_confirmed}")
    check("... and a later no-progress loop still halts the server", bool(s3.halted) and res[-1][0], str(s3.halted))
    call(s3, "finish", status="submitted", detail="Application submitted")
    saved3 = json.loads((TMP / "result.json").read_text())
    check("a genuinely confirmed submission survives the later halt as submitted",
          saved3["status"] == "submitted", json.dumps(saved3))

    # type_text with a newline is an action and a possible submit; plain typing is neither
    b4 = StepBrowser(advance=False)
    s4 = _step_server(b4)
    with patch.object(tool_server.ToolServer, "_gate", return_value=None):
        call(s4, "type_text", ref="e9", text="line one\nline two")
    st4 = state_of()
    check("type_text with a newline counts an action and sets submit_maybe",
          st4["actions"].get("type_text") == 1 and st4["submit_maybe"], str(st4["actions"]))
    b5 = StepBrowser(advance=False)
    s5 = _step_server(b5)
    with patch.object(tool_server.ToolServer, "_gate", return_value=None):
        call(s5, "type_text", ref="e9", text="plain text")
    check("type_text without a newline counts no action and no submit_maybe",
          state_of()["action_total"] == 0 and not s5.submit_maybe, str(state_of()["actions"]))

    # the generic click tool: a Submit-labelled click sets submit_maybe, a Next click does not
    b6 = StepBrowser(steps=0)
    s6 = _step_server(b6)
    err, text = call(s6, "click", ref="e9")
    check("a generic click on a Submit-labelled button sets submit_maybe and recognises the confirmation",
          not err and s6.submit_maybe and s6.submit_confirmed, f"{err} {s6.submit_maybe} {s6.submit_confirmed} {text[:80]}")
    b7 = StepBrowser(steps=8)
    s7 = _step_server(b7)
    err, text = call(s7, "click", ref="e9")
    check("a generic click on Next is counted but is not a possible submit",
          not err and state_of()["actions"].get("click") == 1 and not s7.submit_maybe, f"{state_of()['actions']}")

    # final submit labels beyond "Submit": Complete application / Continue / Done are submit-like
    # for detection; the resume gate regex stays narrow (mid-form Continue must pass).
    for label in ("Complete application", "Continue", "Done", "Confirm and apply"):
        check(f"final submit-like label {label!r}", bool(agent_driver._FINAL_SUBMIT_CLICK_RE.search(label)))
    check("Next is not submit-like", not agent_driver._FINAL_SUBMIT_CLICK_RE.search("Next"))
    check("gate regex keeps mid-form Continue / Save and Continue allowed",
          not agent_driver._SUBMITISH_CLICK_RE.search("Continue")
          and not agent_driver._SUBMITISH_CLICK_RE.search("Save and Continue"))

    # a confirmed submission is recorded as submitted even if the agent said stuck after the halt
    s8 = _step_server(StepBrowser(steps=0))
    s8.halted = "click_button limit (5 clicks)"
    s8.submit_maybe = True
    s8.submit_confirmed = True
    s8._write_state()
    call(s8, "finish", status="stuck", detail="gave up after the limit")
    saved8 = json.loads((TMP / "result.json").read_text())
    check("finish(stuck) after a confirmed submission records submitted, not stuck/not-sent",
          saved8["status"] == "submitted" and "confirmed" in saved8["detail"].lower(), json.dumps(saved8))

    from module4 import opencode_driver as od
    for ended, result in (("finished", {"status": "stuck", "detail": "gave up"}), ("deadline", None)):
        rep = od.RunReport(model="m", result=result, ended=ended,
                           state={"halted": True, "halt_reason": "click_button limit (5 clicks)",
                                  "submit_maybe": True, "submit_confirmed": True})
        out = od.outcome_from_report(rep, base_budget=10, timeout_sec=60)
        check(f"outcome_from_report ({ended}): halt + confirmed page -> submitted, not parked/retried",
              out.status == "submitted" and not out.may_have_been_sent, f"{out.status} {out.detail[:80]}")
    rep = od.RunReport(model="m", result={"status": "stuck", "detail": "gave up"}, ended="finished",
                       state={"halted": True, "halt_reason": "click_button limit (5 clicks)",
                              "submit_maybe": True, "submit_confirmed": False})
    out = od.outcome_from_report(rep, base_budget=10, timeout_sec=60)
    check("... while halt + possible submit without confirmation is parked, never retried",
          out.status == "stuck" and out.may_have_been_sent and "may already have been sent" in out.detail,
          f"{out.status} {out.may_have_been_sent}")


def test_browser_click_limit_progress_and_halt():
    print("\n[17] headless Chrome: an 8-step local form completes and posts once; a halted server refuses click")
    Env.posts = 0
    s = browser_server()
    err, text = call(s, "open_url", url=Env.site + "/steps")
    check("the local multi-step form opens", not err and "Application step 1" in text, text[:200])
    errs = []
    for _ in range(8):
        err, text = call(s, "click_button", label="Next")
        errs.append(err)
    check("all 8 Next clicks succeed under the click limit (each changed the page)",
          errs == [False] * 8 and not s.halted, f"{errs} {s.halted}")
    err, text = call(s, "click_button", label="Submit application")
    check("the final Submit click goes through and the local server received exactly one POST",
          not err and Env.posts == 1 and "the page navigated" in text,
          f"{err} posts={Env.posts} {text[:180]}")
    check("every changing step was refunded and the confirmation was recognised",
          s.click_rounds == 0 and s.refunds["click_progress"] >= 9 and s.submit_maybe and s.submit_confirmed,
          f"rounds={s.click_rounds} refunds={s.refunds} maybe={s.submit_maybe} confirmed={s.submit_confirmed}")
    err, text = call(s, "finish", status="submitted", detail="Application submitted")
    saved = json.loads((TMP / "result.json").read_text())
    check("finish records submitted for the genuine confirmation",
          not err and saved["status"] == "submitted", json.dumps(saved)[:200])

    # a halted server refuses the generic click, and doesn't touch the page
    h = browser_server()
    call(h, "open_url", url=Env.site + "/relabel")
    for _ in range(agent_driver.MAX_CLICK_ROUNDS):
        call(h, "click_button", label="Next")
    err, text = call(h, "click_button", label="Next")
    check("6 no-progress clicks of the same button trip the click limit and halt",
          err and bool(h.halted) and "request limit reached" in text.lower(), text[:160])
    before = h.browser._s().evaluate("window.clicked||0")
    _, view = call(h, "view_page")
    err, text = call(h, "click", ref=ref_of(view, "button", "Next"))
    after = h.browser._s().evaluate("window.clicked||0")
    check("the halted server refuses the generic click with the stop notice and clicks nothing",
          err and "request limit reached" in text.lower() and before == after == 5,
          f"{text[:140]} clicked {before}->{after}")


def main() -> int:
    for fn in (test_protocol, test_tool_list, test_one_at_a_time, test_finish_and_scrubbing, test_tool_words,
               test_caps_and_budget, test_password_refusal_and_listing_helpers, test_email_code_stub,
               test_action_counting, test_hardening, test_otp_handoff_rules, test_workday_gate_through_server,
               test_view_page_filtering, test_startup, test_refused_state_names, test_click_limit_progress_and_halt,
               test_each_limit_halts_and_blocks_click, test_submit_maybe_and_confirmation):
        fn()
    global SKIP
    try:
        if not start_browser():
            SKIP = 9
            print("\n[9-17] SKIPPED: no Chrome/Chromium found (set JOBO_CHROME_BIN)")
        else:
            for fn in (test_stale_refs, test_typing_guards, test_resume_gate, test_captcha_flag,
                       test_new_tab_and_screenshot, test_browser_action_counting, test_password_inputs_live,
                       test_live_labels_tabs_and_reconnect, test_browser_click_limit_progress_and_halt):
                fn()
    finally:
        stop_browser()
        agent_driver._JOB = agent_driver._JobContext()
        shutil.rmtree(TMP, ignore_errors=True)
    # `N/M passed` is the form scripts/run_isolated_regressions.py counts
    print(f"\n{PASS}/{PASS + FAIL} passed" + (f", {FAIL} FAILED" if FAIL else "") + (f", {SKIP} browser groups skipped" if SKIP else ""))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
