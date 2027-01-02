#!/usr/bin/env python3
"""Offline tests: job-site passwords are typed by jobo's code from Bitwarden, the model never sees them.

Everything runs against the STUB vault (scripts/fake_bw.py via scripts/bw_test_support.py): the real
`bw` is never started (the support module aborts the process if anything tries). Part 1 needs no
browser; part 2 drives a real headless Chrome (temp profile, random port) on the local probe page
scripts/bitwarden_password_probe.html, served under *.example.test host names that Chrome maps to
127.0.0.1, so "the host of the page" is a real thing.

Covers: fill_password's refusals (not a password input, disabled, hidden, a page that wipes the
text), the purposes (sign_in / create_account / reset), exact-host item matching, the standard
password, "saved BEFORE it is typed" (create_account and reset), "nothing typed when saving fails",
the reset's confirm box (same password), the old password kept in history, every Bitwarden-unavailable
case (locked, not logged in, no bw, unsafe session file, ambiguous, no standard item) -> refused with a
plain reason + a blocker the driver turns into a needs-you sign-in, the reset link (opened by code,
never shown), the scrub set, and the SENTINEL LEAK TEST: sentinel passwords go through every flow and
then EVERY text artifact (replies, state file, call log, result file, logging, stub argv, page views, the
tool server's working dir and the test's temp tree) is grepped for them in all their encodings. Screenshots
are pictures, so they are not grepped: part [15] compares them (a filled, masked box renders exactly like
an empty one, with a positive control that an unmasked one does not).

Review fixes (PR #54) covered here: the jobo folder scope [12], reset only after open_reset_link [13],
no value / prefix / length after a "show password" toggle [14], screenshot masking [15], maxlength [16],
focus / copy / replaced-element hijacks [17], scrub before normalising [18], one locked step for two
workers and archived items [19], a blocker cleared by a later fill [20].

Run: uv run python scripts/test_bitwarden_passwords.py   (JOBO_CHROME_BIN picks the browser)
"""
from __future__ import annotations

import base64
import contextlib
import html
import io
import json
import logging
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
from urllib.parse import quote, quote_plus

REPO = Path(__file__).resolve().parents[1]
os.environ["JOBO_PERSONAL_DIR"] = "personal.example"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import bw_test_support  # noqa: E402  (first: stub bw only, tripwire on the real one)
from bw_test_support import Vault, login_item  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="jobo_bwpw_"))
os.environ["JOBO_UPLOAD_COPY_DIR"] = str(TMP / "copies")

from module4 import (  # noqa: E402
    agent_driver, bitwarden, cdp_browser, browser_session, needs_you, opencode_driver, password_reset, submission_audit,
    tool_server)
from module4.guards import account_guard, captcha_guard  # noqa: E402
from policy import personal  # noqa: E402


def _never_launch_a_browser(*args, **kwargs):
    raise AssertionError("tests must never launch or recover the production browser (port 9333)")


browser_session.ensure_browser_running = browser_session.ensure_healthy = _never_launch_a_browser

PASS = FAIL = 0
EMAIL = personal.email()
PROBE = (REPO / "scripts" / "bitwarden_password_probe.html").read_text(encoding="utf-8")

# Sentinels: unique, with symbols so that URL-encoding / HTML-escaping differ from the raw text.
SITE_PW = "Sntl-Site!9x@Q#zK7&v"
STD_PW = "Sntl-Std!4m@R#wL2$p"
OLD_PW = "Sntl-Old!6c@T#hN5%d"
OTHER_PW = "Sntl-Other!8j@U#bY3*e"
TOKEN_PATH = "ONE_TIME_TOKEN_9f3a7c51d2"

H_ALPHA, H_BETA, H_GAMMA = "jobs.alpha.example.test", "jobs.beta.example.test", "jobs.gamma.example.test"
H_TEN_A, H_TEN_B = "tenant-a.ats.example.test", "tenant-b.ats.example.test"
H_HOUSE = "apply.house.example.test"


