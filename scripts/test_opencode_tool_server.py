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

TMP = Path(tempfile.mkdtemp(prefix="jobo_oc_tools_"))
os.environ["JOBO_UPLOAD_COPY_DIR"] = str(TMP / "copies")

from module4 import agent_driver, otp_lookup, tool_server, upload_names  # noqa: E402
from policy import personal  # noqa: E402

PASS = FAIL = SKIP = 0
PASSWORDS = [pw for pw in (personal.account_password(), tool_server.account_guard.STANDARD_PASSWORD) if pw]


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
    for guard in (tool_server.captcha_guard, tool_server.account_guard):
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
                "set_field", "upload_file", "click_button", "solve_slider", "finish"}
    check("the browser, helper and finish tools are offered", set(names) == expected, str(names))
    check("get_email_code is off by default", "get_email_code" not in names)
    check("reset_password is never offered", not any("reset" in n or "password" in n for n in names))
    names = [t["name"] for t in rpc(new_server(JOBO_MAIL_TOOLS="1"), "tools/list")["result"]["tools"]]
    check("get_email_code is offered with JOBO_MAIL_TOOLS=1", "get_email_code" in names)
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
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:1", JOBO_TOOL_RESUME=str(REPO / "personal.example/resume.pdf"))
    with patch.object(agent_driver, "_resolve_upload", return_value="UPLOAD_FAILED: nothing"):
        res = [call(s, "upload_file", kind="resume")[0] for _ in range(agent_driver.MAX_UPLOAD_ROUNDS + 1)]
    check(f"upload_file stops after {agent_driver.MAX_UPLOAD_ROUNDS}", res == [False] * 4 + [True], str(res))
    with patch.object(agent_driver, "_resolve_upload", return_value="UPLOAD_DONE: ALREADY_ATTACHED x"):
        s2 = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:1")
        res = [call(s2, "upload_file", kind="resume")[0] for _ in range(10)]
    check("'already attached' answers are refunded, up to MAX_ALREADY_REFUNDS",
          res.count(True) == 10 - (agent_driver.MAX_UPLOAD_ROUNDS + agent_driver.MAX_ALREADY_REFUNDS), str(res))
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:1")
    with patch.object(agent_driver, "_resolve_click", return_value="CLICKED: x"):
        res = [call(s, "click_button", label="Next")[0] for _ in range(agent_driver.MAX_CLICK_ROUNDS + 1)]
    check(f"click_button stops after {agent_driver.MAX_CLICK_ROUNDS}", res == [False] * 5 + [True], str(res))
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:1")
    with patch.object(agent_driver, "_resolve_slider", return_value="SLIDER_SOLVED"):
        res = [call(s, "solve_slider")[0] for _ in range(3)]
    check("solve_slider stops after 2", res == [False, False, True], str(res))
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:1")
    with patch.object(agent_driver, "_resolve_fields_listing", return_value="FIELDS_LISTED: 3 control(s)"):
        res = [call(s, "list_fields")[0] for _ in range(agent_driver.MAX_FIELD_LIST_ROUNDS + 1)]
    check(f"list_fields stops after {agent_driver.MAX_FIELD_LIST_ROUNDS}",
          res == [False] * agent_driver.MAX_FIELD_LIST_ROUNDS + [True], str(res))
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:1", JOBO_TOOL_MAX_CALLS="3")
    with patch.object(tool_server.ToolServer, "t_view_page", lambda self, a: tool_server._text("a page")):
        res = [call(s, "view_page")[0] for _ in range(4)]
    err, text = call(s, "finish", status="stuck", detail="out of calls")
    check("past JOBO_TOOL_MAX_CALLS everything is refused except finish",
          res == [False] * 3 + [True] and not err, str(res))
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:1")
    long_text = "y" * 30000
    with patch.object(tool_server.ToolServer, "t_view_page", lambda self, a: tool_server._text(long_text)):
        err, text = call(s, "view_page")
    check("a long reply is cut with a note", len(text) < 25000 and "reply cut" in text, str(len(text)))
    err, text = call(s, "open_url", url="file:///etc/passwd")
    check("only http(s) URLs open (no browser needed to refuse)", err and "http" in text.lower(), text)


def test_password_refusal_and_listing_helpers():
    print("\n[7] set_field refuses password fields and never leaks the standard password")
    from module4 import form_filler

    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:1")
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
    s = new_server(JOBO_MAIL_TOOLS="1", JOBO_TOOL_CDP_URL="http://127.0.0.1:1")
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
        err, text = call(s, "get_email_code", sender_domain="linkedin.com")
        check("a LinkedIn lookup is refused before the stub is asked",
              "OTP_REFUSED" in text and len(calls) == 2, text)
        err, text = call(s, "get_email_code", sender_domain="acme-ats.com")
        check("after a refusal no further codes are given", err and "limit" in text.lower(), text)
    s = new_server(JOBO_TOOL_CDP_URL="http://127.0.0.1:1")
    err, text = call(s, "get_email_code", sender_domain="acme-ats.com")
    check("without JOBO_MAIL_TOOLS the tool does not exist", err and "Unknown tool" in text, text)
    s = new_server(JOBO_MAIL_TOOLS="1", JOBO_TOOL_CDP_URL="http://127.0.0.1:1")
    with patch.object(otp_lookup, "wait_for_code", return_value=otp_lookup.OtpResult(code=None, error="no mail")):
        err, text = call(s, "get_email_code", sender_domain="acme-ats.com")
    check("no mail -> a plain 'could not be retrieved' reply", "No verification code could be retrieved" in text, text)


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
}


class Env:
    chrome = None
    cdp = ""
    site = ""
    http = None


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

    Env.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=Env.http.serve_forever, daemon=True).start()
    Env.site = f"http://127.0.0.1:{Env.http.server_port}"
    profile = TMP / "profile"
    Env.chrome = subprocess.Popen(
        [binary, "--headless=new", "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
         f"--user-data-dir={profile}", "--no-first-run", "--window-size=1000,720", "about:blank"],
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
          json.loads((TMP / "state.json").read_text())["submit_like_clicks"] == 0)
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
    check("the state file carries the resume evidence and the submit-like click",
          state["resume"]["uploads_ok"] == 1 and state["submit_like_clicks"] >= 1, str(state))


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
    check("the listing tab was closed (one tab left)", len(s.browser.pages()) == 1,
          str([p["url"] for p in s.browser.pages()]))
    reply = rpc(s, "tools/call", {"name": "screenshot", "arguments": {}})["result"]
    img = reply["content"][0]
    check("screenshot returns an image content block",
          img["type"] == "image" and img["mimeType"] == "image/jpeg" and len(img["data"]) > 500)


def main() -> int:
    for fn in (test_protocol, test_tool_list, test_one_at_a_time, test_finish_and_scrubbing, test_tool_words,
               test_caps_and_budget, test_password_refusal_and_listing_helpers, test_email_code_stub):
        fn()
    global SKIP
    try:
        if not start_browser():
            SKIP = 5
            print("\n[9-13] SKIPPED: no Chrome/Chromium found (set JOBO_CHROME_BIN)")
        else:
            for fn in (test_stale_refs, test_typing_guards, test_resume_gate, test_captcha_flag,
                       test_new_tab_and_screenshot):
                fn()
    finally:
        stop_browser()
        agent_driver._JOB = agent_driver._JobContext()
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{PASS} passed, {FAIL} failed" + (f", {SKIP} browser groups skipped" if SKIP else ""))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
