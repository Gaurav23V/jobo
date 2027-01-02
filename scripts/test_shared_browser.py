#!/usr/bin/env python3
"""One Chromium for every worker (module4/shared_browser.py), on local pages in throwaway browsers.

  [1] Whose browser is it: a stranger on jobo's port is never used (2027-01-02: another program's
      test browser answered on 9333, and 14 LinkedIn jobs were skipped as "signed out").
  [2] Three workers at once in one browser: each sees, fills and submits only its own pages.
  [3] Tidying up: a worker closes its own tabs, never the browser or anyone else's tab.
  [4] The browser dies mid-job: a worker carries on with the one started again.
  [5] LinkedIn signed out: jobo signs in with the saved login, once.
  [6] Signing in with any login of the vault; the jobfound queue; what the agent is told.

Run: bash scripts/run_regression_tests.sh test_shared_browser
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
os.environ["JOBO_PERSONAL_DIR"] = "personal.example"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

TMP = Path(tempfile.mkdtemp(prefix="jobo_shared_browser_"))
os.environ["JOBO_BROWSER_STATE_DIR"] = str(TMP / "state")
os.environ["JOBO_BROWSER_PROFILE"] = str(TMP / "never-used")  # nothing here may reach the real profile

import bw_test_support  # noqa: E402,F401
import testbrowser  # noqa: E402
from module4 import (  # noqa: E402
    apply_queue, bitwarden, browser_session, cdp_browser, clicker, form_filler, linkedin_session, linkedin_signin,
    prompts_tools, shared_browser, tool_server)
from module4.guards import account_guard  # noqa: E402

PASS = FAIL = 0


def check(label: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    PASS, FAIL = PASS + bool(cond), FAIL + (not cond)
    print(f"  {'ok  ' if cond else 'FAIL'} {label} {'' if cond else extra}", flush=True)


class Site(BaseHTTPRequestHandler):
    """/<name> is a listing whose Apply link opens /<name>-form in a new tab."""
    signed_in = False

    def log_message(self, *args):
        pass

    def do_GET(self):
        name = self.path.strip("/").split("?")[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        if name == "login":
            html = ('<title>Sign in</title><form onsubmit="go();return false"><label>Email<input id=u></label>'
                    '<label>Password<input id=p type=password></label><button>Sign in</button></form><script>'
                    "function go(){fetch('/try?u='+u.value+'&p='+p.value).then(r=>r.text()).then(t=>location.href=t)}</script>")
        elif name == "try":
            ok = self.path.endswith("u=alex.example@example.com&p=Linked-Pw-1")
            Site.signed_in = ok
            html = "/feed" if ok else "/checkpoint"
        elif name.endswith("-form"):
            html = (f'<title>{name}</title><h1>{name}</h1><form onsubmit="return false"><label>City<input id=c></label>'
                    "<label>Level<select><option>Pick<option>Junior</select></label>"
                    '<button onclick="requestAnimationFrame(()=>requestAnimationFrame(()=>{document.querySelector(\'h1\')'
                    f".textContent='Application submitted for {name} from '+c.value}}))\">Submit application</button></form>")
        else:
            html = (f'<title>{name}</title><a href="/{name}-form" target=_blank rel=noopener>Apply</a>'
                    f"<button onclick=\"window.open('/{name}-form')\">Popup</button>")
        self.wfile.write(html.encode())


SERVER = ThreadingHTTPServer(("127.0.0.1", 0), Site)
threading.Thread(target=SERVER.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{SERVER.server_port}"
STARTED: list[subprocess.Popen] = []


def launch(profile: Path, port: int) -> None:
    STARTED.append(subprocess.Popen(
        [testbrowser.chromium_bin(), "--headless=new", "--no-sandbox", "--remote-debugging-address=127.0.0.1", f"--remote-debugging-port={port}",
         f"--user-data-dir={profile}", "--no-first-run", "--password-store=basic", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))


def pages(url: str) -> list[dict]:
    with urllib.request.urlopen(url + "/json/list", timeout=5) as r:
        return [t for t in json.loads(r.read()) if t["type"] == "page"]


def test_identity() -> Path:
    print("\n[1] only jobo's own browser counts")
    uses = shared_browser.uses_profile
    check("the profile on the command line decides", uses("chromium --user-data-dir=/a/b --x", Path("/a/b")))
    check("a longer path is another profile", not uses("chromium --user-data-dir=/a/b-2 --x", Path("/a/b")))
    check("no answer and no command line are not ours", not uses(None, Path("/a")) and not uses("", Path("/a")))

    port = shared_browser._free_port()
    os.environ["JOBO_BROWSER_CDP_PORT"] = str(port)
    launch(TMP / "stranger", port)
    for _ in range(60):
        if shared_browser.command_line(port):
            break
        time.sleep(0.25)
    mine = TMP / "profile"
    check("a stranger's browser on the port is not found as ours", shared_browser.find(mine) is None)
    starts = []
    def start(p):
        starts.append(p)
        launch(mine, p)
    urls: list[str] = []
    workers = [threading.Thread(target=lambda: urls.append(shared_browser.ensure(mine, start))) for _ in range(3)]
    [w.start() for w in workers]
    [w.join(60) for w in workers]
    check("three workers starting together start ONE browser, on a free port",
          len(starts) == 1 and starts[0] != port and len(set(urls)) == 1, f"{starts} {urls}")
    check("the next worker finds it again", shared_browser.find(mine) == urls[0])
    check("the stranger's browser was left alone", len(pages(f"http://127.0.0.1:{port}")) == 1)
    os.environ["JOBO_BROWSER_LAUNCH_CMD"] = "true"
    try:
        shared_browser.ensure(TMP / "other", start)
        said = ""
    except shared_browser.BrowserError as e:
        said = str(e)
    finally:
        os.environ.pop("JOBO_BROWSER_LAUNCH_CMD")
    check("the message names the real problem, not a sign-out", "another program is using port" in said, said)
    return mine


def worker(view, name: str, how: str, out: dict) -> None:
    said = []
    try:
        b = cdp_browser.Browser(view.url)
        b.navigate(f"{BASE}/{name}")
        ref = next(f"e{n}" for n, r in b.snapshot().refs.items() if r["name"] == how)
        b.click(ref)
        for _ in range(20):
            if f"{name}-form" in b.snapshot().text:
                break
            time.sleep(0.2)
        said.append(f"{name}-form" in b.snapshot().text)
        form_filler.list_fields(view.url)
        said.append(form_filler.set_field(view.url, "", f"City of {name}", index=1).ok)
        said.append(len(b.screenshot()) > 500)
        clicker.click(view.url, "Submit application")
        text = ""
        for _ in range(20):
            text = b.snapshot(full=True).text
            if "Application submitted" in text:
                break
            time.sleep(0.2)
        said.append(f"Application submitted for {name}-form from City of {name}" in text)
        said.append(len(view.tabs()) == 2)
    except Exception as e:
        said.append(repr(e)[:200])
    out[name] = said


def test_isolation(real: str):
    print("\n[2] three workers in one browser")
    outsider = json.loads(urllib.request.urlopen(urllib.request.Request(f"{real}/json/new?{BASE}/outsider", method="PUT")).read())["id"]
    views = [shared_browser.View(real) for _ in range(3)]
    for v in views:
        v.open()
    out: dict = {}
    # set_field and the clicker keep per-process state, so here the pages take turns on those and
    # overlap on everything else; in a run every worker is its own process.
    threads = [threading.Thread(target=worker, args=(v, n, how, out))
               for v, n, how in zip(views, ("red", "green", "blue"), ("Apply", "Popup", "Apply"))]
    for t in threads:
        t.start()
        t.join(0.4)
    [t.join(90) for t in threads]
    for name in ("red", "green", "blue"):
        check(f"{name}: new tab followed, field set, screenshot, own form submitted, sees 2 tabs", out.get(name) == [True] * 5, str(out.get(name)))
    check("nobody sees the tab of another program", all(outsider not in {t["id"] for t in v.tabs()} for v in views))
    other = views[1].tabs()[0]["id"]
    status = 0
    try:
        urllib.request.urlopen(f"{views[0].url}/json/close/{other}", timeout=5)
    except urllib.error.HTTPError as e:
        status = e.code
    check("a worker cannot close another worker's tab", status == 404 and other in {t["id"] for t in views[1].tabs()}, str(status))
    return views, outsider


def test_tidy(real: str, views, outsider: str) -> None:
    print("\n[3] tidying up")
    keep = {t["id"] for t in views[1].tabs()}
    views[0].close()
    left = {t["id"] for t in pages(real)}
    check("closing one worker leaves the others' tabs and the outsider's", keep <= left and outsider in left)
    gone = views[2].tabs()
    (shared_browser.state_dir() / "tabs-999999999.json").write_text(json.dumps([t["id"] for t in gone]))
    with patch.object(shared_browser, "_pid_alive", side_effect=lambda pid: pid != 999999999):
        n = shared_browser.close_leftovers(real)
    time.sleep(0.5)
    left = {t["id"] for t in pages(real)}
    check("tabs of a worker that died are closed by the next run", n == 2 and not {t["id"] for t in gone} & left and keep <= left, str(n))
    with patch.object(browser_session, "_VIEW", None):
        before = len(pages(real))
        browser_session.close_extra_tabs()
        check("without a view nothing is closed", len(pages(real)) == before)
    for t in pages(real):
        if t["id"] not in keep:
            urllib.request.urlopen(f"{real}/json/close/{t['id']}", timeout=5)
    time.sleep(0.5)
    views[1].close()
    time.sleep(0.5)
    check("the last worker leaves the browser running", shared_browser.command_line(int(real.rsplit(":", 1)[1])) is not None)


def test_restart(profile: Path) -> None:
    print("\n[4] the browser dies and is started again")
    def start_for_test(profile_dir, port, *, quiet=True):
        launch(profile_dir, port)
    with patch.object(browser_session, "_launch", start_for_test), patch.object(browser_session, "_VIEW", None), \
         patch.dict(os.environ, {"JOBO_BROWSER_PROFILE": str(profile)}):
        url = browser_session.ensure_browser_running(profile)
        b = cdp_browser.Browser(url)
        b.navigate(f"{BASE}/before")
        STARTED[-1].terminate()
        STARTED[-1].wait(20)
        noticed = form_filler._ensure_browser(url)
        check("it is noticed", noticed == (True, "browser was restarted"), str(noticed))
        check("the worker's address stayed the same and works", cdp_browser.Browser(url).pages() is not None)
        b2 = cdp_browser.Browser(url)
        b2.navigate(f"{BASE}/after")
        check("a page opens in the new browser", "after" in b2.current_page()["url"], b2.current_page()["url"])
        check("between jobs the same address is healthy", browser_session.ensure_healthy(profile) == url)
        browser_session.release()


def test_linkedin_sign_in(real: str) -> None:
    print("\n[5] LinkedIn signed out")
    view = shared_browser.View(real)
    view.open()
    login = bitwarden.Login("1", "LinkedIn", "alex.example@example.com", "Linked-Pw-1", ("127.0.0.1",))

    class Vault:
        def find_site_login(self, host, email):
            return login

    def cookies(url, **kw):
        return [{"name": "li_at", "session": True}] if Site.signed_in else []
    auth = lambda url: "/login" in url or "/checkpoint" in url  # noqa: E731
    with patch.object(linkedin_signin, "HOST", "127.0.0.1"), patch.object(linkedin_signin, "LOGIN_URL", BASE + "/login"), \
         patch.object(linkedin_signin, "WAIT_SEC", 8.0), patch.object(bitwarden, "Client", Vault), \
         patch.object(linkedin_session, "linkedin_cookie_names", cookies), \
         patch.object(linkedin_session, "is_linkedin_auth_url", auth):
        state = linkedin_signin._run(view.url)
        check("the saved login signs in", state.signed_in, state.reason)
        Site.signed_in = False
        login = bitwarden.Login("1", "LinkedIn", "alex.example@example.com", "wrong", ("127.0.0.1",))
        state = linkedin_signin._run(view.url)
        check("a security check is left to the user", state.signed_out and "security check" in state.reason, state.reason)
    out = linkedin_session.SessionState("signed_out", "no li_at cookie")
    calls = []
    def helper(*a, **kw):
        calls.append(a)
        return subprocess.CompletedProcess(a, 0, '{"state": "signed_out", "reason": "asks for a security check"}\n', "")
    with patch.object(linkedin_signin.subprocess, "run", helper):
        check("off unless the owner opened the vault", linkedin_signin.sign_in(view.url, out) is out and not calls)
        with patch.dict(os.environ, {"JOBO_BW_SCOPE": "vault"}):
            first, second = linkedin_signin.sign_in(view.url, out), linkedin_signin.sign_in(view.url, out)
        check("after a failed try it is not tried again at once",
              len(calls) == 1 and first.signed_out and "not tried again" in second.reason, f"{len(calls)} {second.reason}")
    view.close()


def item(i, name, user, pw, *uris, folder=None, revised="2026-01-01", totp=None):
    return {"id": i, "type": 1, "name": name, "folderId": folder, "revisionDate": revised,
            "login": {"username": user, "password": pw, "totp": totp, "uris": [{"uri": u} for u in uris]}}


def test_vault_queue_and_rules() -> None:
    print("\n[6] any login of the vault, jobfound's queue, and the agent's rules")
    me = "alex.example@example.com"
    vault = [item("1", "Google", me, "old", "https://google.com", revised="2025-01-01"),
             item("2", "Google", me, "new", "https://accounts.google.com/signin", revised="2026-06-01"),
             item("3", "Google work", "work@example.com", "x", "https://google.com"),
             item("4", "Acme jobs", me, "acme", "https://acme.wd1.myworkdayjobs.com"),
             item("5", "Shop", "alex99", "shop", "https://www.shop.example")]

    def client(scope):
        c = bitwarden.Client({"JOBO_BW_SCOPE": scope})
        c.require_unlocked = lambda: "k"
        c._sync_once = lambda key: None
        c.folder_id = lambda create=False: "f-jobo"
        c._json = lambda args, **kw: [i for i in vault if args[3] in json.dumps(i)]
        return c
    everywhere, folder = client("vault"), client("")
    check("the folder stays the limit unless the owner opens the vault", folder.find_site_login("shop.example", me) is None)
    got = everywhere.find_site_login("shop.example", me)
    check("with the vault open a personal login is found", got is not None and got.username == "alex99")
    check("the candidate's own account wins, newest password first", everywhere.find_site_login("accounts.google.com", me).password == "new")
    check("a login for a neighbour page of the same site counts", everywhere.find_site_login("login.shop.example", me) is not None)
    check("another employer on the same hiring platform does not",
          everywhere.find_site_login("other.wd5.myworkdayjobs.com", me) is None)

    q = apply_queue.ApplyQueue("t", TMP / "q.sqlite")
    q.create_run([(1, "Acme"), (2, "Globex"), (3, "Acme")])
    for w in ("f1", "f2", "f3"):
        q.register_worker(w, "form", None, 1)
    for i in (1, 2, 3):
        q.set_route(i, apply_queue.ROUTE_FORM, f"https://jobfound.org/job/{i}")
    got = [q.claim_route(w, apply_queue.ROUTE_FORM) for w in ("f1", "f2", "f3")]
    check("jobfound jobs run side by side, but never two at one employer",
          [c.job_id if c else None for c in got] == [1, 2, None], str(got))

    google = "https://accounts.google.com/v3/signin/identifier"
    account_guard.allow_google_sign_in(False)
    check("Google's sign-in page is refused by default", account_guard.check_tool_call("browser_navigate", {"url": google}) is not None)
    def names(env):
        return {t["name"] for t in tool_server.ToolServer({"JOBO_TOOL_JOB_ID": "1", **env}).tools.values()}
    plain = names({})
    opened = names({"JOBO_BW_SCOPE": "vault", "JOBO_PASSKEY_CMD": "helper use"})
    check("the 2FA and passkey tools come with the open vault only", opened - plain == {"get_2fa_code", "use_passkey"}, str(opened ^ plain))
    check("and so does signing in to Google", account_guard.check_tool_call("browser_navigate", {"url": google}) is None)
    for bad in ("https://accounts.google.com/Logout", "https://accounts.google.com/signin/v2/recovery/identifier",
                "https://www.linkedin.com/login", "https://www.linkedin.com/m/logout/"):
        check(f"still refused: {bad}", account_guard.check_tool_call("browser_navigate", {"url": bad}) is not None)
    check("clearing cookies is still refused", account_guard.check_tool_call("browser_cdp", {"method": "Storage.clearCookies"}) is not None)
    account_guard.allow_google_sign_in(False)
    closed = prompts_tools.system_prompt()
    with patch.dict(os.environ, {"JOBO_BW_SCOPE": "vault"}):
        open_ = prompts_tools.system_prompt()
    check("the agent's instructions match", "OAuth-only walls are an immediate stop" in closed and "get_2fa_code" not in closed
          and "Continue with Google" in open_ and "get_2fa_code" in open_ and "OAuth-only walls" not in open_)


def main() -> int:
    try:
        profile = test_identity()
        real = shared_browser.find(profile)
        views, outsider = test_isolation(real)
        test_tidy(real, views, outsider)
        test_linkedin_sign_in(real)
        test_restart(profile)
        test_vault_queue_and_rules()
    finally:
        for p in STARTED:
            p.kill()
            p.wait(10)
    print(f"\n{PASS}/{PASS + FAIL} passed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