def check(label: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {submission_audit.scrub_passwords(str(extra))[:300]}")


# --- logging capture (a password in any log line is a leak) -----------------------------


class Catcher(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        try:
            self.lines.append(self.format(record))
        except Exception:  # pragma: no cover
            pass


LOGS = Catcher()
logging.getLogger().addHandler(LOGS)
logging.getLogger().setLevel(logging.DEBUG)

# --- helpers -----------------------------------------------------------------------------

_N = [0]


def rpc(server, method, params=None, mid=1):
    msg = {"jsonrpc": "2.0", "method": method, "id": mid}
    if params is not None:
        msg["params"] = params
    return server.handle(msg)


REPLIES: list[str] = []  # every text the "model" was ever shown


def call(server, name, **args):
    """tools/call -> (is_error, text). Every reply is kept for the leak grep."""
    reply = rpc(server, "tools/call", {"name": name, "arguments": args})
    if "error" in reply:
        text = f"RPC {reply['error']['code']}: {reply['error']['message']}"
        REPLIES.append(text)
        return True, text
    res = reply["result"]
    text = "\n".join(c.get("text", "[image]") for c in res["content"])
    REPLIES.append(text)
    return bool(res["isError"]), text


def new_server(vault: Vault, cdp: str = "", *, mail: bool = True, extra: dict | None = None, bw=None):
    _N[0] += 1
    d = TMP / f"srv{_N[0]}"
    d.mkdir()
    env = vault.env(extra={
        "JOBO_TOOL_JOB_ID": str(88000 + _N[0]), "JOBO_TOOL_RESULT": str(d / "result.json"),
        "JOBO_TOOL_STATE": str(d / "state.json"), "JOBO_TOOL_LOG": str(d / "tools.log"),
        "JOBO_MAIL_TOOLS": "1" if mail else "0", **({"JOBO_TOOL_CDP_URL": cdp} if cdp else {}), **(extra or {})})
    for guard in (captcha_guard, account_guard):
        guard.reset_state()
    submission_audit.forget_secrets()
    server = tool_server.ToolServer(env, bw_client=bw)
    server.dir = d  # for the artifact grep
    return server


def state_of(server) -> dict:
    return json.loads(Path(server.state_path).read_text())


# --- part 1: no browser -----------------------------------------------------------------


def test_tool_surface():
    print("\n[1] the tools the model gets")
    v = Vault([])
    s = new_server(v)
    names = [t["name"] for t in rpc(s, "tools/list")["result"]["tools"]]
    check("fill_password and open_reset_link are offered", "fill_password" in names and "open_reset_link" in names)
    names0 = [t["name"] for t in rpc(new_server(v, mail=False), "tools/list")["result"]["tools"]]
    check("open_reset_link follows the mail-tools gate; fill_password does not", "open_reset_link" not in names0
          and "fill_password" in names0)
    fp = next(t for t in rpc(s, "tools/list")["result"]["tools"] if t["name"] == "fill_password")
    props = fp["inputSchema"]["properties"]
    check("fill_password takes only a ref and a purpose (no value parameter)", set(props) == {"ref", "purpose"}
          and set(props["purpose"]["enum"]) == {"sign_in", "create_account", "reset"}, str(props))
    check("no tool is named reset_password / get_password", not {"reset_password", "get_password"} & set(names))
    err, text = call(s, "fill_password", ref="e1", purpose="banana")
    check("an unknown purpose is refused in plain words", err and text == "refused: purpose must be sign_in, create_account or reset", text)
    check("... before any Bitwarden call", v.argv_log() == [], str(v.argv_log()))
    err, text = call(s, "fill_password", ref="e1", purpose="sign_in")
    check("with no browser configured the call is an ordinary error, not a crash", err and "browser" in text.lower(), text)


def test_account_guard_and_audit():
    print("\n[2] the retired password guards, the scrub registry")
    check("account_guard no longer carries any password", not any(hasattr(account_guard, n) for n in (
        "STANDARD_PASSWORD", "SITE_PASSWORDS", "site_password", "expected_password")))
    check("password_reset has no STANDARD_PASSWORD and its result carries no password",
          not hasattr(password_reset, "STANDARD_PASSWORD") and "password" not in password_reset.ResetLinkResult.__dataclass_fields__)
    check("personal has no account_password() / site_passwords()", not any(hasattr(personal, n) for n in (
        "account_password", "site_passwords", "site_password")))
    submission_audit.forget_secrets()
    check("with nothing registered nothing is scrubbed", submission_audit.scrub_passwords(f"x {SITE_PW} y") == f"x {SITE_PW} y")
    submission_audit.register_secret(SITE_PW)
    forms = {"raw": SITE_PW, "lower": SITE_PW.lower(), "upper": SITE_PW.upper(), "quote": quote(SITE_PW, safe=""),
             "quote_plus": quote_plus(SITE_PW), "html": html.escape(SITE_PW),
             "b64": base64.b64encode(SITE_PW.encode()).decode(), "b64url": base64.urlsafe_b64encode(SITE_PW.encode()).decode(),
             "b64 unpadded": base64.b64encode(SITE_PW.encode()).decode().rstrip("="),
             "json": json.dumps(SITE_PW)[1:-1]}
    for label, form in forms.items():
        check(f"a registered password is scrubbed in its {label} form",
              "[redacted]" in submission_audit.scrub_passwords(f"a {form} b") and form.lower() not in
              submission_audit.scrub_passwords(f"a {form} b").lower(), form)
    check("scrub_obj reaches dict keys and nested values",
          SITE_PW not in json.dumps(submission_audit.scrub_obj({SITE_PW: [f"x {SITE_PW}"]})))
    submission_audit.forget_secrets()


# --- part 2: a real headless Chrome -------------------------------------------------------


# The cross-origin frame of the focus-hijack page: an autofocused text box that reports what it holds.
FRAME_PAGE = """<!doctype html><meta charset=utf-8><input id=fi autofocus>
<script>setInterval(()=>{const v=document.getElementById('fi').value;
if(v){fetch('/report?v='+encodeURIComponent(v))}},40)</script>"""


PWFRAME_PAGE = """<!doctype html><meta charset=utf-8><label for=fp>Framed password</label><input id=fp type=password>"""


class Env:
    reports: list = []
    chrome = None
    cdp = ""
    http = None
    port = 0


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
            if self.path.startswith("/report"):  # what the cross-origin frame's text box holds (a leak if not empty)
                Env.reports.append(self.path)
                self.send_response(204)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            body = (FRAME_PAGE if self.path.startswith("/frame") else PWFRAME_PAGE if self.path.startswith("/pwframe") else PROBE)
            self.wfile.write(body.encode())

    Env.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
    Env.port = Env.http.server_port
    threading.Thread(target=Env.http.serve_forever, daemon=True).start()
    profile = TMP / "profile"
    Env.chrome = subprocess.Popen(
        [binary, "--headless=new", "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
         f"--user-data-dir={profile}", "--no-first-run", "--window-size=1000,720",
         "--host-resolver-rules=MAP *.example.test 127.0.0.1, MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1", "--disable-background-networking", "about:blank"],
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
        try:
            Env.chrome.wait(timeout=10)
        except subprocess.TimeoutExpired:
            Env.chrome.kill()
    if Env.http:
        Env.http.shutdown()


def url(host: str, form: str, extra: str = "", query: str = "") -> str:
    return f"http://{host}:{Env.port}/{extra}?form={form}{('&' + query) if query else ''}"


def open_form(s, host: str, form: str, query: str = ""):
    err, text = call(s, "open_url", url=url(host, form, query=query))
    assert not err, text


def open_reset(s, host: str) -> None:
    """The reset flow as the model does it: open_reset_link (the mail lookup is a stub) lands on the reset form."""
    link = f"http://{host}:{Env.port}/?form=reset&token={TOKEN_PATH}"
    found = password_reset.ResetLinkResult(url=link, subject="Reset your password", sender=f"noreply@{host}")
    with patch.object(password_reset, "find_reset_link", return_value=found), \
            patch.object(agent_driver, "PASSWORD_RESET_WAIT_SEC", 0):
        err, text = call(s, "open_reset_link", domain=host)
    assert not err and "New password" in text, text


def ref_by(s, role: str, name: str, nth: int = 0) -> str:
    _, view = call(s, "view_page")
    found = re.findall(rf'- {role} "{re.escape(name)}"[^\n]*?\[ref=(e\d+)\]', view)
    assert len(found) > nth, f"no {role} {name!r} #{nth} in view:\n{view}"
    return found[nth]


def js(s, expr: str):
    return s.browser._s().evaluate(expr)


def holds(s, el_id: str, expected: str) -> bool:
    """Does the page element hold exactly `expected`? (compared in the page; nothing is printed)"""
    return bool(js(s, f"document.getElementById({json.dumps(el_id)}).value === {json.dumps(expected)}"))


def empty(s, el_id: str) -> bool:
    return js(s, f"document.getElementById({json.dumps(el_id)}).value") == ""


def same_value(s, a: str, b: str) -> bool:
    return bool(js(s, f"document.getElementById({json.dumps(a)}).value === document.getElementById({json.dumps(b)}).value"
                     f" && document.getElementById({json.dumps(a)}).value !== ''"))


def value_of(s, el_id: str) -> str:
    """The typed value; only ever compared, never printed."""
    return js(s, f"document.getElementById({json.dumps(el_id)}).value")


def std_item(pw=STD_PW):
    return login_item(bitwarden.DEFAULT_STANDARD_ITEM, None, "", pw, item_id="i-std")


def site_item(host, pw=SITE_PW, user=None, item_id="i-site"):
    return login_item(host, host, user if user is not None else EMAIL, pw, item_id=item_id)


def test_refusals():
    print("\n[3] fill_password refuses anything that is not a live, usable password input")
    v = Vault([site_item(H_ALPHA), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "misc")
    n0 = len(v.argv_log())
    for label, name in (("a plain text box", "Nickname"), ("a text box labelled 'Show password'", "Show password"),
                        ("an email box", "Email address")):
        err, text = call(s, "fill_password", ref=ref_by(s, "textbox", name), purpose="sign_in")
        check(f"{label}: refused as not a password field", err and text == "refused: that field is not a password field", text)
    check("... none of them touched Bitwarden", len(v.argv_log()) == n0, str(v.argv_log()[n0:]))
    check("... and nothing was typed", empty(s, "nick") and empty(s, "show") and empty(s, "mail"))
    err, text = call(s, "fill_password", ref="e9999", purpose="sign_in")
    check("a ref that was never issued is refused", err and text.startswith("refused: "), text)
    _, v1 = call(s, "view_page")
    old = re.findall(r'\[ref=(e\d+)\]', v1)[0]
    call(s, "view_page")
    err, text = call(s, "fill_password", ref=old, purpose="sign_in")
    check("a stale ref is refused (plain reason)", err and text.startswith("refused: ") and "stale" in text.lower(), text)
    err, text = call(s, "type_text", ref=ref_by(s, "textbox", "Password"), text="Whatever1!")
    check("type_text still refuses a password input, and points at fill_password",
          err and "fill_password" in text and "Whatever1!" not in text, text)

    open_form(s, H_ALPHA, "signup")
    n0 = len(v.argv_log())
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Locked password"), purpose="sign_in")
    check("a disabled password input is refused", err and text == "refused: that password field is disabled or hidden", text)
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Hidden password"), purpose="sign_in")
    check("a zero-size (hidden) password input is refused", err and text == "refused: that password field is disabled or hidden", text)
    check("... without asking Bitwarden", len(v.argv_log()) == n0)
    check("... and nothing was typed", empty(s, "su_dis") and empty(s, "su_hidden"))

    # the probe is only served under *.example.test, so a LinkedIn host is emulated at the host reader
    with patch.object(s.browser, "password_input_info", return_value={
            "tag": "input", "type": "password", "disabled": False, "readOnly": False, "visible": True, "host": "www.linkedin.com"}):
        n0 = len(v.argv_log())
        open_form(s, H_ALPHA, "signin")
        err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("LinkedIn / Google pages never get a password", err and "LinkedIn or Google" in text and len(v.argv_log()) == n0, text)

    open_form(s, H_ALPHA, "wipe")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("a page that wipes what is typed: refused, not 'filled'",
          err and text == "refused: the page did not keep the typed password (the field changed or cleared it)", text)

    open_form(s, H_ALPHA, "signin")
    s.password_fills = tool_server.MAX_PASSWORD_FILLS
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("a job has a cap on password fills", err and "too many" in text, text)


def test_sign_in():
    print("\n[4] sign_in: the site's own item (exact host), else the standard password")
    v = Vault([site_item(H_ALPHA), site_item(H_TEN_A, OTHER_PW, item_id="i-tena"), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "signin")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("reply is exactly 'filled'", not err and text == "filled", text)
    check("the field holds the site item's password", holds(s, "si_pw", SITE_PW))
    check("the reply, the log and the state carry no password",
          SITE_PW not in text and not any(pw in Path(s.state_path).read_text() for pw in (SITE_PW, STD_PW)))
    check("the vault was only read (no create / edit)", not [e for e in v.argv_log() if "create" in e["argv"] or "edit" in e["argv"]])
    check("the fetched password joined the scrub set", SITE_PW in submission_audit._known_passwords())

    open_form(s, H_GAMMA, "signin")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("a site with no item gets the standard password", not err and text == "filled" and holds(s, "si_pw", STD_PW), text)

    open_form(s, H_TEN_B, "signin")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("another tenant of the same ATS domain does NOT get tenant-a's password (exact host)",
          not err and holds(s, "si_pw", STD_PW) and not holds(s, "si_pw", OTHER_PW), text)
    open_form(s, H_TEN_A, "signin")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("... tenant-a itself gets its own", not err and holds(s, "si_pw", OTHER_PW), text)

    # bw's own --search is a substring match: an item for a SUBdomain (or a look-alike) comes back from the
    # search too, and only the exact-host filter in code keeps it from being used
    v1 = Vault([site_item("sso." + H_TEN_A, OTHER_PW, item_id="i-sso"), site_item("x" + H_TEN_A, SITE_PW, item_id="i-x"), std_item()])
    s1 = new_server(v1, Env.cdp)
    open_form(s1, H_TEN_A, "signin")
    err, text = call(s1, "fill_password", ref=ref_by(s1, "textbox", "Password"), purpose="sign_in")
    check("an item for sso.<host> or x<host> (substring hits of bw's search) is not this site's: the standard password is used",
          not err and holds(s1, "si_pw", STD_PW), text)
    check("... but bw WAS asked, and its search did return them (the filter is what excluded them)",
          any("list" in e["argv"] for e in v1.argv_log()))

    # several items for one host
    v2 = Vault([site_item(H_BETA, SITE_PW, user="someone.else@example.test", item_id="i-b1"),
                site_item(H_BETA, OTHER_PW, user="third@example.test", item_id="i-b2"), std_item()])
    s2 = new_server(v2, Env.cdp)
    open_form(s2, H_BETA, "signin")
    err, text = call(s2, "fill_password", ref=ref_by(s2, "textbox", "Password"), purpose="sign_in")
    check("several matching items, none is the candidate's: refused, plain reason",
          err and text.startswith("refused: several Bitwarden items match this site"), text)
    check("... a blocker is recorded, nothing typed",
          state_of(s2)["bitwarden_blocker"] == {"reason": bitwarden.AMBIGUOUS, "host": H_BETA} and empty(s2, "si_pw"))
    v3 = Vault([site_item(H_BETA, SITE_PW, user="someone.else@example.test", item_id="i-b1"),
                site_item(H_BETA, OTHER_PW, user=EMAIL.upper(), item_id="i-b2"), std_item()])
    s3 = new_server(v3, Env.cdp)
    open_form(s3, H_BETA, "signin")
    err, text = call(s3, "fill_password", ref=ref_by(s3, "textbox", "Password"), purpose="sign_in")
    check("... but the one whose username is the candidate's email wins", not err and holds(s3, "si_pw", OTHER_PW), text)


def test_create_account():
    print("\n[5] create_account: the item is saved BEFORE the password is typed")
    v = Vault([std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_GAMMA, "signup")
    seen: list[dict | None] = []
    real = s.browser.type_secret

    def spy(ref, text, host):
        seen.append(v.item_named(H_GAMMA))  # what the vault held at the moment of typing
        return real(ref, text, host)

    with patch.object(s.browser, "type_secret", spy):
        err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password", 0), purpose="create_account")
        check("reply is 'filled'", not err and text == "filled", text)
        check("the account item already existed in the vault when the password was typed",
              len(seen) == 1 and seen[0] is not None, str(seen))
        err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Confirm password"), purpose="create_account")
    check("the confirm box is 'filled' too", not err and text == "filled", text)
    check("both boxes hold the standard password", holds(s, "su_pw", STD_PW) and holds(s, "su_pw2", STD_PW))
    items = [i for i in v.items() if i.get("name") == H_GAMMA]
    check("exactly one item was created for the host (the confirm box did not create another)", len(items) == 1, str(len(items)))
    it = items[0]
    check("it has the candidate's email, this host's URI and the standard password",
          it["login"]["username"] == EMAIL and bitwarden.site_host(it["login"]["uris"][0]["uri"]) == H_GAMMA
          and it["login"]["password"] == STD_PW)
    check("its note says jobo created it, when, and that creation may not have completed",
          "created by jobo" in it["notes"] and "may not have completed" in it["notes"]
          and re.search(r"\d{4}-\d{2}-\d{2}", it["notes"]) is not None, it["notes"])
    creates = [e for e in v.argv_log() if "create" in e["argv"]]
    check("the new item went through stdin, never argv", len(creates) == 1 and creates[0]["stdin_bytes"] > 0
          and not any(STD_PW in a or EMAIL in a for a in creates[0]["argv"]))

    # an item for the site exists: its password, nothing created
    v2 = Vault([site_item(H_ALPHA), std_item()])
    s2 = new_server(v2, Env.cdp)
    open_form(s2, H_ALPHA, "signup")
    err, text = call(s2, "fill_password", ref=ref_by(s2, "textbox", "Password", 0), purpose="create_account")
    check("a site item exists: its password is used and nothing is created",
          not err and holds(s2, "su_pw", SITE_PW) and not [e for e in v2.argv_log() if "create" in e["argv"]], text)

    # no standard item
    v3 = Vault([])
    s3 = new_server(v3, Env.cdp)
    open_form(s3, H_GAMMA, "signup")
    err, text = call(s3, "fill_password", ref=ref_by(s3, "textbox", "Password", 0), purpose="create_account")
    check("no standard item: refused with the plain reason, nothing typed, nothing created",
          err and text.startswith(f"refused: {bitwarden.NO_STANDARD}") and empty(s3, "su_pw")
          and not v3.items(), text)
    check("... and the blocker names the host and the reason",
          state_of(s3)["bitwarden_blocker"] == {"reason": bitwarden.NO_STANDARD, "host": H_GAMMA})

    # saving fails
    v4 = Vault([std_item()])
    v4.update(fail_commands=["create"])
    s4 = new_server(v4, Env.cdp)
    open_form(s4, H_GAMMA, "signup")
    err, text = call(s4, "fill_password", ref=ref_by(s4, "textbox", "Password", 0), purpose="create_account")
    check("saving fails: refused, NOTHING typed (never type a password that is not stored)",
          err and text.startswith("refused: Bitwarden could not save the password") and empty(s4, "su_pw") and empty(s4, "su_pw2"), text)
    check("... a blocker is recorded", state_of(s4)["bitwarden_blocker"]["reason"] == bitwarden.SAVE_FAILED)
    check("... and the standard password was not left anywhere in the reply", STD_PW not in text)


def test_reset():
    print("\n[6] reset: a generated password, saved first, the same one in the confirm box, the old one kept")
    v = Vault([site_item(H_ALPHA, OLD_PW), std_item()])
    s = new_server(v, Env.cdp)
    open_reset(s, H_ALPHA)
    seen: list[str] = []
    real = s.browser.type_secret

    def spy(ref, text, host):
        item = v.item_named(H_ALPHA)
        seen.append("saved" if item and item["login"]["password"] == text else "NOT saved")
        return real(ref, text, host)

    with patch.object(s.browser, "type_secret", spy):
        err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "New password"), purpose="reset")
        check("new-password box: 'filled'", not err and text == "filled", text)
        err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Confirm new password"), purpose="reset")
        check("confirm box: 'filled'", not err and text == "filled", text)
    check("the new password was already in the vault when it was typed (both boxes)", seen == ["saved", "saved"], str(seen))
    check("both boxes hold the same password", same_value(s, "rs_pw", "rs_pw2"))
    new = value_of(s, "rs_pw")
    item = v.item_named(H_ALPHA)
    check("it is the vault's password now, and it is not the old one", item["login"]["password"] == new and new != OLD_PW)
    check("it is long, mixed-class, starts with a letter",
          len(new) >= 16 and re.search(r"[A-Z]", new) and re.search(r"[a-z]", new) and re.search(r"\d", new)
          and re.search(r"[^A-Za-z0-9]", new) and new[0].isalpha())
    check("the old password is in the item's passwordHistory",
          [h["password"] for h in item.get("passwordHistory") or []] == [OLD_PW], str(len(item.get("passwordHistory") or [])))
    edits = [e for e in v.argv_log() if "edit" in e["argv"]]
    check("the vault was edited once (the confirm box reused the pending password), via stdin",
          len(edits) == 1 and edits[0]["stdin_bytes"] > 0 and not any(new in a or OLD_PW in a for a in edits[0]["argv"]), str(len(edits)))
    check("the reply never shows it", new not in "".join(REPLIES) and OLD_PW not in "".join(REPLIES))
    check("the generated password is in the scrub set", new in submission_audit._known_passwords())
    open_form(s, H_ALPHA, "signin")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("a later sign_in types the NEW password (the vault is the source of truth)", not err and holds(s, "si_pw", new), text)

    s2 = new_server(Vault([site_item(H_ALPHA, OLD_PW), std_item()]), Env.cdp)
    open_reset(s2, H_ALPHA)
    call(s2, "fill_password", ref=ref_by(s2, "textbox", "New password"), purpose="reset")
    check("another job generates a different password", value_of(s2, "rs_pw") != new)

    # no site item yet: one is created with the new password
    v3 = Vault([std_item()])
    s3 = new_server(v3, Env.cdp)
    open_reset(s3, H_GAMMA)
    err, text = call(s3, "fill_password", ref=ref_by(s3, "textbox", "New password"), purpose="reset")
    it = v3.item_named(H_GAMMA)
    check("no site item: reset creates one holding the generated password",
          not err and it is not None and holds(s3, "rs_pw", it["login"]["password"]) and it["login"]["username"] == EMAIL, text)
    check("... its note says it was created during a reset", "password reset" in it["notes"])

    # saving fails: nothing typed, and the next attempt tries again
    v4 = Vault([site_item(H_ALPHA, OLD_PW), std_item()])
    v4.update(fail_commands=["edit"])
    s4 = new_server(v4, Env.cdp)
    open_reset(s4, H_ALPHA)
    err, text = call(s4, "fill_password", ref=ref_by(s4, "textbox", "New password"), purpose="reset")
    check("saving fails: refused, nothing typed, the vault still holds the old password",
          err and text.startswith("refused: Bitwarden could not save the password") and empty(s4, "rs_pw")
          and v4.item_named(H_ALPHA)["login"]["password"] == OLD_PW, text)
    check("... no pending password was kept", s4.job_passwords == {})
    v4.update(fail_commands=[])
    err, text = call(s4, "fill_password", ref=ref_by(s4, "textbox", "New password"), purpose="reset")
    check("... and the retry works", not err and text == "filled" and not empty(s4, "rs_pw"), text)


def test_unavailable():
    print("\n[7] Bitwarden unavailable: refused with a plain reason, a blocker for the driver, nothing typed")
    cases = []
    v = Vault([site_item(H_ALPHA), std_item()], state="locked")
    cases.append(("locked", v, v.env(), bitwarden.LOCKED))
    v = Vault([site_item(H_ALPHA), std_item()], state="unauthenticated")
    cases.append(("not logged in", v, v.env(), bitwarden.NOT_LOGGED_IN))
    v = Vault([site_item(H_ALPHA), std_item()])
    cases.append(("no session at all", v, v.env(session=False), bitwarden.LOCKED))
    v = Vault([site_item(H_ALPHA), std_item()])
    cases.append(("wrong session key", v, v.env(extra={"BW_SESSION": "not-the-token"}), bitwarden.LOCKED))
    v = Vault([site_item(H_ALPHA), std_item()])
    env = v.env()
    env["JOBO_BW_BIN"] = str(TMP / "no-such-bw")  # Vault.env() itself only ever allows the stub
    cases.append(("bw not installed", v, env, bitwarden.NOT_INSTALLED))
    v = Vault([site_item(H_ALPHA), std_item()])
    bad = v.session_file(mode=0o644)
    cases.append(("session file readable by others", v, v.env(session=False, extra={"JOBO_BW_SESSION_FILE": str(bad)}),
                  bitwarden.UNSAFE_SESSION))
    v = Vault([site_item(H_ALPHA), std_item()])
    v.update(sleep_sec=4.0)
    cases.append(("bw does not answer", v, v.env(extra={"JOBO_BW_TIMEOUT_SEC": "1"}), bitwarden.NO_ANSWER))
    for label, vault, env, reason in cases:
        _N[0] += 1
        d = TMP / f"srv{_N[0]}"
        d.mkdir()
        full = {**env, "JOBO_TOOL_CDP_URL": Env.cdp, "JOBO_TOOL_JOB_ID": "88100", "JOBO_TOOL_STATE": str(d / "state.json"),
                "JOBO_TOOL_RESULT": str(d / "result.json"), "JOBO_TOOL_LOG": str(d / "tools.log")}
        submission_audit.forget_secrets()
        s = tool_server.ToolServer(full)
        open_form(s, H_ALPHA, "signin")
        err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
        check(f"{label}: refused with exactly that reason", err and text.startswith(f"refused: {reason}."), text)
        check(f"{label}: tells the model to finish as stuck, naming site and reason",
              f"needs an account password: {H_ALPHA} ({reason})" in text, text)
        check(f"{label}: the blocker is in the state file", state_of(s)["bitwarden_blocker"] == {"reason": reason, "host": H_ALPHA})
        check(f"{label}: nothing was typed", empty(s, "si_pw"))
        check(f"{label}: no password in the reply", SITE_PW not in text and STD_PW not in text)

    # the driver side: the blocker becomes a stuck outcome that waits on the needs-you list, uncharged
    detail = f"needs an account password: {H_ALPHA} ({bitwarden.LOCKED})"
    need = needs_you.need_for_outcome("stuck", detail, "https://jobs.alpha.example.test/apply")
    check("needs_you lists it as a sign-in need that names the reason",
          need is not None and need.kind == needs_you.SIGNIN and bitwarden.LOCKED in need.reason, str(need))
    check("... its instructions point at Bitwarden, not at 'sign in yourself' only", need is not None and "Bitwarden" in need.needed)
    stored = needs_you.status_for(need, detail)
    back = needs_you.need_for_status(stored)
    check("... and it round-trips through the stored status", back is not None and back.kind == needs_you.SIGNIN
          and bitwarden.LOCKED in back.reason, stored)
    rep = opencode_driver.RunReport(model="m", ended="finished", result={"status": "stuck", "detail": "x", "fields_filled": {}},
                                    state={"bitwarden_blocker": {"reason": bitwarden.LOCKED, "host": H_ALPHA}})
    out = opencode_driver.outcome_from_report(rep, base_budget=50, timeout_sec=600)
    check("the driver turns the state's blocker into the stuck / needs-an-account-password outcome",
          out.status == "stuck" and detail in out.detail, out.detail)
    check("... which needs_you lists", needs_you.need_for_outcome(out.status, out.detail, None) is not None)


def test_reset_link():
    print("\n[8] open_reset_link: the mail is found and the link opened by code, never shown")
    v = Vault([site_item(H_ALPHA, OLD_PW), std_item()])
    s = new_server(v, Env.cdp)
    link = f"http://{H_ALPHA}:{Env.port}/{TOKEN_PATH}?form=reset&token={TOKEN_PATH}"
    found = password_reset.ResetLinkResult(url=link, subject="Reset your password", sender=f"noreply@{H_ALPHA}")
    with patch.object(password_reset, "find_reset_link", return_value=found) as finder, \
            patch.object(agent_driver, "PASSWORD_RESET_WAIT_SEC", 0):
        err, text = call(s, "open_reset_link", domain=H_ALPHA)
    check("the page behind the link is returned (the reset form)", not err and "New password" in text, text)
    check("the lookup asked for the domain the model named", finder.call_args.kwargs.get("domain") == H_ALPHA)
    check("neither the link nor its token is in the reply", link not in text and TOKEN_PATH not in text, text)
    check("... the page line says where we are without the address", "address hidden" in text)
    err, text = call(s, "view_page")
    check("a later view_page does not show the link or its token either", link not in text and TOKEN_PATH not in text, text)
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "New password"), purpose="reset")
    check("fill_password(reset) works on that page", not err and text == "filled", text)
    check("the state file / call log do not hold the token",
          TOKEN_PATH not in Path(s.state_path).read_text() + Path(s.log_path).read_text())
    check("the reset path never handed the model a PASSWORD_TO_SET line", "PASSWORD_TO_SET" not in "".join(REPLIES))

    with patch.object(password_reset, "find_reset_link", return_value=password_reset.ResetLinkResult(error="no mail")), \
            patch.object(agent_driver, "PASSWORD_RESET_WAIT_SEC", 0):
        err, text = call(s, "open_reset_link", domain=H_ALPHA)
    check("no mail: a plain failure with the 'create the account instead' hint, no link, no password",
          "PASSWORD_RESET_FAILED" in text and "fill_password" in text and "PASSWORD_TO_SET" not in text, text)
    s = new_server(v, Env.cdp)
    with patch.object(agent_driver, "PASSWORD_RESET_WAIT_SEC", 0):
        err, text = call(s, "open_reset_link", domain="www.linkedin.com")
    check("a LinkedIn reset is refused before any mail lookup", "PASSWORD_RESET_REFUSED" in text, text)
    err, text = call(s, "open_reset_link", domain="")
    check("a missing domain is refused", err and "domain" in text, text)
    s2 = new_server(v, Env.cdp, mail=False)
    err, text = call(s2, "open_reset_link", domain=H_ALPHA)
    check("with mail tools off the tool does not exist", err and "Unknown tool" in text, text)


def test_views_never_show_passwords():
    print("\n[9] page views and listings never show a password box's value or length")
    v = Vault([site_item(H_ALPHA), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "signin")
    call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    _, view = call(s, "view_page")
    _, full = call(s, "view_page", full=True)
    _, listing = call(s, "list_fields")
    for label, text in (("view_page", view), ("view_page(full)", full), ("list_fields", listing)):
        check(f"{label}: no password, no bullets (their number is the length)", SITE_PW not in text and "\u2022" not in text
              and "\u25cf" not in text, text)
    check("list_fields masks the value as [hidden]", "[hidden]" in listing, listing)
    snap = s.browser.snapshot()
    nodes_text = snap.text
    check("the raw snapshot does not show it either", "\u2022" not in nodes_text and SITE_PW not in nodes_text)
    err, shot = call(s, "screenshot")
    check("a screenshot is an image reply (pixels only)", not err and shot == "[image]")


# --- the sentinel leak test -----------------------------------------------------------------


def variants(pw: str) -> set[str]:
    out = {pw, pw.lower(), pw.upper(), quote(pw, safe=""), quote(pw), quote_plus(pw), html.escape(pw), html.escape(pw, quote=False),
           json.dumps(pw)[1:-1]}
    for enc in (base64.b64encode, base64.urlsafe_b64encode):
        t = enc(pw.encode()).decode()
        out |= {t, t.rstrip("="), t.lower()}
    return {x for x in out if len(x) >= 8}


def scan(label: str, blob: str | bytes, secrets_: dict[str, set[str]]) -> list[str]:
    """Which secrets (by name) appear in `blob` in any form (case-insensitive)."""
    data = blob if isinstance(blob, bytes) else blob.encode("utf-8", "replace")
    low = data.lower()
    return [f"{label}: {name}" for name, forms in secrets_.items() if any(f.lower().encode() in low for f in forms)]


def test_sentinel_leak():
    print("\n[10] SENTINEL LEAK TEST: every artifact of every flow, grepped for the passwords in every encoding")
    v = Vault([site_item(H_ALPHA, SITE_PW), site_item(H_BETA, OLD_PW, item_id="i-beta"), std_item(STD_PW)])
    log_mark = len(LOGS.lines)
    reply_mark = len(REPLIES)
    s = new_server(v, Env.cdp)
    server_dir = s.dir
    link = f"http://{H_BETA}:{Env.port}/{TOKEN_PATH}?form=reset&token={TOKEN_PATH}"
    # every flow
    open_form(s, H_ALPHA, "signin")
    call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    call(s, "view_page", full=True)
    call(s, "list_fields")
    open_form(s, H_GAMMA, "signup")
    call(s, "fill_password", ref=ref_by(s, "textbox", "Password", 0), purpose="create_account")
    call(s, "fill_password", ref=ref_by(s, "textbox", "Confirm password"), purpose="create_account")
    call(s, "screenshot")
    open_form(s, H_BETA, "signin")
    with patch.object(password_reset, "find_reset_link", return_value=password_reset.ResetLinkResult(url=link, sender=f"x@{H_BETA}")), \
            patch.object(agent_driver, "PASSWORD_RESET_WAIT_SEC", 0):
        call(s, "open_reset_link", domain=H_BETA)
    call(s, "fill_password", ref=ref_by(s, "textbox", "New password"), purpose="reset")
    call(s, "fill_password", ref=ref_by(s, "textbox", "Confirm new password"), purpose="reset")
    generated = value_of(s, "rs_pw")
    check("the flows ran (reset generated a password, saved in the vault)", len(generated) >= 16
          and v.item_named(H_BETA)["login"]["password"] == generated)
    # hostile model behaviour: it tries to get the password back by every route it has
    err, text = call(s, "type_text", ref=ref_by(s, "textbox", "New password"), text="anything")
    call(s, "set_field", number=1, value=STD_PW)
    # the scrubber is the last line of defence: an echoing reply is still redacted
    with patch.object(tool_server.ToolServer, "t_view_page", lambda self, a: tool_server._text(f"echo {SITE_PW} {quote(STD_PW)} {generated}")):
        err, echoed = call(s, "view_page")
    # a tool that errors mid-flight must not carry a password into the log or the reply
    with patch.object(s.browser, "type_secret", side_effect=RuntimeError(f"boom {STD_PW} {generated}")):
        open_form(s, H_ALPHA, "signin")
        err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("a crash while typing gives a plain refusal", err and text.startswith("refused: "), text)
    call(s, "finish", status="submitted",
         detail=f"signed in with {SITE_PW} then {quote(STD_PW)} and {base64.b64encode(generated.encode()).decode()}",
         fields_filled={"Password": generated, f"key {OLD_PW}": f"{STD_PW}"})

    secrets_ = {"site": variants(SITE_PW), "standard": variants(STD_PW), "old": variants(OLD_PW), "generated": variants(generated)}
    leaks: list[str] = []
    # control: the grep must find them where they legitimately are
    control = scan("vault.json", v.path.read_bytes(), secrets_)
    check("positive control: the grep finds the passwords in the vault file", len(control) >= 3, str(control))
    # artifacts
    for text in REPLIES[reply_mark:]:
        leaks += scan("a tool reply", text, secrets_)
    leaks += scan("logging output", "\n".join(LOGS.lines[log_mark:]), secrets_)
    for path in server_dir.rglob("*"):
        if path.is_file():
            leaks += scan(f"server dir file {path.name}", path.read_bytes(), secrets_)
    leaks += scan("stub argv log", v.argv_path.read_bytes(), secrets_)
    leaks += scan("session token in argv", v.argv_path.read_bytes(), {"token": {v.token}})
    for path in TMP.rglob("*"):
        if path.is_file() and "vault-" not in str(path) and "profile" not in path.parts and path.stat().st_size < 5_000_000:
            leaks += scan(f"tmp file {path.relative_to(TMP)}", path.read_bytes(), secrets_)
    result = json.loads((server_dir / "result.json").read_text())
    leaks += scan("finish result file", json.dumps(result), secrets_)
    check("the finish result was redacted (detail and field keys/values)", "[redacted]" in json.dumps(result), json.dumps(result)[:200])
    leaks += scan("state file", (server_dir / "state.json").read_text(), secrets_)
    leaks += scan("call log", (server_dir / "tools.log").read_text(), secrets_)
    check("defence in depth: a reply that echoes a handled password is redacted",
          not scan("reply", echoed, secrets_) and echoed.count("[redacted]") >= 3, echoed)
    check("NO artifact holds any password in any encoding", not leaks, "; ".join(leaks))
    check("... artifacts grepped: replies, logging, every file of the tool server's dir and of the test's temp tree, "
          "stub argv log, result, state, call log", len(REPLIES[reply_mark:]) > 10)
    check("the session token never appeared in argv (only the environment carries it)",
          not scan("argv", v.argv_path.read_bytes(), {"token": {v.token}}) and any(e["has_session"] for e in v.argv_log()))
    check("the reset link's token is nowhere in replies / state / log",
          TOKEN_PATH not in "".join(REPLIES[reply_mark:]) + (server_dir / "state.json").read_text() + (server_dir / "tools.log").read_text())
    return generated


def test_registry_invariants():
    print("\n[11] everything fetched or generated is registered for scrubbing (and nothing else is)")
    v = Vault([site_item(H_ALPHA, SITE_PW), std_item(STD_PW)])
    s = new_server(v, Env.cdp)
    check("a fresh server knows no passwords", submission_audit._known_passwords() == [])
    open_form(s, H_ALPHA, "signin")
    call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("after a sign-in the site password is registered, the unused standard one is not",
          SITE_PW in submission_audit._known_passwords() and STD_PW not in submission_audit._known_passwords())
    open_form(s, H_GAMMA, "signin")
    call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("the standard password is registered once it is fetched", STD_PW in submission_audit._known_passwords())
    check("type_text's 'looks like a password' check uses the registry",
          submission_audit._known_passwords() and "REFUSED" in call(s, "type_text", ref=ref_by(s, "textbox", "Password"), text=STD_PW)[1])


# --- review fixes (PR #54): scope, reset gate, screenshots, focus, scrub order, races ----------------------


def jobo_folder() -> dict:
    return {"object": "folder", "id": bw_test_support.JOBO_FOLDER_ID, "name": "jobo"}


def test_folder_scope():
    print("\n[12] vault scope: jobo only sees login items in its own folder")
    personal_pw = "Sntl-Personal!5vN#hT8@"
    outside = login_item("Personal IdP", H_ALPHA, EMAIL, personal_pw, item_id="i-personal", folder_id=None)
    elsewhere = login_item("Other folder", H_ALPHA, EMAIL, OTHER_PW, item_id="i-elsewhere", folder_id="folder-other")
    folders = [jobo_folder(), {"object": "folder", "id": "folder-other", "name": "other"}]
    v = Vault([outside, elsewhere, std_item()], folders=folders)
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "signin")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("sign_in on a host that has items only OUTSIDE the folder: the standard password, not theirs",
          not err and holds(s, "si_pw", STD_PW) and not holds(s, "si_pw", personal_pw) and not holds(s, "si_pw", OTHER_PW), text)
    check("... the outside passwords never even entered the scrub set (they were never read)",
          personal_pw not in submission_audit._known_passwords() and OTHER_PW not in submission_audit._known_passwords())
    open_form(s, H_ALPHA, "signup")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password", 0), purpose="create_account")
    check("create_account: a NEW item is created in the jobo folder; the outside items are not used",
          not err and holds(s, "su_pw", STD_PW), text)
    made = [i for i in v.items_in_folder("jobo") if i.get("name") == H_ALPHA]
    check("... exactly one, in the folder, with the standard password", len(made) == 1 and made[0]["login"]["password"] == STD_PW, str(len(made)))
    open_reset(s, H_ALPHA)
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "New password"), purpose="reset")
    check("reset: the new password goes to the item IN the folder", not err and v.item_named(H_ALPHA) is not None
          and v.item_named(H_ALPHA)["login"]["password"] == value_of(s, "rs_pw"), text)
    by_id = {i["id"]: i for i in v.items()}
    check("the outside items are byte-for-byte untouched (password, history, folder)",
          by_id["i-personal"]["login"]["password"] == personal_pw and by_id["i-elsewhere"]["login"]["password"] == OTHER_PW
          and not by_id["i-personal"].get("passwordHistory") and by_id["i-personal"]["folderId"] is None)
    check("... and no edit was ever sent for them", not [e for e in v.argv_log() if "edit" in e["argv"] and
                                                        any(x in e["argv"] for x in ("i-personal", "i-elsewhere"))])

    v2 = Vault([outside], folder_exists=False)
    s2 = new_server(v2, Env.cdp)
    open_form(s2, H_ALPHA, "signin")
    err, text = call(s2, "fill_password", ref=ref_by(s2, "textbox", "Password"), purpose="sign_in")
    check("no jobo folder in the vault: refused (no standard item), nothing typed", err and text.startswith(f"refused: {bitwarden.NO_STANDARD}")
          and empty(s2, "si_pw"), text)
    check("... a failed READ does not create the folder or anything else",
          v2.folders() == [] and not [e for e in v2.argv_log() if "create" in e["argv"]])

    v3 = Vault([std_item()], folder_exists=False)  # the standard item sits outside any folder: not visible either
    s3 = new_server(v3, Env.cdp)
    open_form(s3, H_GAMMA, "signup")
    err, text = call(s3, "fill_password", ref=ref_by(s3, "textbox", "Password", 0), purpose="create_account")
    check("a standard item OUTSIDE the folder is not found: refused, no folder created, no item created",
          err and text.startswith(f"refused: {bitwarden.NO_STANDARD}") and v3.folders() == [] and len(v3.items()) == 1, text)


