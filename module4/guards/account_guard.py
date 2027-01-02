"""Keep the apply agent away from the user's own LinkedIn/Google sessions and cookies.

What happened (2026-10-03, run_20261003_0637):
  06:44:07  Humongo job 1005, stuck in a Paradox chat with an expired link, ran
            `browser_cdp Storage.clearCookies {browserContextId: <default>}`
            to "start a fresh chat". The apply browser is ONE shared profile,
            so that wiped every cookie in it, LinkedIn's session included.
  06:45:52  Job 1007 opened LinkedIn as a guest ("Sign in to see who you already
            know at Vanarsdel"), clicked "Forgot password?", typed the user's email,
            asked the pipeline for LinkedIn's emailed PIN (NEED_OTP linkedin.com),
            typed it, and stopped at LinkedIn's "Check your LinkedIn app" step.
  06:49-07:27 every LinkedIn job: "LinkedIn requires sign-in", attempt charged.

The prompt alone cannot be the guard: the agent picked the cookie wipe as a
"genuinely different angle" after a retry notice told it not to repeat itself.
This module is a pre-call veto (the tool server turns the message into the tool
result), so the destructive call never reaches the browser:

  * browser_cdp: no cookie/storage wipes of the shared profile, no cookie
    writes for LinkedIn/Google, no closing the browser.
  * browser_console: no script that clears cookies or storage.
  * browser_navigate: no LinkedIn/Google sign-in, sign-out, password-reset or
    checkpoint pages.
  * Once a navigate/snapshot result shows a LinkedIn sign-in page or LinkedIn's
    signed-out guest view, clicks/typing/console on that page are refused and
    the agent is told to report STATUS: linkedin_signed_out.
  * Passwords: the model never types one. Job-site passwords live only in
    Bitwarden and jobo itself types them (tool_server fill_password); type_text
    and set_field refuse every password input before any guard runs. What is
    left here for passwords is the shape/label detection the tool server uses
    to spot a made-up password value (Wingtip job 818 typed three invented
    passwords) and to tell a password field from any other textbox.

Everything fails OPEN on unexpected input (a guard bug must not break every
tool call), but every rule that matches fails CLOSED.
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit


SIGNED_OUT_STATUS = "linkedin_signed_out"

_PROTECTED_SUFFIXES = ("linkedin.com", "google.com", "gmail.com", "youtube.com")

# CDP methods that wipe or rewrite the shared profile's cookies/storage, or
# take the shared browser down. Matched case-insensitively.
_ALWAYS_BLOCKED_CDP = {
    "storage.clearcookies",
    "network.clearbrowsercookies",
    "browser.close",
    "browser.crash",
    "target.disposebrowsercontext",
}
# Allowed only when every origin/domain they name is outside LinkedIn/Google.
_SCOPED_CDP = {
    "storage.cleardatafororigin",
    "storage.cleardataforstoragekey",
    "network.deletecookies",
    "network.setcookie",
    "network.setcookies",
    "storage.setcookies",
}

_CONSOLE_WIPE_RE = re.compile(
    r"clearcookies|clearbrowsercookies|deletecookies|document\.cookie\s*=|cookiestore\.delete|"
    r"(?:localstorage|sessionstorage)\.clear\s*\(|indexeddb\.deletedatabase|caches\.delete",
    re.I,
)

_LINKEDIN_AUTH_PATHS = (
    "/login",
    "/uas/",
    "/authwall",
    "/checkpoint",
    "/signup",
    "/m/login",
    "/m/logout",
    "/logout",
    "/psettings/sessions",
)
_GOOGLE_AUTH_HOSTS = ("accounts.google.com",)

# LinkedIn's signed-out (guest) job page. Seen verbatim in job 1007-1220
# snapshots; a signed-in page never shows these.
_GUEST_MARKERS = (
    "sign in to see who you already know",
    "join or sign in to find your next job",
    "join to apply for the",
    "sign in to view more jobs",
    "welcome back",
    "new to linkedin? join now",
    'link "join now"',
    'button "join now"',
)

PASSWORD_SHAPE = re.compile(r"^(?=.*[A-Za-z])(?=.*\d)(?=.*[^A-Za-z0-9\s])\S{8,64}$")

_state = {"linkedin_signed_out": False, "where": "", "host": ""}

# JOBO_BW_SCOPE=vault: the owner lets the agent sign in to Google (module4/bitwarden.whole_vault).
# LinkedIn is signed in by jobo's own code only (module4/linkedin_signin.py), so that one account
# is never tried from several jobs. Signing out and resetting stay blocked for both.
_google_sign_in = False
_GOOGLE_NEVER_RE = re.compile(r"/(?:logout|signout|signin/(?:v\d/)?recovery|signin/usernamerecovery|deleteaccount)", re.I)


def allow_google_sign_in(allowed: bool) -> None:
    global _google_sign_in
    _google_sign_in = bool(allowed)


def reset_state() -> None:
    _state["linkedin_signed_out"] = False
    _state["where"] = ""
    _state["host"] = ""


def _host(url: str) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def _is_protected_host(host: str) -> bool:
    host = (host or "").lower().lstrip(".")
    return any(host == s or host.endswith("." + s) for s in _PROTECTED_SUFFIXES)


def is_linkedin_url(url: str) -> bool:
    h = _host(url)
    return h == "linkedin.com" or h.endswith(".linkedin.com")


def is_account_auth_url(url: str) -> bool:
    """LinkedIn or Google sign-in / sign-out / reset / checkpoint page."""
    h = _host(url)
    if h in _GOOGLE_AUTH_HOSTS:
        return not _google_sign_in or bool(_GOOGLE_NEVER_RE.search(urlsplit(url).path or ""))
    if h == "linkedin.com" or h.endswith(".linkedin.com"):
        path = (urlsplit(url).path or "/").lower()
        return any(path.startswith(p) for p in _LINKEDIN_AUTH_PATHS)
    return False


def _scope_hosts(params: dict) -> list[str]:
    hosts = []
    for key in ("origin", "url", "domain", "storageKey"):
        v = params.get(key)
        if isinstance(v, str) and v:
            hosts.append(_host(v) or v.lower().lstrip("."))
    for c in params.get("cookies") or []:
        if isinstance(c, dict):
            for key in ("domain", "url"):
                v = c.get(key)
                if isinstance(v, str) and v:
                    hosts.append(_host(v) or v.lower().lstrip("."))
    return hosts


def _msg_cookie_wipe(what: str) -> str:
    return (
        f"BLOCKED by jobo: {what}. This browser is one shared profile that holds "
        "the user's LinkedIn and Google sign-ins; clearing or rewriting its cookies or "
        "storage signs him out of everything (this exact call signed LinkedIn out "
        "mid-run on 2026-10-03 and cost 4 jobs). Never clear cookies, site data or "
        "storage. If a site only works with a fresh session, report STATUS: stuck "
        "with that reason instead."
    )


def _msg_signed_out(where: str) -> str:
    return (
        f"BLOCKED by jobo: this is a LinkedIn/Google sign-in page ({where[:120]}). "
        "You must never sign in, sign out, reset a password or answer a security "
        "check for LinkedIn or Google - that is the user's own account and only he signs "
        "in. If LinkedIn is showing you as signed out, stop now and end with:\n"
        f"STATUS: {SIGNED_OUT_STATUS}\n"
        "DETAIL: LinkedIn shows the apply browser as signed out\n"
        "FIELDS_FILLED_JSON: {}\n"
        "The pipeline then stops the run without charging this job an attempt."
    )


def check_tool_call(tool_name: str, args: dict | None) -> str | None:
    """Return a block message, or None to let the call through."""
    a = args if isinstance(args, dict) else {}
    name = tool_name or ""

    if name == "browser_cdp":
        method = str(a.get("method") or "").strip()
        low = method.lower()
        raw_params = a.get("params")
        params: dict = raw_params if isinstance(raw_params, dict) else {}
        if low in _ALWAYS_BLOCKED_CDP:
            return _msg_cookie_wipe(f"browser_cdp {method}")
        if low in _SCOPED_CDP:
            hosts = _scope_hosts(params)
            if not hosts or any(_is_protected_host(h) for h in hosts):
                return _msg_cookie_wipe(
                    f"browser_cdp {method} " + ("without a site scope" if not hosts
                                                 else f"on {', '.join(hosts)}")
                )
        if low in ("page.navigate", "target.createtarget"):
            url = str(params.get("url") or "")
            if is_account_auth_url(url):
                return _msg_signed_out(url)
        return None

    if name == "browser_console":
        expr = str(a.get("expression") or "")
        if expr and _CONSOLE_WIPE_RE.search(expr):
            return _msg_cookie_wipe("a script that clears cookies or storage")
        if expr and _state["linkedin_signed_out"]:
            return _msg_signed_out(_state["where"])
        return None

    if name == "browser_navigate":
        url = str(a.get("url") or "")
        if is_account_auth_url(url):
            return _msg_signed_out(url)
        return None

    if name in ("browser_click", "browser_type", "browser_press") and _state["linkedin_signed_out"]:
        return _msg_signed_out(_state["where"])

    return None


# --- Account passwords --------------------------------------------------------

# ref -> accessible name from the latest snapshot, so a browser_type can be
# tied to the field it targets ("Password *", "Confirm Password").
_REF_NAMES: dict[str, str] = {}
_REF_RE = re.compile(r'^\s*-\s*(\w+)\s+"([^"]*)"[^\n]*?\[[^\]]*\bref=(e\d+)', re.M)
# Whole words only, and never a question: Blueyonder 2502 (GHO-115), a
# password-manager company, asks "Why <Brand>Password?" in an essay box. The snapshot calls a password input a textbox
# like any other, so its label is all there is to go on.
_PASSWORD_LABEL_RE = re.compile(r"(?<![a-z0-9])(?:pass\s*word|passcode|pwd)(?![a-z0-9])", re.I)


def remember_refs(snapshot: str) -> None:
    for role, label, ref in _REF_RE.findall(snapshot or ""):
        _REF_NAMES[ref] = f"{role} {label}"


def is_password_ref(ref) -> bool:
    name = _REF_NAMES.get(str(ref or "").lstrip("@"), "")
    role, _, label = name.partition(" ")
    return (
        role == "textbox"
        and bool(_PASSWORD_LABEL_RE.search(label))
        and "?" not in label
        and not re.search(r"forgot|reset|show|hide|strength", label, re.I)
    )


def _looks_invented_password(text: str) -> bool:
    """Unknown field, but the value has every hallmark of a made-up password.

    Upper, lower, digit and symbol, 10+ chars, no spaces, not an email or URL:
    "Alex@Zeno2026!", "AlexE2026!Secure". Candidate facts never look like
    this (dates, phone numbers and CTC values all fail one test).
    """
    if not PASSWORD_SHAPE.match(text) or len(text) < 10:
        return False
    if re.search(r"https?://|www\.|@[\w-]+\.[a-z]{2,}", text, re.I):
        return False
    # Password-style symbols only: "Python3.11" or "Node.js-18" are skills.
    return bool(
        re.search(r"[A-Z]", text) and re.search(r"[a-z]", text) and re.search(r"[!@#$%^&*?]", text)
    )


def _result_url(data: dict) -> str:
    url = data.get("url")
    if isinstance(url, str) and url:
        return url
    tree = data.get("frame_tree")
    top = tree.get("top") if isinstance(tree, dict) else None
    return str(top.get("url") or "") if isinstance(top, dict) else ""


def observe_result(tool_name: str, result) -> str | None:
    """Track whether the agent is looking at a signed-out LinkedIn page.

    Returns a notice to prepend to the snapshot when it just became signed
    out, else None. Called with every page view the tool server returns.
    """
    if tool_name not in ("browser_navigate", "browser_snapshot") or not isinstance(result, str):
        return None
    try:
        data = json.loads(result)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    raw_snap = str(data.get("snapshot") or "")
    remember_refs(raw_snap)
    url = _result_url(data)
    if not url:
        return None
    if not is_linkedin_url(url) and _host(url):
        _state["host"] = _host(url)
    snap = raw_snap.lower()
    if is_account_auth_url(url) or (
        is_linkedin_url(url) and any(m in snap for m in _GUEST_MARKERS)
    ):
        _state["linkedin_signed_out"] = True
        _state["where"] = url
        return (
            "[jobo: LinkedIn is showing this browser as SIGNED OUT (or this is a "
            "LinkedIn/Google sign-in page). Do not dismiss it, do not sign in. End now "
            f"with STATUS: {SIGNED_OUT_STATUS}.]"
        )
    if not is_linkedin_url(url):
        # On the employer's own site: lift the restriction so the agent is not
        # blocked on a real form. While still on LinkedIn the flag is STICKY:
        # job 1007's later snapshots, taken after it dismissed the guest modal,
        # carried no guest text at all (10 of 37 signed-out results).
        _state["linkedin_signed_out"] = False
        _state["where"] = ""
    return None
