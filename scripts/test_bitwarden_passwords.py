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
then EVERY artifact (replies, state file, call log, result file, logging, stub argv, screenshots, page
views, the tool server's working dir) is grepped for them in all their encodings.

Run: uv run python scripts/test_bitwarden_passwords.py   (JOBO_CHROME_BIN picks the browser)
"""
from __future__ import annotations

import base64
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
    agent_driver, bitwarden, browser_session, needs_you, opencode_driver, password_reset, submission_audit,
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


class Env:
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
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(PROBE.encode())

    Env.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
    Env.port = Env.http.server_port
    threading.Thread(target=Env.http.serve_forever, daemon=True).start()
    profile = TMP / "profile"
    Env.chrome = subprocess.Popen(
        [binary, "--headless=new", "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
         f"--user-data-dir={profile}", "--no-first-run", "--window-size=1000,720",
         "--host-resolver-rules=MAP *.example.test 127.0.0.1", "about:blank"],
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


def url(host: str, form: str, extra: str = "") -> str:
    return f"http://{host}:{Env.port}/{extra}?form={form}"


def open_form(s, host: str, form: str):
    err, text = call(s, "open_url", url=url(host, form))
    assert not err, text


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

    def spy(ref, text):
        seen.append(v.item_named(H_GAMMA))  # what the vault held at the moment of typing
        return real(ref, text)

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
          err and text.startswith("refused: no standard job-site password item in Bitwarden") and empty(s3, "su_pw")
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
    open_form(s, H_ALPHA, "reset")
    seen: list[str] = []
    real = s.browser.type_secret

    def spy(ref, text):
        item = v.item_named(H_ALPHA)
        seen.append("saved" if item and item["login"]["password"] == text else "NOT saved")
        return real(ref, text)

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
    open_form(s2, H_ALPHA, "reset")
    call(s2, "fill_password", ref=ref_by(s2, "textbox", "New password"), purpose="reset")
    check("another job generates a different password", value_of(s2, "rs_pw") != new)

    # no site item yet: one is created with the new password
    v3 = Vault([std_item()])
    s3 = new_server(v3, Env.cdp)
    open_form(s3, H_GAMMA, "reset")
    err, text = call(s3, "fill_password", ref=ref_by(s3, "textbox", "New password"), purpose="reset")
    it = v3.item_named(H_GAMMA)
    check("no site item: reset creates one holding the generated password",
          not err and it is not None and holds(s3, "rs_pw", it["login"]["password"]) and it["login"]["username"] == EMAIL, text)
    check("... its note says it was created during a reset", "password reset" in it["notes"])

    # saving fails: nothing typed, and the next attempt tries again
    v4 = Vault([site_item(H_ALPHA, OLD_PW), std_item()])
    v4.update(fail_commands=["edit"])
    s4 = new_server(v4, Env.cdp)
    open_form(s4, H_ALPHA, "reset")
    err, text = call(s4, "fill_password", ref=ref_by(s4, "textbox", "New password"), purpose="reset")
    check("saving fails: refused, nothing typed, the vault still holds the old password",
          err and text.startswith("refused: Bitwarden could not save the password") and empty(s4, "rs_pw")
          and v4.item_named(H_ALPHA)["login"]["password"] == OLD_PW, text)
    check("... no pending password was kept", s4.pending_reset == {})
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


def main() -> int:
    test_tool_surface()
    test_account_guard_and_audit()
    global SKIP
    SKIP = 0
    try:
        if not start_browser():
            SKIP = 1
            print("\n[3-11] SKIPPED: no Chrome/Chromium found (set JOBO_CHROME_BIN)")
        else:
            for fn in (test_refusals, test_sign_in, test_create_account, test_reset, test_unavailable, test_reset_link,
                       test_views_never_show_passwords, test_sentinel_leak, test_registry_invariants):
                fn()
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