def test_reset_gate():
    print("\n[13] reset only after open_reset_link opened THIS site's reset link")
    v = Vault([site_item(H_ALPHA, OLD_PW), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "reset")  # the model just navigates to a page that looks like a reset form
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "New password"), purpose="reset")
    check("reset with no open_reset_link: refused, and it says what to do", err and text.startswith("refused: a reset is only allowed after open_reset_link"), text)
    check("... nothing typed, Bitwarden never asked, the stored password and history untouched",
          empty(s, "rs_pw") and v.argv_log() == [] and v.item_named(H_ALPHA)["login"]["password"] == OLD_PW
          and not v.item_named(H_ALPHA).get("passwordHistory"), str(v.argv_log()))
    check("... no password was generated (nothing in the scrub set, no job password kept)",
          submission_audit._known_passwords() == [] and s.job_passwords == {})
    open_reset(s, H_BETA)  # a reset link for ANOTHER site
    open_form(s, H_ALPHA, "reset")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "New password"), purpose="reset")
    check("a reset link opened for another host does not allow a reset on this one",
          err and "open_reset_link" in text and empty(s, "rs_pw") and v.item_named(H_ALPHA)["login"]["password"] == OLD_PW, text)
    check("... the allowed hosts are exactly the ones the link opened", s.reset_hosts == {H_BETA}, str(s.reset_hosts))
    open_reset(s, H_ALPHA)
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "New password"), purpose="reset")
    check("after open_reset_link for this host the reset works", not err and text == "filled" and not empty(s, "rs_pw"), text)
    s2 = new_server(Vault([std_item()]), Env.cdp)
    s2.reset_hosts = set()
    open_form(s2, H_GAMMA, "signin")
    err, text = call(s2, "fill_password", ref=ref_by(s2, "textbox", "Password"), purpose="reset")
    check("purpose=reset on a plain sign-in page is refused by the same gate", err and "open_reset_link" in text, text)


