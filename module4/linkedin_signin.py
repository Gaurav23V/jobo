"""Sign jobo's browser in to LinkedIn again, by code, with the login saved in Bitwarden.

LinkedIn ends sessions now and then. That used to stop every LinkedIn job until the user signed in
by hand. With JOBO_BW_SCOPE=vault jobo does it: once, from the LinkedIn worker only, and never again
for a while after a try that failed, because repeated sign-ins are what gets an account locked. A
security check ("Let's do a quick security check", a code on the phone) is the user's to answer: jobo
reports it and stops its LinkedIn jobs, as before.

The password is handled in a process of its own (`python -m module4.linkedin_signin <address>`),
which prints only a verdict; the process that runs the agents never holds it.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

from module4 import bitwarden, linkedin_session, shared_browser
from module4.linkedin_session import SessionState

logger = logging.getLogger(__name__)

HOST = "www.linkedin.com"
LOGIN_URL = f"https://{HOST}/login"
RETRY_AFTER_SEC = 6 * 3600
TIMEOUT_SEC = 180
WAIT_SEC = 30.0


def _state_file() -> Path:
    return shared_browser.state_dir() / "linkedin_signin.json"


def _last_failure() -> float:
    try:
        return float(json.loads(_state_file().read_text()).get("failed_at") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return 0.0


def _remember(ok: bool) -> None:
    try:
        _state_file().parent.mkdir(parents=True, exist_ok=True)
        _state_file().write_text(json.dumps({"failed_at": 0 if ok else time.time()}))
    except OSError as e:
        logger.debug("could not save the LinkedIn sign-in state: %s", e)


def sign_in(cdp_url: str, state: SessionState) -> SessionState:
    """Try to sign in; the new state, or `state` with the reason added when it was not tried."""
    if not bitwarden.whole_vault():
        return state
    waited = time.time() - _last_failure()
    if 0 <= waited < RETRY_AFTER_SEC:
        return SessionState("signed_out", f"{state.reason}; jobo's own sign-in failed {waited / 3600:.1f} h ago, not tried again")
    logger.warning("LinkedIn is signed out (%s). Signing in with the saved login.", state.reason)
    try:
        done = subprocess.run([sys.executable, "-m", "module4.linkedin_signin", cdp_url], cwd=str(shared_browser.REPO),
                              capture_output=True, text=True, timeout=TIMEOUT_SEC, stdin=subprocess.DEVNULL)
        answer = json.loads(done.stdout.strip().splitlines()[-1])
        new = SessionState(str(answer["state"]), str(answer["reason"])[:200])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError) as e:
        new = SessionState("signed_out", f"jobo's own sign-in did not finish ({type(e).__name__})")
    _remember(new.signed_in)
    logger.log(logging.INFO if new.signed_in else logging.ERROR, "LinkedIn sign-in: %s (%s)", new.state, new.reason)
    return new if new.signed_in else SessionState("signed_out", new.reason)


def _field(browser, snap, *, password: bool):
    """The ref of the login form's password box, or of its email box."""
    for n, info in snap.refs.items():
        if info.get("role") not in ("textbox", "searchbox"):
            continue
        ref = f"e{n}"
        try:
            kind = browser.password_input_info(ref)
        except Exception:
            continue
        if (kind.get("type") == "password") is password and kind.get("visible"):
            return ref
    return None


def _run(cdp_url: str) -> SessionState:
    from module4 import cdp_browser
    from policy import personal

    client = bitwarden.Client()
    login = client.find_site_login(HOST, personal.email())
    if login is None:
        return SessionState("signed_out", "Bitwarden has no LinkedIn login")
    browser = cdp_browser.Browser(cdp_url)
    try:
        browser.navigate(LOGIN_URL)
        deadline = time.monotonic() + WAIT_SEC
        user = secret = None
        while time.monotonic() < deadline:
            if linkedin_session.session_from_cookies(linkedin_session.linkedin_cookie_names(cdp_url)).signed_in:
                return SessionState("signed_in", "already signed in")
            snap = browser.snapshot()
            secret = _field(browser, snap, password=True)
            user = _field(browser, snap, password=False)
            if secret:
                break
            time.sleep(1.0)
        if not secret:
            return SessionState("signed_out", "LinkedIn's sign-in form did not appear")
        if user:  # absent when LinkedIn remembers the account
            browser.type_text(user, login.username)
        status = browser.type_secret(secret, login.password, bitwarden.site_host(HOST))
        if status != "ok":
            return SessionState("signed_out", f"LinkedIn's password box did not take the password ({status})")
        if not _click_sign_in(browser):
            browser.press("Enter")
        deadline = time.monotonic() + WAIT_SEC
        url = ""
        while time.monotonic() < deadline:
            time.sleep(1.0)
            url = str(browser.current_page().get("url", ""))
            if "/checkpoint" in url:
                return SessionState("signed_out", "LinkedIn asks for a security check that only you can answer")
            if (not linkedin_session.is_linkedin_auth_url(url)
                    and linkedin_session.session_from_cookies(linkedin_session.linkedin_cookie_names(cdp_url)).signed_in):
                return SessionState("signed_in", "signed in with the saved login")
        return SessionState("signed_out", "LinkedIn did not accept the saved login")
    finally:
        try:
            browser.navigate("about:blank")
        except Exception:
            pass
        browser.close()


def _click_sign_in(browser) -> bool:
    for n, info in browser.snapshot().refs.items():
        if info.get("role") == "button" and str(info.get("name") or "").strip().lower() in ("sign in", "log in"):
            browser.click(f"e{n}")
            return True
    return False


def main(argv: list[str]) -> int:
    logging.disable(logging.CRITICAL)
    try:
        state = _run(argv[0])
    except bitwarden.BitwardenUnavailable as e:
        state = SessionState("signed_out", e.reason)
    except Exception as e:  # nothing about it: it may have been raised with the password in flight
        state = SessionState("signed_out", f"jobo's own sign-in failed ({type(e).__name__})")
    print(json.dumps({"state": state.state, "reason": state.reason}))
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    raise SystemExit(main(sys.argv[1:]))