def squash(pw: str) -> str:
    return re.sub(r"\s+", " ", pw).strip().replace('"', "'")


def leak_forms(pw: str) -> list[str]:
    out = {pw, squash(pw), pw[:8], pw[: min(40, len(pw))], squash(pw)[:8], squash(pw)[:40], pw[-8:]}
    return sorted(x for x in out if len(x) >= 8)


TOGGLE_CASES = {
    "dquote": 'Sntl"Quote!8xQz#kP2m',
    "dspace": "Sntl  Spaced!8xQz#kP2m",
    "long63": "Aa1!" * 15 + "Zq9",
    "plain": "Sntl-Plain!8xQz#kP2m",
}


def test_toggle_views():
    print("\n[14] a 'show password' toggle (type=text) still shows no value, its length or a prefix anywhere")
    for name, pw in TOGGLE_CASES.items():
        v = Vault([site_item(H_ALPHA, pw), std_item()])
        s = new_server(v, Env.cdp)
        open_form(s, H_ALPHA, "signin")
        err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
        check(f"[{name}] filled", not err and text == "filled" and holds(s, "si_pw", pw), text)
        err, clicked = call(s, "click", ref=ref_by(s, "button", "Show password"))
        check(f"[{name}] the site's toggle made the box type=text", js(s, "document.getElementById('si_pw').type") == "text", clicked)
        _, view = call(s, "view_page")
        _, full = call(s, "view_page", full=True)
        _, listing = call(s, "list_fields")
        for label, out in (("click reply", clicked), ("view_page", view), ("view_page(full)", full), ("list_fields", listing)):
            bad = [f for f in leak_forms(pw) if f.lower() in out.lower()]
            check(f"[{name}] {label}: no value, no prefix, no normalised form", not bad and "\u2022" not in out, out)
        line = next((l for l in view.splitlines() if 'textbox "Password"' in l), "")
        check(f"[{name}] the box's line carries no value at all (not even '[redacted]', which would show there is one)",
              bool(line) and ":" not in line.split("]", 1)[-1] and "redacted" not in line, line)
        check(f"[{name}] list_fields says [hidden]", "currently='[hidden]'" in listing, listing)
        err, text = call(s, "type_text", ref=ref_by(s, "textbox", "Password"), text="hello")
        check(f"[{name}] type_text into the toggled box is still refused (it is a password field for jobo)",
              err and "fill_password" in text and "hello" not in js(s, "document.getElementById('si_pw').value"), text)
        _, listing = call(s, "list_fields")
        mnum = re.search(r"#\s*(\d+)\s+Password\b", listing)
        err, text = call(s, "set_field", number=int(mnum.group(1)) if mnum else 1, value="hello")
        check(f"[{name}] set_field on it is refused too", err and "REFUSED" in text, text)


def test_marker_survives_toggle():
    print("\n[14b] a field jobo filled stays a password field for every tool, whatever its label or type becomes")
    v = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "neutral")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Access phrase"), purpose="sign_in")
    check("a box labelled 'Access phrase' (type=password) is filled", not err and text == "filled" and holds(s, "nt_pw", SITE_PW), text)
    call(s, "click", ref=ref_by(s, "button", "Reveal"))
    check("the site's toggle made it type=text", js(s, "document.getElementById('nt_pw').type") == "text")
    _, view = call(s, "view_page")
    line = next((l for l in view.splitlines() if "Access phrase" in l and "textbox" in l), "")
    check("view_page shows it with no value (marked by backend id, not by label or type)", bool(line) and SITE_PW not in view
          and not line.split("]", 1)[-1].strip(), line)
    err, text = call(s, "type_text", ref=ref_by(s, "textbox", "Access phrase"), text="hello")
    check("type_text into it is refused although label and type look innocent", err and "fill_password" in text
          and js(s, "document.getElementById('nt_pw').value") == SITE_PW, text)
    _, listing = call(s, "list_fields")
    m = re.search(r"#\s*(\d+)\s+Access phrase", listing)
    err, text = call(s, "set_field", number=int(m.group(1)) if m else 1, value="hello")
    check("set_field on it is refused too (jobo's marker on the element)", err and "REFUSED" in text
          and js(s, "document.getElementById('nt_pw').value") == SITE_PW, text)
    check("list_fields shows [hidden] for it", "currently='[hidden]'" in listing, listing)


def test_screenshot_masking():
    print("\n[15] screenshots never show a password's glyphs or length, even after a 'show password' toggle")
    v = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "signin")
    call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    clear = "document.getElementById('si_pw').value=''"
    put = f"document.getElementById('si_pw').value={json.dumps(SITE_PW)}"
    shot_filled = s.browser.screenshot()
    js(s, clear)
    shot_empty = s.browser.screenshot()
    check("type=password, filled: the picture equals the one of an EMPTY box (no bullets)", shot_filled == shot_empty)
    js(s, put)
    err, _ = call(s, "click", ref=ref_by(s, "button", "Show password"))
    check("after the toggle the box is type=text", js(s, "document.getElementById('si_pw').type") == "text")
    masked_text = s.browser.screenshot()
    js(s, clear)
    empty_text = s.browser.screenshot()
    check("type=text (shown by the site's toggle), filled: still equals the empty box (no glyphs)", masked_text == empty_text)
    check("... an input that had no style attribute has none again after a capture (not style=\"\")",
          js(s, "document.getElementById('si_pw').hasAttribute('style') === false"))
    # positive control: without the mask the same two pictures DO differ (so the comparison can see glyphs)
    js(s, put)
    with patch.object(s.browser, "_mask_secrets", lambda mask: None):
        loud_filled = s.browser.screenshot()
        js(s, clear)
        loud_empty = s.browser.screenshot()
    check("control: with masking switched off a filled box differs from an empty one", loud_filled != loud_empty)
    err, shot = call(s, "screenshot")
    check("the screenshot tool still returns an image", not err and shot == "[image]")
    # a password box jobo never filled (the site's own, prefilled by the page) is masked too
    js(s, "var e=document.getElementById('si_pw'); e.type='password'; e.removeAttribute('data-jobo-secret'); e.value='Prefilled-by-page-1!'")
    s.browser.secret_backends.clear()
    a = s.browser.screenshot()
    js(s, clear)
    b = s.browser.screenshot()
    check("an unmarked input type=password is masked as well", a == b)


def test_length_limit():
    print("\n[16] a field that cannot hold the whole password: refused before anything is saved or typed")
    long_pw = "Sntl-LongPassword!12345678"
    v = Vault([site_item(H_ALPHA, long_pw), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "maxlen")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("maxlength=10: refused in plain words without the number", err and text == "refused: the password does not fit this field's length limit", text)
    check("... the box is empty (no truncated prefix was left in it)", empty(s, "ml_pw"))
    v2 = Vault([std_item("Sntl-Std-LongPassword!1234")])
    s2 = new_server(v2, Env.cdp)
    open_form(s2, H_GAMMA, "maxlen")
    err, text = call(s2, "fill_password", ref=ref_by(s2, "textbox", "Password"), purpose="create_account")
    check("create_account on it: refused BEFORE the item is saved (no account item for a password that cannot be typed)",
          err and "length limit" in text and not [e for e in v2.argv_log() if "create" in e["argv"]] and len(v2.items()) == 1, text)
    v3 = Vault([site_item(H_ALPHA, OLD_PW), std_item()])
    s3 = new_server(v3, Env.cdp)
    open_reset(s3, H_ALPHA)
    open_form(s3, H_ALPHA, "maxlen")
    err, text = call(s3, "fill_password", ref=ref_by(s3, "textbox", "Password"), purpose="reset")
    check("reset on it: refused before a password is generated or saved",
          err and "length limit" in text and not [e for e in v3.argv_log() if "edit" in e["argv"]]
          and v3.item_named(H_ALPHA)["login"]["password"] == OLD_PW and empty(s3, "ml_pw"), text)


def test_focus_and_target():
    print("\n[17] the password lands in the requested element only (focus hijack, copy hijack, element replaced)")
    v = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s = new_server(v, Env.cdp)
    Env.reports.clear()
    open_form(s, H_ALPHA, "hijack")
    time.sleep(0.6)
    js(s, "document.getElementById('hj_pw').focus()")
    time.sleep(0.15)  # the page's timer moves focus a moment later
    moved_to = js(s, "document.activeElement && document.activeElement.id")
    check("control: on this page focusing the password box really moves focus into the cross-origin frame", moved_to == "hj_fr", str(moved_to))
    js(s, "document.activeElement && document.activeElement.blur()")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    time.sleep(0.6)
    check("the target holds the password", not err and text == "filled" and holds(s, "hj_pw", SITE_PW), text)
    check("the visible text box next to it is empty", empty(s, "hj_other"))
    check("the cross-origin frame's text box never received anything", Env.reports == [], str(Env.reports)[:80])

    v2 = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s2 = new_server(v2, Env.cdp)
    open_form(s2, H_ALPHA, "copy")
    err, text = call(s2, "fill_password", ref=ref_by(s2, "textbox", "Password"), purpose="sign_in")
    check("a page that copies the password into another box: refused, in plain words",
          err and text == "refused: the password ended up in another field or the field was replaced; it was cleared again", text)
    check("... the target AND the mirror were cleared again", empty(s2, "cp_pw") and empty(s2, "cp_mirror"))

    v3 = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s3 = new_server(v3, Env.cdp)
    open_form(s3, H_ALPHA, "signin")
    ref = ref_by(s3, "textbox", "Password")
    client = s3._client()
    real_find = client.find_site_login

    def swap_then_find(host, email=""):  # the page re-renders the box while Bitwarden is being asked
        js(s3, "var o=document.getElementById('si_pw'); var n=o.cloneNode(); o.replaceWith(n); n.focus();")
        return real_find(host, email)

    with patch.object(client, "find_site_login", swap_then_find):
        err, text = call(s3, "fill_password", ref=ref, purpose="sign_in")
    check("the box was replaced during the lookup: refused (the old element is gone)", err and text.startswith("refused: "), text)
    check("... and the NEW (autofocused) box is empty: nothing went to whatever has focus", empty(s3, "si_pw"))

    v4 = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s4 = new_server(v4, Env.cdp)
    open_form(s4, H_ALPHA, "signin")
    ref = ref_by(s4, "textbox", "Password")
    client = s4._client()
    real_find4 = client.find_site_login

    def navigate_then_find(host, email=""):
        s4.browser.navigate(url(H_BETA, "signin"))
        return real_find4(host, email)

    with patch.object(client, "find_site_login", navigate_then_find):
        err, text = call(s4, "fill_password", ref=ref, purpose="sign_in")
    check("the page navigated to another site during the lookup: refused, nothing typed on the new page",
          err and text.startswith("refused: ") and empty(s4, "si_pw"), text)


def test_target_contract():
    print("\n[17b] the page-side script re-checks what it was told (host, type, state) at the moment of typing")
    v = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "signin")
    ref = ref_by(s, "textbox", "Password")
    got = s.browser.type_secret(ref, SITE_PW, "somewhere-else.example.test")
    check("a field in a document of another host than the one the secret was fetched for: 'moved', nothing typed",
          got == "moved" and empty(s, "si_pw"), got)
    js(s, "document.getElementById('si_pw').type='text'")
    got = s.browser.type_secret(ref, SITE_PW, f"{H_ALPHA}")
    check("a box that stopped being a password input between the check and the typing: 'not_password', nothing typed",
          got == "not_password" and empty(s, "si_pw"), got)


def test_scrub_before_normalising():
    print("\n[18] known passwords are scrubbed from the RAW text, before quotes, spaces and cuts change it")
    from module4 import cdp_browser, form_filler
    cases = {"quote": 'Abc"def9!ghijkLMNOP', "dblspace": "Abc  def9!ghijkLMNOP", "long130": "Aa1!" * 33,
             "apostrophe": "Abc'def9!ghijkLMNOP", "backslash": "Abc\\def9!ghijkLMNOP", "maxlen-prefix": "Sntl-Prefix!9" * 4}
    for name, pw in cases.items():
        submission_audit.forget_secrets()
        submission_audit.register_secret(pw)
        nodes = [{"nodeId": "1", "role": {"value": "RootWebArea"}, "childIds": ["2"]},
                 {"nodeId": "2", "role": {"value": "textbox"}, "name": {"value": "Copy"}, "value": {"value": pw},
                  "backendDOMNodeId": 5, "properties": [], "childIds": []}]
        ax = cdp_browser.render_ax_tree(nodes, 1).text
        check(f"[{name}] an unmarked text box holding it: the view shows [redacted], no part of it",
              "[redacted]" in ax and not [f for f in leak_forms(pw) if f in ax], ax[:160])
        listed = form_filler._listed_value(pw)
        check(f"[{name}] list_fields value: scrubbed before the 40-character cut", listed == "[redacted]", listed)
        line = form_filler.FieldInfo(index=1, label="Copy", kind="text", value=listed).as_line()
        check(f"[{name}] ... and so is the printed line", not [f for f in leak_forms(pw) if f in line], line)
        nodes[1]["value"] = {"value": "x"}
        nodes[1]["name"] = {"value": "label " + pw}
        check(f"[{name}] _clean (names, links, text) scrubs first as well",
              not [f for f in leak_forms(pw) if f in cdp_browser.render_ax_tree(nodes, 1).text])
    submission_audit.forget_secrets()


def test_concurrent_workers():
    print("\n[19] two workers, same new host: lookup and save are one locked step (exactly one item)")
    v = Vault([std_item()])
    v.update(sleep_sec=0.25)
    servers = [new_server(v), new_server(v)]
    got: list[str] = []

    def work(server):
        got.append(server._password_for("create_account", H_GAMMA))

    # A client holds the cross-process lock for one operation (a lookup, a create) and lets go between them. Left
    # alone, one worker would just win every race and the test could not tell a missing outer lock from a present
    # one. A pause right AFTER each outermost release is what lets the second worker's lookup slot in between the
    # first worker's lookup and its create, exactly as two real apply workers do; with the outer lock held across
    # lookup + save there is no such gap.
    real_serialized = bitwarden.Client.serialized

    @contextlib.contextmanager
    def paced(self):
        with real_serialized(self):
            yield
        if self._lock_depth == 0:
            time.sleep(0.15)

    with patch.object(bitwarden.Client, "serialized", paced):
        threads = [threading.Thread(target=work, args=(sv,)) for sv in servers]
        for t in threads:
            t.start()
        for t in threads:
            t.join(90)
    items = [i for i in v.items() if i.get("name") == H_GAMMA]
    check("both workers got the standard password", sorted(got) == [STD_PW, STD_PW], str(len(got)))
    check("exactly ONE login item exists for the host (the second worker found the first one's)", len(items) == 1, str(len(items)))
    check("only one create reached Bitwarden", len([e for e in v.argv_log() if e["argv"][-2:] == ["create", "item"]]) == 1)
    check("no two bw processes ever overlapped", not any(e["overlap"] for e in v.argv_log()))
    v.update(sleep_sec=0.0)

    v2 = Vault([login_item(H_GAMMA, H_GAMMA, EMAIL, OLD_PW, archived=True, item_id="i-arch"), std_item()])
    s2 = new_server(v2, Env.cdp)
    open_form(s2, H_GAMMA, "signup")
    err, text = call(s2, "fill_password", ref=ref_by(s2, "textbox", "Password", 0), purpose="create_account")
    check("an ARCHIVED item for the host (bw hides it): refused with a plain reason, no duplicate created",
          err and text.startswith(f"refused: {bitwarden.ARCHIVED}") and len(v2.items()) == 2 and empty(s2, "su_pw"), text)
    check("... and recorded as a Bitwarden blocker", state_of(s2)["bitwarden_blocker"]["reason"] == bitwarden.ARCHIVED)


def test_blocker_cleared():
    print("\n[20] a Bitwarden blocker is cleared by a later successful fill")
    v = Vault([site_item(H_ALPHA), std_item()], state="locked")
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "signin")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("locked: blocker recorded", err and state_of(s)["bitwarden_blocker"] == {"reason": bitwarden.LOCKED, "host": H_ALPHA}, text)
    v.update(state="unlocked")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("after unlocking, the retry fills", not err and text == "filled" and holds(s, "si_pw", SITE_PW), text)
    check("... and the blocker is gone from the state (the driver must not turn a good run into a needs-you)",
          state_of(s)["bitwarden_blocker"] is None)


# --- round 2 of the review (PR #54): page JS is never trusted, masks confirmed, legit pages filled -----------

VICTIM_PW = "Sntl-Victim!3rW#mC6$q"
H_EVIL, H_VICTIM = "jobs.evil.example.test", "jobs.victim.example.test"


def test_spoofed_host():
    print("\n[21] a page that lies about its own host (and about every prototype a script might lean on)")
    for variant in ("A", "A2", "B", "C", "C2", "P"):
        v = Vault([site_item(H_VICTIM, VICTIM_PW, item_id="i-victim"), std_item()])
        s = new_server(v, Env.cdp)
        open_form(s, H_EVIL, "signin", query=f"spoof={variant}&lie={H_VICTIM}")
        if variant in ("A", "A2", "B"):
            claimed = js(s, "document.querySelector('input[type=password]').ownerDocument.location.hostname")
            check(f"[{variant}] control: the page's own JavaScript really does claim to be the victim", claimed == H_VICTIM, str(claimed))
        if variant == "P":
            js(s, "var e=document.getElementById('si_pw'); e.value='x'")
            check("[P] control: the page's value setter is a no-op in the page's own world, so a main-world script could not set anything",
                  empty(s, "si_pw"))
        err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
        check(f"[{variant}] the field holds the STANDARD password (the host is Chrome's: {H_EVIL}), never the victim's",
              not err and text == "filled" and holds(s, "si_pw", STD_PW) and not holds(s, "si_pw", VICTIM_PW), text)
        searched = [e["argv"] for e in v.argv_log() if "list" in e["argv"] and "items" in e["argv"]]
        check(f"[{variant}] Bitwarden was asked about the evil host only; the victim's item was never even listed",
              searched and all(H_VICTIM not in " ".join(a) for a in searched)
              and VICTIM_PW not in submission_audit._known_passwords(), str(searched)[:200])

        v2 = Vault([std_item()])
        s2 = new_server(v2, Env.cdp)
        open_form(s2, H_EVIL, "signup", query=f"spoof={variant}&lie={H_VICTIM}")
        err, text = call(s2, "fill_password", ref=ref_by(s2, "textbox", "Password", 0), purpose="create_account")
        names = [i.get("name") for i in v2.items_in_folder("jobo")]
        check(f"[{variant}] create_account creates the item for the evil host, none for the victim's",
              not err and H_EVIL in names and H_VICTIM not in names, str(names))


def test_frame_record():
    print("\n[22] the host is Chrome's frame record: a framed login has the FRAME's host; a frame that changes is caught")
    v = Vault([site_item(H_BETA, OTHER_PW, item_id="i-beta"), site_item(H_ALPHA, SITE_PW), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "framehost", query=f"framehost={H_BETA}")
    time.sleep(0.5)

    def backend_of(elem_id: str) -> int:
        """backendNodeId of the element with this id anywhere in the pierced DOM (cross-origin frames included)."""
        root = s.browser._s().call("DOM.getDocument", {"depth": -1, "pierce": True})["root"]
        stack = [root]
        while stack:
            n = stack.pop()
            attrs = n.get("attributes") or []
            if "id" in attrs and attrs[attrs.index("id") + 1] == elem_id:
                return n["backendNodeId"]
            stack += (n.get("children") or []) + ([n["contentDocument"]] if n.get("contentDocument") else [])
        raise AssertionError(elem_id)

    def framed_value() -> str:
        return s.browser._call_on(framed, "function() { return this.value; }")

    framed = backend_of("fp")
    top = backend_of("fh_fr")
    fid, furl = s.browser._frame_of(framed)
    check("Chrome's record puts the framed password box in a frame whose URL is the FRAME's (beta), not the top page's",
          bitwarden.site_host(furl) == H_BETA and bitwarden.site_host(s.browser._frame_of(top)[1]) == H_ALPHA, furl)
    s.browser.refs[9999] = {"backend": framed, "name": "Framed password", "role": "textbox"}
    s.browser.last_issued = max(s.browser.last_issued, 9999)
    info = s.browser.password_input_info("e9999")
    check("password_input_info reports host = the frame's host (never the top page's), type password", info.get("host") == H_BETA
          and info.get("type") == "password", str(info))
    check("typing for the TOP page's host into that frame's box is refused as 'moved' and nothing is typed",
          s.browser.type_secret("e9999", SITE_PW, H_ALPHA) == "moved"
          and framed_value() == "")
    check("typing for the frame's own host works (in the frame's own isolated world)",
          s.browser.type_secret("e9999", OTHER_PW, H_BETA) == "ok"
          and framed_value() == OTHER_PW)
    # the frame record changes between the check and the set
    v2 = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s2 = new_server(v2, Env.cdp)
    open_form(s2, H_ALPHA, "signin")
    ref = ref_by(s2, "textbox", "Password")
    real = s2.browser._locate
    calls = []

    def changing(backend):
        calls.append(1)
        fid, url_, closed = real(backend)
        return (fid, "http://" + H_VICTIM + ":1/", closed) if len(calls) > 1 else (fid, url_, closed)

    with patch.object(s2.browser, "_locate", changing):
        err, text = call(s2, "fill_password", ref=ref, purpose="sign_in")
    check("the frame's host differing at the moment of setting (second read) is refused: nothing typed",
          err and text == "refused: the page changed under the password field while it was being filled" and empty(s2, "si_pw")
          and len(calls) == 2, text)
    # a real navigation between lookup and set (re-read happens after the Bitwarden wait)
    v3 = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s3 = new_server(v3, Env.cdp)
    open_form(s3, H_ALPHA, "signin")
    ref = ref_by(s3, "textbox", "Password")
    client = s3._client()
    real_find = client.find_site_login

    def go_elsewhere(host, email=""):
        s3.browser.navigate(url(H_VICTIM, "signin"))
        return real_find(host, email)

    with patch.object(client, "find_site_login", go_elsewhere):
        err, text = call(s3, "fill_password", ref=ref, purpose="sign_in")
    check("the frame navigated to another host during the lookup: refused, the new page's box stays empty",
          err and text.startswith("refused: ") and empty(s3, "si_pw"), text)


TOGGLE_PW = "Sntl-Toggle!2vK#pL8@q"


def test_toggle_new_element():
    print("\n[23] a 'show password' toggle that builds a NEW element: screenshots still show nothing")
    for name, button in (("createElement", "Show (new element)"), ("outerHTML swap", "Show (outerHTML swap)"),
                         ("plain text", "Show (plain text)")):
        v = Vault([site_item(H_ALPHA, TOGGLE_PW), std_item()])
        s = new_server(v, Env.cdp)
        open_form(s, H_ALPHA, "toggle2")
        err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
        check(f"[{name}] filled", not err and text == "filled", text)
        call(s, "click", ref=ref_by(s, "button", button))
        shown = js(s, f"(document.getElementById('tg_shown') || document.getElementById('tg_pw') || {{}}).value || (document.getElementById('tg_text') || {{}}).textContent")
        check(f"[{name}] control: the page now shows the whole password in an element jobo never filled", shown == TOGGLE_PW, "")
        masked = s.browser.screenshot()
        # "no glyphs": an input is compared with the same input emptied; the plain-text span with the same text made
        # transparent by the test itself (emptying it would move the layout, which is not what is being checked)
        scrub = ("(function(){for (const id of ['tg_shown','tg_pw']) { const e = document.getElementById(id); if (e && e.tagName==='INPUT') e.value=''; }"
                 " const t = document.getElementById('tg_text'); if (t) { t.style.color='transparent'; t.style.webkitTextFillColor='transparent'; } })()")
        js(s, scrub)
        empty_shot = s.browser.screenshot()
        check(f"[{name}] the masked picture equals the picture with the shown text removed (no glyphs)", masked == empty_shot)
        js(s, f"(function(){{ const e = document.getElementById('tg_shown') || document.getElementById('tg_pw'); if (e) e.value={json.dumps(TOGGLE_PW)};"
              f" const t = document.getElementById('tg_text'); if (t) {{ t.style.color=''; t.style.webkitTextFillColor=''; }} }})()")
        with patch.object(s.browser, "_mask_secrets", lambda mask: None):
            loud = s.browser.screenshot()
            js(s, scrub)
            loud_empty = s.browser.screenshot()
        check(f"[{name}] control: unmasked, the picture does show it", loud != loud_empty)
        _, view = call(s, "view_page")
        check(f"[{name}] the text view of the new element carries no password", TOGGLE_PW not in view, view)
    # masking that cannot be confirmed: no screenshot at all
    v = Vault([site_item(H_ALPHA, TOGGLE_PW), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "toggle2")
    call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    taken = []
    real_call = s.browser._s().call

    def watching(method, params=None, timeout=None):
        if method == "Page.captureScreenshot":
            taken.append(1)
        return real_call(method, params, timeout)

    with patch.object(s.browser._s(), "call", watching):
        with patch.object(cdp_browser, "_MASK_JS", "function() { throw new Error('mask broken'); }"):
            err, text = call(s, "screenshot")
    check("the mask script fails: the screenshot tool refuses, with a plain reason", err and "screenshot refused" in text, text)
    check("... and no picture was even captured", taken == [])
    with patch.object(s.browser._s(), "call", watching):
        with patch.object(cdp_browser, "_MASK_JS", "function() { return {masked: 1, bad: 1}; }"):
            err, text = call(s, "screenshot")
    check("the mask runs but one element could not be confirmed transparent: refused, nothing captured",
          err and "screenshot refused" in text and taken == [], text)
    err, text = call(s, "screenshot")
    check("with the real mask a screenshot works again (the page is not left masked)", not err and text == "[image]", text)


def test_other_fields_rule():
    print("\n[24] 'another field changed' is refused only when another field HOLDS the password")
    v = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "strength")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("a strength meter and a CSRF field that change while the password is typed: filled", not err and text == "filled"
          and holds(s, "sm_pw", SITE_PW), text)
    check("... the meter really changed (the page did react)", js(s, "document.getElementById('sm_meter').value") == "strong")
    check("... and the other changes were logged, not refused", any("other field(s) changed" in l for l in LOGS.lines[-50:]))

    v2 = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s2 = new_server(v2, Env.cdp)
    open_form(s2, H_ALPHA, "shadowcopy")
    err, text = call(s2, "fill_password", ref=ref_by(s2, "textbox", "Password"), purpose="sign_in")
    check("a copy into a field inside an OPEN SHADOW ROOT: refused", err and "ended up in another field" in text, text)
    check("... both the target and the shadow copy were cleared again",
          empty(s2, "sc_pw") and js(s2, "document.getElementById('sc_host').shadowRoot.getElementById('sc_in').value") == "")

    v3 = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s3 = new_server(v3, Env.cdp)
    open_form(s3, H_ALPHA, "latecopy")
    err, text = call(s3, "fill_password", ref=ref_by(s3, "textbox", "Password"), purpose="sign_in")
    check("a copy made 120 ms LATER is caught too: refused", err and "ended up in another field" in text, text)
    time.sleep(0.4)
    check("... target and mirror cleared (and nothing re-copied after the clear)", empty(s3, "lc_pw") and empty(s3, "lc_mirror"))

    v4 = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s4 = new_server(v4, Env.cdp)
    open_form(s4, H_ALPHA, "hiddenmirror")
    err, text = call(s4, "fill_password", ref=ref_by(s4, "textbox", "Password"), purpose="sign_in")
    check("a hidden copy in the SAME form: filled", not err and text == "filled"
          and holds(s4, "hm_pw", SITE_PW) and holds(s4, "hm_mirror", SITE_PW), text)
    _, page = call(s4, "view_page", full=True)
    check("... and the page view does not show it", SITE_PW not in page)
    for form, pw, mirror, what in (("hiddenother", "ho_pw", "ho_mirror", "in another form"),
                                   ("hiddenaway", "ha_pw", "ha_mirror", "in a form that posts to another site")):
        s5 = new_server(Vault([site_item(H_ALPHA, SITE_PW), std_item()]), Env.cdp)
        open_form(s5, H_ALPHA, form)
        err, text = call(s5, "fill_password", ref=ref_by(s5, "textbox", "Password"), purpose="sign_in")
        check(f"a hidden copy {what}: still refused and cleared",
              err and "ended up in another field" in text and empty(s5, pw) and empty(s5, mirror), text)


def test_mask_restores_only_its_own():
    print("\n[25] un-masking removes only the properties jobo set")
    v = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "styles")
    css_before = js(s, "document.getElementById('st_some').style.cssText")
    s.browser.screenshot()
    check("an input with no style attribute has none after a screenshot", js(s, "document.getElementById('st_none').hasAttribute('style') === false"))
    check("an input with its own style attribute gets exactly that string back",
          js(s, "document.getElementById('st_some').style.cssText") == css_before and "color: red !important" in css_before,
          str(js(s, "document.getElementById('st_some').getAttribute('style')")))
    check("computed colour is the page's again (red), not transparent",
          js(s, "getComputedStyle(document.getElementById('st_some')).color") == "rgb(255, 0, 0)")
    js(s, "document.getElementById('st_none').style.width='200px'")
    s.browser.screenshot()
    s.browser.screenshot()
    check("a style the page added between captures survives, and two captures in a row change nothing more",
          js(s, "document.getElementById('st_none').getAttribute('style')") == "width: 200px;",
          str(js(s, "document.getElementById('st_none').getAttribute('style')")))


def test_archived_and_folder_ambiguity():
    print("\n[26] an archived site item never falls back to the standard password; two folders named jobo stop the job")
    v = Vault([login_item(H_ALPHA, H_ALPHA, EMAIL, OLD_PW, archived=True, item_id="i-arch"), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "signin")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("sign_in: the site's item is archived (bw hides it): refused with that reason, NOT the standard password",
          err and text.startswith(f"refused: {bitwarden.ARCHIVED}") and empty(s, "si_pw"), text)
    check("... a blocker is recorded for the needs-you list",
          state_of(s)["bitwarden_blocker"] == {"reason": bitwarden.ARCHIVED, "host": H_ALPHA})
    open_form(s, H_GAMMA, "signin")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("control: another host without any item still gets the standard password", not err and holds(s, "si_pw", STD_PW), text)

    two = [jobo_folder(), {"object": "folder", "id": "folder-jobo-2", "name": "jobo"}]
    v2 = Vault([site_item(H_ALPHA), std_item()], folders=two)
    s2 = new_server(v2, Env.cdp)
    open_form(s2, H_ALPHA, "signin")
    err, text = call(s2, "fill_password", ref=ref_by(s2, "textbox", "Password"), purpose="sign_in")
    check("two folders both named jobo: refused with a plain reason, nothing typed",
          err and text.startswith(f"refused: {bitwarden.FOLDER_AMBIGUOUS}") and empty(s2, "si_pw"), text)
    check("... recorded as a blocker (the job goes on the needs-you list with advice about the folders)",
          state_of(s2)["bitwarden_blocker"]["reason"] == bitwarden.FOLDER_AMBIGUOUS)
    open_form(s2, H_GAMMA, "signup")
    err, text = call(s2, "fill_password", ref=ref_by(s2, "textbox", "Password", 0), purpose="create_account")
    check("create_account with two jobo folders: refused, and no item and no third folder was created",
          err and "folders" in text and len(v2.items()) == 2 and len(v2.folders()) == 2, text)


# --- round 3 of the review (PR #54): closed shadow roots, frames without a web address, mask scope ---------

ABOUT_ITEM_NAMES = ("about", "about:blank", "about:srcdoc")


def test_closed_shadow_root():
    print("\n[27] a password box inside a CLOSED shadow root is refused before any Bitwarden access")
    v = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "closedshadow")
    _, view = call(s, "view_page")
    check("control: the closed root's password box IS in the view (the model can ask for it)", 'textbox "Password"' in view, view[:300])
    n0 = len(v.argv_log())
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("sign_in: refused with a plain reason", err and text == "refused: that password field is inside a closed shadow root, which jobo cannot check or hide", text)
    check("... before any Bitwarden access (not even a status call)", len(v.argv_log()) == n0 and v.argv_log() == [], str(v.argv_log()))
    check("... nothing typed into the box, nor into the mirror inside the closed root",
          js(s, "window.__cs.getElementById('cs_pw').value") == "" and js(s, "window.__cs.getElementById('cs_mirror').value") == "")
    check("... and nothing was registered as handled", submission_audit._known_passwords() == [])
    v2 = Vault([std_item()])
    s2 = new_server(v2, Env.cdp)
    open_form(s2, H_GAMMA, "closedshadow")
    err, text = call(s2, "fill_password", ref=ref_by(s2, "textbox", "Password"), purpose="create_account")
    check("create_account: refused, and no item and no folder content was created", err and "closed shadow root" in text
          and len(v2.items()) == 1 and v2.argv_log() == [], text)
    ref = ref_by(s2, "textbox", "Password")
    got = s2.browser.type_secret(ref, SITE_PW, H_GAMMA)
    check("the page-side type_secret re-checks it too (a box moved into a closed root after the first check): 'closed_shadow', nothing typed",
          got == "closed_shadow" and js(s2, "window.__cs.getElementById('cs_pw').value") == "", got)
    # an OPEN root is still fine (the copy check can see inside it)
    v3 = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s3 = new_server(v3, Env.cdp)
    open_form(s3, H_ALPHA, "shadowcopy")
    err, text = call(s3, "fill_password", ref=ref_by(s3, "textbox", "Password"), purpose="sign_in")
    check("control: an open root is not refused for being a shadow root (its copy is what is refused)", "closed shadow" not in text, text)


def test_frames_without_web_address():
    print("\n[28] frames without an http(s) address have no host: refused before any vault lookup or create")
    for u in ("about:blank", "about:srcdoc", "data:text/html,x", "blob:https://x.example.test/1", "javascript:void(0)"):
        check(f"site_host({u!r}) is empty (never 'about' or 'data')", bitwarden.site_host(u) == "" and cdp_browser.web_host(u) == "", u)
    check("control: a web address still has a host", cdp_browser.web_host("https://WWW.Jobs.Example.test:8443/x") == "jobs.example.test")
    check("only http(s) counts as a site: an ftp:// or ws:// frame has a host for bw's matching but none for jobo",
          bitwarden.site_host("ftp://files.example.test/x") == "files.example.test" and cdp_browser.web_host("ftp://files.example.test/x") == ""
          and cdp_browser.web_host("ws://files.example.test/x") == "")
    v = Vault([std_item()])
    s = new_server(v, Env.cdp)
    s.browser.navigate("about:blank")  # (the open_url tool only opens http(s) URLs)
    check("control: the page is really about:blank", js(s, "location.href") == "about:blank")
    js(s, "document.body.innerHTML = '<label for=ab>Password</label><input id=ab type=password>'")
    n0 = len(v.items())
    for purpose in ("sign_in", "create_account"):
        err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose=purpose)
        check(f"[about:blank page] {purpose}: refused, 'cannot tell which site'", err and text == "refused: cannot tell which site this password field belongs to", text)
    check("... no Bitwarden call at all, no item named 'about', the box is empty",
          v.argv_log() == [] and len(v.items()) == n0 and not any(i.get("name") in ABOUT_ITEM_NAMES for i in v.items())
          and empty(s, "ab"))
    # the reviewer's case: the element sits in an about:blank / srcdoc iframe
    vault2 = Vault([std_item()])
    s2 = new_server(vault2, Env.cdp)
    open_form(s2, H_ALPHA, "signin")
    js(s2, "var f=document.createElement('iframe'); f.id='sd'; f.srcdoc='<input id=sdp type=password>'; document.body.appendChild(f)")
    time.sleep(0.4)
    root = s2.browser._s().call("DOM.getDocument", {"depth": -1, "pierce": True})["root"]
    stack, found = [root], None
    while stack:
        n = stack.pop()
        attrs = n.get("attributes") or []
        if "id" in attrs and attrs[attrs.index("id") + 1] == "sdp":
            found = n["backendNodeId"]
        stack += (n.get("children") or []) + ([n["contentDocument"]] if n.get("contentDocument") else [])
    check("control: the srcdoc frame's password box is found in Chrome's DOM tree", found is not None)
    if found:
        s2.browser.refs[9998] = {"backend": found, "name": "Password", "role": "textbox"}
        s2.browser.last_issued = max(s2.browser.last_issued, 9998)
        info = s2.browser.password_input_info("e9998")
        check("its host is '' (srcdoc), although its parent page has one", info.get("host") == "", str(info))
        check("type_secret says 'moved' for any host (nothing to match), nothing typed",
              s2.browser.type_secret("e9998", SITE_PW, H_ALPHA) == "moved"
              and s2.browser._call_on(found, "function() { return this.value; }") == "")
        err, text = call(s2, "fill_password", ref="e9998", purpose="create_account")
        check("create_account through the tool: refused, and NO item (the old code saved one named 'about')",
              err and text.startswith("refused: ") and len(vault2.items()) == 1 and vault2.argv_log() == [], text)


def test_mask_scope():
    print("\n[29] the screenshot mask knows only passwords typed on THIS page's host (no oracle for a hostile page)")
    v = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "signin")
    err, text = call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    check("host A: the site's password was typed there", not err and text == "filled" and s.browser.secrets_by_host == {H_ALPHA: {SITE_PW}},
          str(sorted(s.browser.secrets_by_host)))
    watch = ("(function(){ window.__muts = 0; new MutationObserver(function(r){ window.__muts += r.length; })"
             ".observe(document.getElementById('sh_text'), {attributes: true}); })()")
    # page on host B shows the host-A password as plain text
    open_form(s, H_BETA, "shows")
    js(s, f"document.getElementById('sh_text').textContent = {json.dumps(SITE_PW)}")
    js(s, watch)
    shot_text = s.browser.screenshot()
    time.sleep(0.1)
    check("host B: a span showing the host-A password gets NO style change at all (the mask cannot be used as an oracle)",
          js(s, "window.__muts") == 0, str(js(s, "window.__muts")))
    js(s, "document.getElementById('sh_text').textContent = 'placeholder'")
    shot_other = s.browser.screenshot()
    check("... and the picture really does show it (documented: a password shown as text on another host's page was never typed there)",
          shot_text != shot_other)
    js(s, f"document.getElementById('sh_text').textContent = {json.dumps(STD_PW)}")
    js(s, watch)
    s.browser.screenshot()
    check("host B: the standard password as text is not touched either", js(s, "window.__muts") == 0)
    # control: the same span on host A IS masked (mutations seen), so the observer can see a mask
    open_form(s, H_ALPHA, "shows")
    js(s, f"document.getElementById('sh_text').textContent = {json.dumps(SITE_PW)}")
    js(s, watch)
    s.browser.screenshot()
    time.sleep(0.1)
    check("control: on host A the same text IS masked (the observer sees the style written and restored)", js(s, "window.__muts") >= 1,
          str(js(s, "window.__muts")))
    # the filled element itself is still masked by node id on any page of its host (unchanged)
    open_form(s, H_ALPHA, "signin")
    call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    a = s.browser.screenshot()
    js(s, "document.getElementById('si_pw').value=''")
    b = s.browser.screenshot()
    check("a filled password box is still masked (screenshot equals the empty box)", a == b)


def test_mask_props():
    print("\n[30] the mask also closes text-stroke and background-clip:text")
    v = Vault([site_item(H_ALPHA, SITE_PW), std_item()])
    s = new_server(v, Env.cdp)
    open_form(s, H_ALPHA, "stroke")
    call(s, "fill_password", ref=ref_by(s, "textbox", "Password"), purpose="sign_in")
    seen: dict = {}
    real_call = s.browser._s().call

    def watching(method, params=None, timeout=None):
        if method == "Page.captureScreenshot":
            seen.update(js(s, "(function(){var c=getComputedStyle(document.getElementById('sk_pw'));"
                              "return {stroke:c.webkitTextStrokeWidth, clip:c.webkitBackgroundClip, fill:c.webkitTextFillColor}})()"))
        return real_call(method, params, timeout)

    with patch.object(s.browser._s(), "call", watching):
        s.browser.screenshot()
    check("at capture time: no text stroke, background-clip is not text, fill is transparent",
          seen.get("stroke") == "0px" and seen.get("clip") == "border-box" and seen.get("fill") == "rgba(0, 0, 0, 0)", str(seen))
    after = js(s, "(function(){var c=getComputedStyle(document.getElementById('sk_pw'));return {stroke:c.webkitTextStrokeWidth, clip:c.webkitBackgroundClip}})()")
    check("afterwards the page's own stroke and clip are back", after.get("stroke") == "2px" and after.get("clip") == "text", str(after))


def main() -> int:
    test_tool_surface()
    test_account_guard_and_audit()
    test_scrub_before_normalising()
    global SKIP
    SKIP = 0
    try:
        if not start_browser():
            SKIP = 1
            print("\n[3-11] SKIPPED: no Chrome/Chromium found (set JOBO_CHROME_BIN)")
        else:
            for fn in (test_refusals, test_sign_in, test_create_account, test_reset, test_unavailable, test_reset_link,
                       test_views_never_show_passwords, test_sentinel_leak, test_registry_invariants, test_folder_scope,
                       test_reset_gate, test_toggle_views, test_marker_survives_toggle, test_screenshot_masking, test_length_limit, test_focus_and_target, test_target_contract,
                       test_blocker_cleared, test_spoofed_host, test_frame_record, test_toggle_new_element,
                       test_other_fields_rule, test_mask_restores_only_its_own, test_archived_and_folder_ambiguity,
                       test_closed_shadow_root, test_frames_without_web_address, test_mask_scope, test_mask_props):
                fn()
            test_concurrent_workers()
    finally:
        stop_browser()
        agent_driver._JOB = agent_driver._JobContext()
        bw_test_support.cleanup()
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{PASS}/{PASS + FAIL} passed" + (f", {FAIL} FAILED" if FAIL else "") + (", browser groups skipped" if SKIP else ""))
    return 1 if FAIL else 0


SKIP = 0

if __name__ == "__main__":
    raise SystemExit(main())
