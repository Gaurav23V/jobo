"""Per-job MCP tool server for the OpenCode apply runner (module4/opencode_driver.py).

A hand-written stdio MCP server, deliberately NOT the `mcp` SDK: the SDK runs
tool calls in parallel threads against module4's per-job globals (agent_driver._JOB,
form_filler's listing memory) and pulls in ~8 heavy dependencies. Models do issue
several tool calls at once, so this loop reads one request, answers it, then reads
the next: strictly one call at a time, replies in request order.

Protocol (newline-delimited JSON-RPC on stdin/stdout; stdout carries ONLY
protocol, logs go to stderr and the optional JOBO_TOOL_LOG file):
  initialize, notifications/* (no reply), ping, server/discover (OpenCode 2.5
  sends it first), tools/list, tools/call; anything else is method-not-found.

Tools (names reach the model as jobo_<name>):
  open_url view_page click type_text press_key scroll screenshot   browser layer
  list_fields set_field upload_file click_button solve_slider      existing helpers
  get_email_code  (on unless JOBO_MAIL_TOOLS=0)                     emailed codes
  open_reset_link (on unless JOBO_MAIL_TOOLS=0)                     the site's password-reset mail
  fill_password                                                     job-site passwords from Bitwarden
  finish                                                            the verdict

Passwords: the model never has one. type_text and set_field refuse every password input;
fill_password(ref, purpose) is the only way to put a password into one. CODE fetches it from
Bitwarden (module4/bitwarden.py) or generates it (reset), saves a new one to Bitwarden BEFORE
it is typed, sets it on the target element itself (no focus, no key events: a script on that element
sets the value and proves in the page that only it changed), and answers only `filled` or
`refused: <plain reason>`.
Whatever was fetched or generated joins the in-memory scrub set (submission_audit.register_secret),
so no reply, log line, state file or result can carry it. Bitwarden locked / not logged in / no
item: the call is refused, a `bitwarden_blocker` goes into the state file, and the driver turns
the job into a needs-you sign-in (module4/needs_you.py), uncharged.

The browser tools wrap module4/cdp_browser.py. The numbered-field / upload / click /
slider tools wrap the agent_driver._resolve_* handlers, through a small adapter that
builds the NEED_* line they take. The guards of module4/guards (account, captcha,
resume, workday, made-up values) run before each action.

Configuration comes from the environment the driver puts in the MCP config:
  JOBO_TOOL_CDP_URL        http://127.0.0.1:<port> of this job's Chrome
  JOBO_TOOL_JOB_ID         job id
  JOBO_TOOL_RESUME / _COVER  upload copies named for the job (upload_names.prepare)
  JOBO_TOOL_RESULT         file finish() writes
  JOBO_TOOL_STATE          file rewritten after every call (counters, flags)
  JOBO_TOOL_SOURCE_URL / _COMPANY / JOBO_TOOL_LOG / JOBO_TOOL_MAX_CALLS
  JOBO_TOOL_STOP           a file the driver creates to stop the server: checked before every call
  JOBO_RESUME_GUARD_FILE   the resume guard's state file (as in agent_driver)
  JOBO_MAIL_TOOLS=0        do not offer get_email_code / open_reset_link (default: offered)
  JOBO_BW_SESSION_FILE / JOBO_BW_BIN / JOBO_BW_STANDARD_ITEM / JOBO_BW_LOCK_FILE   Bitwarden access
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from module4 import constants  # noqa: E402  (light: os and pathlib only)

# Startup must stay light. OpenCode waits only about 1.6 s for an MCP server before it sends the
# first model request, without that server's tools. What a tool call needs imports too slowly to
# rely on that (seconds on a cold, loaded machine), so the handshake is answered first
# (LazyToolServer) and _load() imports the rest when the ToolServer is built.
_HEAVY = frozenset({
    "agent_driver", "bitwarden", "cdp_browser", "clicker", "form_filler", "guards", "password_reset",
    "submission_audit", "uploader", "account_guard", "captcha_guard", "snapshot_filter", "tab_keeper",
    "personal", "resume_guard"})


def _load() -> None:
    """Bind the heavy modules to this module's globals (once)."""
    global agent_driver, bitwarden, cdp_browser, clicker, form_filler, guards, password_reset, submission_audit
    global uploader, account_guard, captcha_guard, snapshot_filter, tab_keeper, personal, resume_guard
    if "resume_guard" in globals():
        return
    from module4 import (
        agent_driver, bitwarden, cdp_browser, clicker, form_filler, guards, password_reset, submission_audit,
        uploader)
    from module4.guards import account_guard, captcha_guard, snapshot_filter, tab_keeper
    from policy import personal
    resume_guard = guards.resume_guard  # the one module the driver-side gates (easy_apply) use too


def __getattr__(name: str):
    """`tool_server.agent_driver` and friends keep working for callers: imported on demand."""
    if name in _HEAVY:
        _load()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


logger = logging.getLogger("jobo.tool_server")

SERVER_NAME = "jobo-apply-tools"
SERVER_VERSION = "1"
DEFAULT_MAX_CALLS = 400
# Replies are cut here (view_page(full=true) may be longer, see MAX_FULL_CHARS).
MAX_REPLY_CHARS = 24000
MAX_FULL_CHARS = 60000

# Per-tool call caps are the agent_driver constants (MAX_UPLOAD_ROUNDS, MAX_CLICK_ROUNDS,
# MAX_SLIDER_ROUNDS, MAX_FIELD_LIST_ROUNDS, MAX_FIELD_ROUNDS, MAX_OTP_ROUNDS), so the two
# runners enforce the same limits; JOBO_TOOL_MAX_CALLS caps the job's calls overall.
# Tools that put input into the page. A flagged captcha wall refuses all of them.
INPUT_TOOLS = {"click", "type_text", "press_key", "set_field", "upload_file", "click_button",
               "solve_slider", "get_email_code", "fill_password", "open_reset_link"}
# When any per-tool limit is hit the server halts for good (self.halted): only these read-only
# looks and the verdict still work. Everything else is refused before any browser/CDP action.
HALT_ALLOWED_TOOLS = {"view_page", "scroll", "screenshot", "finish"}
# A press of one of these keys can submit a focused form (Enter in a field, Space on a button).
SUBMIT_KEYS = {"enter", "return", "space", " "}
PURPOSES = ("sign_in", "create_account", "reset")
# fill_password calls per job (a sign-in, a sign-up with its confirm box, a reset with its confirm box, retries)
MAX_PASSWORD_FILLS = 16


# Every action that could have changed what the site has received is counted, before it runs, in
# self.actions (click, click_button, press_key, solve_slider, upload_file, and the keys and mouse presses
# set_field's helpers send). The driver re-runs a job on another model after a usage limit ONLY when
# the total is zero (module4/opencode_driver.model_to_switch_to).

_ACTIVE: list = []  # the ToolServer whose set_field/upload calls the CDP hook reports to


def _install_input_hook() -> None:
    """Count every key press and mouse press any helper sends through CDP.

    set_field is not a typing tool only: form_widgets drives comboboxes with real Enter,
    Arrow and Tab keys (Workday prompts search on Enter) and real mouse presses. A key
    in a form can submit it, so each one is an action for the fallback decision.
    Typing (Input.insertText) is not: it cannot submit."""
    for cls in (uploader._Cdp, form_filler._Cdp, clicker._Cdp):
        if getattr(cls, "_jobo_counted", False):
            continue
        real = cls.call

        def counted(self, method, params=None, *a, _real=real, **kw):
            if _ACTIVE:
                kind = None
                if method == "Input.dispatchKeyEvent" and (params or {}).get("type") in ("keyDown", "rawKeyDown", "char"):
                    kind = "key"
                elif method == "Input.dispatchMouseEvent" and (params or {}).get("type") == "mousePressed":
                    kind = "mouse"
                if kind:
                    _ACTIVE[-1].note_helper_input(kind)
            return _real(self, method, params, *a, **kw)

        cls.call = counted
        cls._jobo_counted = True


def _mask_password_values() -> None:
    """list_fields prints `currently='<value>'` for every control with a value. A password
    box holds a password; the model never needs to see it."""
    if getattr(form_filler.list_fields, "_jobo_masked", False):
        return
    real = form_filler.list_fields

    def masked(cdp_url, start=1):
        result = real(cdp_url, start)
        for f in getattr(result, "fields", None) or []:
            if f.kind == "password" and f.value:
                f.value = "[hidden]"
        return result

    masked._jobo_masked = True  # type: ignore[attr-defined]
    form_filler.list_fields = masked


# --- NEED_* wording -> tool wording --------------------------------------------

_TOOL_FOR = {
    "FIELDS": "list_fields", "FIELD": "set_field", "UPLOAD": "upload_file", "CLICK": "click_button",
    "SLIDER": "solve_slider", "OTP": "get_email_code",
    "PASSWORD_RESET": "open_reset_link",
}
_STATUS_BLOCK = re.compile(
    r"(?:End (?:NOW|now) with:\s*)?STATUS:\s*(\w+)\s*\n\s*DETAIL:\s*([^\n\]]*)"
    r"(?:\n\s*FIELDS_FILLED_JSON:[^\n\]]*)?")


def tool_words(text: str) -> str:
    """Say a helper's reply in tool vocabulary instead of the old NEED_* lines."""
    if not text:
        return text
    text = _STATUS_BLOCK.sub(lambda m: f'call finish(status="{m.group(1)}", detail="{m.group(2).strip()}")', text)
    text = re.sub(r"STATUS:\s*(\w+)", r'finish(status="\1")', text)
    text = re.sub(r"NEED_FIELD:\s*#(\d+)\s*=\s*(\S[^\n`]*)",
                  lambda m: f'set_field(number={m.group(1)}, value="{m.group(2).strip()}")', text)
    text = re.sub(r"set_field\s+#(\d+)\s*=", r"set_field(number=\1, value=...)", text)
    text = re.sub(r"end your turn with(?: exactly| a single line)?:?\s*\n?\s*", "call ", text, flags=re.I)
    text = re.sub(r"\bprint (finish\()", r"call \1", text)
    text = re.sub(r"NEED_UPLOAD:\s*(resume|cover)\s*\|\s*([^\n`.]+)",
                  lambda m: f'upload_file(kind="{m.group(1)}", hint="{m.group(2).strip()}")', text)
    text = re.sub(r"NEED_UPLOAD:\s*(resume|cover)", r'upload_file(kind="\1")', text)
    text = re.sub(r"\b(?:print|ask for|ask|emit|issue)\s+(?:`)?NEED_(PASSWORD_RESET|FIELDS|FIELD|UPLOAD|CLICK|SLIDER|OTP)\b`?",
                  lambda m: "call " + _TOOL_FOR[m.group(1)], text)
    text = re.sub(r"NEED_(PASSWORD_RESET|FIELDS|FIELD|UPLOAD|CLICK|SLIDER|OTP)\b:?",
                  lambda m: _TOOL_FOR[m.group(1)], text)
    for old, new in (("browser_navigate", "open_url"), ("browser_snapshot", "view_page"),
                     ("browser_vision", "screenshot"), ("browser_click", "click"),
                     ("browser_type", "type_text"), ("browser_press", "press_key")):
        text = text.replace(old, new)
    return text


# The apply model's provider often refuses a whole request ("The model could not process this
# request", HTTP 400) when the page lists these two Indian states, as any state dropdown does.
# The model reads a short form instead; the full name is put back in whatever it sends.
# The word "Arunachal" itself has to go: a short form that kept it was still refused.
_SHORT_NAMES = (("Andhra Pradesh", "Andhra P."), ("Arunachal Pradesh", "AR (state)"))


def shorten_names(text: str) -> str:
    for full, short in _SHORT_NAMES:
        text = re.sub(re.escape(full), short, text, flags=re.I)
    return text


def restore_names(value):
    """The model's arguments with the full names back (strings inside dicts and lists too)."""
    if isinstance(value, str):
        for full, short in _SHORT_NAMES:
            value = value.replace(short, full)
        return value
    if isinstance(value, dict):
        return {k: restore_names(v) for k, v in value.items()}
    if isinstance(value, list):
        return [restore_names(v) for v in value]
    return value


def _text(msg: str) -> dict:
    return {"content": [{"type": "text", "text": msg}], "isError": False}


def _error(msg: str) -> dict:
    return {"content": [{"type": "text", "text": msg}], "isError": True}


def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or []}


_STR = {"type": "string"}


def tool_definitions(mail_tools: bool, *, sign_in_tools: bool = False, passkeys: bool = False) -> list[dict]:
    tools = [
        {"name": "open_url", "description": "Open a URL in the job browser's current tab and return the page view.",
         "inputSchema": _schema({"url": _STR}, ["url"])},
        {"name": "view_page",
         "description": ("Return the page as a form view: controls with refs (`- textbox \"Name\" [ref=e12]`), "
                         "headings, dialogs and status text. Refs are valid only until the next page view. "
                         "full=true returns all page text (confirmation messages, link addresses)."),
         "inputSchema": _schema({"full": {"type": "boolean"}})},
        {"name": "click", "description": "Click the control with this ref (a real mouse click); returns the page after it.",
         "inputSchema": _schema({"ref": _STR}, ["ref"])},
        {"name": "type_text",
         "description": ("Replace the contents of a text box (or pick a native <select> option by its text). "
                         "Refuses password fields."),
         "inputSchema": _schema({"ref": _STR, "text": _STR}, ["ref", "text"])},
        {"name": "press_key", "description": "Press one key (Enter, Tab, Escape, ArrowDown, ...); returns the page after it.",
         "inputSchema": _schema({"key": _STR}, ["key"])},
        {"name": "scroll", "description": "Scroll the page up or down by most of a screen; returns the page view.",
         "inputSchema": _schema({"direction": {"type": "string", "enum": ["up", "down"]}}, ["direction"])},
        {"name": "screenshot", "description": "Return a screenshot of the page as an image (read a text captcha, check layout).",
         "inputSchema": _schema({})},
        {"name": "list_fields",
         "description": ("Numbered list of the page's form controls (like `#3 Notice period [select, required]`). "
                         "A listing shows 60 at a time; pass start=61 for the next ones."),
         "inputSchema": _schema({"start": {"type": "integer"}})},
        {"name": "set_field",
         "description": ("Set listed control #number to value: drives dropdowns, autocompletes, radios "
                         "(value = the option), checkboxes (true/false) and text boxes; empty string clears an "
                         "optional text box. Replies FIELD_SET / FIELD_SET_FAILED / FIELD_SET_REFUSED / FIELD_SET_ABANDONED."),
         "inputSchema": _schema({"number": {"type": "integer"}, "value": _STR}, ["number", "value"])},
        {"name": "upload_file",
         "description": ("Attach this job's resume or cover letter to the page's upload slot and verify it landed. "
                         "kind is resume or cover; hint names a slot (an attribute, a section name, a button's text)."),
         "inputSchema": _schema({"kind": {"type": "string", "enum": ["resume", "cover"]}, "hint": _STR}, ["kind"])},
        {"name": "click_button",
         "description": ("Trusted click on a control by its exact label: final Submit and required consent "
                         "checkboxes/radios (it makes sure they end up checked). Blank label = the one unambiguous "
                         "submit control."),
         "inputSchema": _schema({"label": _STR})},
        {"name": "solve_slider", "description": "Solve a jigsaw 'Slide to verify' captcha on the page.",
         "inputSchema": _schema({})},
    ]
    tools.append({
        "name": "fill_password",
        "description": ("Type the right password into the password field with this ref. You never see the password: "
                        "jobo fetches it from Bitwarden (or generates it for a reset) and types it. purpose is "
                        "sign_in (an existing account), create_account (the password AND the confirm-password box of a "
                        "sign-up) or reset (the new-password AND confirm boxes of a reset page). Replies `filled` or "
                        "`refused: <reason>`."),
        "inputSchema": _schema({"ref": _STR, "purpose": {"type": "string", "enum": list(PURPOSES)}},
                               ["ref", "purpose"])})
    if mail_tools:
        tools.append({
            "name": "open_reset_link",
            "description": ("After you clicked the site's 'Forgot password' control: find the reset mail, open its link in "
                            "this tab and return the page. The link itself is never shown. Then fill the new-password and "
                            "confirm boxes with fill_password(ref, 'reset'). domain is the site's domain."),
            "inputSchema": _schema({"domain": _STR}, ["domain"])})
        tools.append({
            "name": "get_email_code",
            "description": ("Fetch the verification code (or sign-in link) just emailed to the candidate. Trigger the "
                            "site's 'send code' control FIRST. sender_domain is the site that sends it."),
            "inputSchema": _schema({"sender_domain": _STR, "subject_hint": _STR}, ["sender_domain"])})
    if sign_in_tools:
        tools.append({
            "name": "get_2fa_code",
            "description": ("The current authenticator-app code for the candidate's account on this page's site. For a "
                            "'6-digit code from your authenticator app' step; an emailed code is get_email_code."),
            "inputSchema": _schema({})})
    if passkeys:
        tools.append({
            "name": "use_passkey",
            "description": ("Get the candidate's passkey for a site ready in this browser. Call it on the site's sign-in "
                            "page, then click its 'passkey' option. site is the site's domain."),
            "inputSchema": _schema({"site": _STR}, ["site"])})
    tools.append({
        "name": "finish",
        "description": ("Report the final result. Call exactly once, last. status is the verdict, detail one short "
                        "specific sentence, fields_filled maps every form field label you filled to its value, "
                        "mailto the full mailto: link for status email_apply."),
        "inputSchema": _schema({
            "status": {"type": "string", "enum": sorted(constants.FINISH_STATUSES)},
            "detail": _STR,
            "fields_filled": {"type": "object", "additionalProperties": True},
            "mailto": _STR}, ["status", "detail"])})
    return tools


class _FieldRefusal(Exception):
    """fill_password refuses for a reason about the page's field (plain words, never a value)."""


class ToolServer:
    """State and handlers of one job's tool server (one instance per process)."""

    def __init__(self, env: dict | None = None, browser=None, bw_client=None):
        _load()
        env = dict(os.environ if env is None else env)
        self.env = env
        self.cdp_url = env.get("JOBO_TOOL_CDP_URL", "").strip()
        self.job_id = int(env.get("JOBO_TOOL_JOB_ID", "0") or 0)
        self.resume_path = env.get("JOBO_TOOL_RESUME", "").strip()
        self.cover_path = env.get("JOBO_TOOL_COVER", "").strip() or None
        self.result_path = env.get("JOBO_TOOL_RESULT", "").strip()
        self.state_path = env.get("JOBO_TOOL_STATE", "").strip()
        self.source_url = env.get("JOBO_TOOL_SOURCE_URL", "").strip()
        self.company = env.get("JOBO_TOOL_COMPANY", "").strip()
        self.log_path = env.get("JOBO_TOOL_LOG", "").strip()
        self.stop_path = env.get("JOBO_TOOL_STOP", "").strip()
        self.max_calls = int(env.get("JOBO_TOOL_MAX_CALLS", "") or DEFAULT_MAX_CALLS)
        self.mail_tools = constants.mail_tools_enabled(env.get("JOBO_MAIL_TOOLS", ""))
        # The guards read these from the environment; they hold per-process state, so start clean.
        guards.reset_job_state()
        if self.cdp_url:
            os.environ["BROWSER_CDP_URL"] = self.cdp_url
        upload_name = Path(self.resume_path).name if self.resume_path and Path(self.resume_path).is_file() else ""
        state_file = env.get("JOBO_RESUME_GUARD_FILE", "").strip()
        if upload_name:
            os.environ["JOBO_UPLOAD_RESUME_NAME"] = upload_name
            if state_file:
                os.environ["JOBO_RESUME_GUARD_FILE"] = state_file
        else:
            os.environ.pop("JOBO_UPLOAD_RESUME_NAME", None)
        agent_driver._JOB = agent_driver._JobContext(self.job_id, upload_name, state_file if upload_name else "")
        self._resume_guard_state(agent_driver._JOB, state_file)
        self.browser = browser if browser is not None else (
            cdp_browser.Browser(self.cdp_url) if self.cdp_url else None)
        self.calls = 0
        self.counts: dict[str, int] = {}
        self.finished = False
        self.stopped = False
        # A per-tool limit was hit: the reason ("" while running). Once set, no tool may change
        # the page or submit any more; see call_tool and HALT_ALLOWED_TOOLS.
        self.halted = ""
        # The agent did something that could submit the form (submit-like click, Enter/Space,
        # text with a newline); submit_confirmed is set when the page then showed a confirmation.
        self.submit_maybe = False
        self.submit_confirmed = False
        self.submit_refused = ""  # LinkedIn's own "couldn't submit your application", with its reason
        # Everything counted toward "this job may already have been sent".
        self.actions: dict[str, int] = {}
        self._input_events = 0
        self.captcha: dict = {"active": False, "kind": "", "host": "", "seen": False}
        self.field_failures: dict[str, int] = {}
        self.fields_set: set[str] = set()
        self.refunds = {"new_field": 0, "stale": 0, "already": 0, "resume": 0, "click_progress": 0, "otp_empty": 0}
        self.auto_relists = 0
        self.extra_steps = 0
        self.extra_sec = 0
        self.account_extra = False
        self.long_form_extra = False
        self.otp_codes: set[str] = set()
        self.bw = bw_client  # a bitwarden.Client; built on first use from this server's environment
        self.job_passwords: dict[tuple[str, str], str] = {}  # ("create"|"reset", host) -> the password of this job's sign-up / reset
        self.reset_hosts: set[str] = set()  # hosts whose reset link open_reset_link opened in this job
        self.password_fills = 0
        self.sign_in_user = ""  # the username of the login fill_password used last
        self.bitwarden_blocker: dict | None = None
        self.hidden_urls: list[str] = []  # reset links: never shown to the model again
        self.otp_not_before = datetime.now(timezone.utc) - timedelta(seconds=agent_driver.OTP_CLOCK_SLACK_SEC)
        self.upload_rounds = 0
        self.click_rounds = 0
        self.field_rounds = 0
        self.last_url = ""
        try:
            from module4 import browser_session

            browser_session.forget_tabs(self.cdp_url)
        except Exception:  # pragma: no cover - bookkeeping only
            pass
        self.whole_vault = bitwarden.whole_vault(self.env)
        account_guard.allow_google_sign_in(self.whole_vault)
        self.tools = {t["name"]: t for t in tool_definitions(
            self.mail_tools, sign_in_tools=self.whole_vault, passkeys=bool(self.whole_vault and self._passkey_cmd()))}
        _install_input_hook()
        _mask_password_values()
        _ACTIVE[:] = [self]
        self._write_state()

    def note_action(self, name: str, n: int = 1) -> None:
        self.actions[name] = self.actions.get(name, 0) + n

    def note_helper_input(self, kind: str) -> None:
        """A helper (set_field's widget driver, the clicker, the uploader) sent a key or a
        mouse press. Reported at once: a crash before the call returns still counts."""
        self.note_action(f"helper_{kind}")
        self._input_events += 1
        if self._input_events == 1:
            self._write_state()

    # -- halting: a limit means stop ------------------------------------------

    def _halt(self, reason: str) -> None:
        """Put the job into the persistent stopped state (the first reason wins)."""
        if not self.halted:
            self.halted = reason
        self._write_state()

    def _halt_refusal(self, extra: str = "") -> str:
        reason = self.halted or "a tool limit"
        text = (f"REFUSED: request limit reached ({reason}); this job is stopped and no further actions "
                "are allowed. Call finish now with the status that fits what you have done.")
        return f"{text} {extra}" if extra else text

    def _halt_and_refuse(self, reason: str, extra: str = "") -> dict:
        self._halt(reason)
        return _error(self._halt_refusal(extra))

    def _note_linkedin_refusal(self, text: str, *, wait: bool = False, before: str = "") -> bool:
        """LinkedIn answered a submit with "We couldn't submit your application": stop this job.

        On 2027-01-01 the agent pressed Submit about five times on each of four refused forms.
        wait: the notice shows up seconds after the click, so look again for a while."""
        if self.submit_refused or self.submit_confirmed or not self.submit_maybe:
            return bool(self.submit_refused)
        deadline = time.monotonic() + (clicker.ANSWER_WAIT_SEC if wait else 0)
        while True:
            if clicker.LINKEDIN_REFUSED_RE.search(text or ""):
                m = re.search(rf"{clicker.SITE_REFUSED}: ([^\n]+)", text)
                self.submit_refused = (m.group(1) if m else "LinkedIn says: We couldn't submit your application")[:300]
                logger.warning("[%s] %s", self.job_id, self.submit_refused)
                self._halt("LinkedIn refused this submission")
                return True
            if agent_driver.SUBMITTED_CONFIRM_RE.search(text or ""):
                if wait and not agent_driver.SUBMITTED_CONFIRM_RE.search(before or ""):
                    self.submit_confirmed = True  # the confirmation came while we waited
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)
            text = self._page_snapshot()[1]

    def _on_linkedin(self) -> bool:
        b = self.browser
        if b is None:
            return False
        if hasattr(b, "session") and (b.session is None or getattr(b.session, "dead", False)):
            return clicker.is_linkedin(self.last_url)  # not attached: never open a connection just to ask
        try:
            return clicker.is_linkedin(str(b.current_page().get("url", "")))
        except Exception:
            return False

    _REFUSED_REPLY = ("\n\nLinkedIn refused this submission. That is LinkedIn's answer, not a mistake in the form: "
                      "pressing Submit again only repeats it. This job is stopped. Call finish now with status "
                      "stuck and say that LinkedIn refused the submission.")

    def _is_submitish_label(self, label: str) -> bool:
        return bool(agent_driver._FINAL_SUBMIT_CLICK_RE.search(label or ""))

    def _is_submitish_element(self, role: str, label: str, ref) -> bool:
        if self._is_submitish_label(label):
            return True
        if ref is None or self.browser is None:
            return False
        if str(role or "").lower() not in ("button", "checkbox", "radio", "switch", "menuitem"):
            return False
        try:
            info = self.browser.node_info(ref) or {}
        except Exception:
            return False
        return str(info.get("type") or "").lower() == "submit"

    @staticmethod
    def _click_reply_sent(reply: str) -> bool:
        """Whether a NEED_CLICK reply says the click was actually delivered."""
        head = (reply or "").lstrip()
        if head.startswith("CLICKED:"):
            return True
        if "No click was sent" in (reply or "") or head.startswith("BLOCKED by jobo"):
            return False
        if head.startswith("CLICK_FAILED"):
            return "The click was sent once" in reply or "The click reached " in reply
        return False

    def _page_snapshot(self) -> tuple[str, str]:
        """(fingerprint, normalized text) of the page right now, or ('', '') when it cannot be read.
        Uses the browser abstraction's snapshot; the refs it issues are put back so taking a
        fingerprint never invalidates the model's refs."""
        b = self.browser
        if b is None:
            return "", ""
        # Only read a page this server is already attached to: never open a new CDP connection
        # just to take a fingerprint (tools mocked in tests, or a server before view_page).
        if hasattr(b, "session") and (b.session is None or getattr(b.session, "dead", False)):
            return "", ""
        saved = None
        if hasattr(b, "refs") and hasattr(b, "next_ref"):
            saved = (getattr(b, "next_ref", 1), dict(getattr(b, "refs", {}) or {}),
                     getattr(b, "last_issued", 0))
        try:
            snap = b.snapshot(full=False)
        except Exception as e:
            logger.debug("page fingerprint failed: %s", e)
            return "", ""
        finally:
            if saved is not None:
                b.next_ref, b.refs, b.last_issued = saved[0], saved[1], saved[2]
        text = re.sub(r"\s+", " ", str(snap.text or "")).strip()
        fp = hashlib.sha256(f"{snap.url}\n{snap.title}\n{text}".encode("utf-8", "replace")).hexdigest()
        return fp, text

    def _check_submitted_confirmation(self) -> None:
        """A submit-like action just ran: did the page show an application confirmation?"""
        _, text = self._page_snapshot()
        if text and agent_driver.SUBMITTED_CONFIRM_RE.search(text):
            self.submit_confirmed = True

    def stop_requested(self) -> bool:
        return bool(self.stop_path) and os.path.exists(self.stop_path)

    @staticmethod
    def _resume_guard_state(job, state_file: str) -> None:
        """Start from what an earlier run of this job already proved (a re-run on the
        fallback model finds the resume uploaded and verified on the page)."""
        try:
            saved = json.loads(Path(state_file).read_text(encoding="utf-8")) if state_file else {}
        except (OSError, ValueError):
            return
        if isinstance(saved, dict):
            job.resume_uploads_ok = int(saved.get("resume_uploads_ok") or 0)
            job.easy_apply_verified = bool(saved.get("verified"))
            job.easy_apply_seen = job.easy_apply_verified
            job.resume_upload_failed = str(saved.get("resume_upload_failed") or "")

    # -- protocol ------------------------------------------------------------

    def handle(self, msg) -> dict | None:
        """One JSON-RPC message in, the reply out (None for notifications)."""
        if not isinstance(msg, dict):
            return self._rpc_error(None, -32600, "Invalid Request")
        method, mid = msg.get("method"), msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if not isinstance(method, str):
            return self._rpc_error(mid, -32600, "Invalid Request") if mid is not None else None
        if mid is None:  # a notification (notifications/initialized, ...): never answered
            return None
        if method == "initialize":
            return self._rpc_result(mid, {
                "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}})
        if method == "ping":
            return self._rpc_result(mid, {})
        if method == "server/discover":
            return self._rpc_result(mid, {
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "capabilities": {"tools": {}}})
        if method == "tools/list":
            return self._rpc_result(mid, {"tools": list(self.tools.values())})
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in self.tools:
                return self._rpc_error(mid, -32602, f"Unknown tool: {str(name)[:80]}")
            args = params.get("arguments")
            return self._rpc_result(mid, self.call_tool(name, args if isinstance(args, dict) else {}))
        return self._rpc_error(mid, -32601, f"Method not found: {method}")

    @staticmethod
    def _rpc_result(mid, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    @staticmethod
    def _rpc_error(mid, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}

    # -- one tool call ---------------------------------------------------------

    def call_tool(self, name: str, args: dict) -> dict:
        self.calls += 1
        self.counts[name] = self.counts.get(name, 0) + 1
        args = restore_names(args)
        started = time.monotonic()
        try:
            if self.stop_requested():
                # The driver ended this run (deadline, step budget, finish seen). Nothing may
                # act on the page any more, even if opencode's tool server child outlives it.
                self.stopped = True
                result = _error("This job was stopped by the driver. Do not call any more tools.")
            elif self.finished and name != "finish":
                result = _error("The job is already finished (finish was called). Stop now.")
            elif self.calls > self.max_calls and name != "finish":
                self._halt(f"tool-call limit ({self.max_calls} calls)")
                result = _error(f"Tool-call limit reached ({self.max_calls} calls). This job is stopped and no "
                                "further actions are allowed. Call finish now with the status that fits what "
                                "you have done.")
            elif self.halted and name not in HALT_ALLOWED_TOOLS:
                result = _error(self._halt_refusal())
            elif name in INPUT_TOOLS and self.captcha["active"]:
                result = _error(self._captcha_refusal())
            else:
                result = getattr(self, f"t_{name}")(args)
        except cdp_browser.CdpError as e:
            result = _error(submission_audit.scrub_passwords(str(e)))
        except Exception as e:  # a tool bug must not kill the server loop
            # scrubbed: an exception raised while a password was in flight must not carry it into the log or the reply
            shown = submission_audit.scrub_passwords(str(e))
            logger.warning("tool %s raised: %s\n%s", name, shown, submission_audit.scrub_passwords(traceback.format_exc()))
            result = _error(f"{name} failed: {type(e).__name__}: {shown}")
        # Everything after the tool ran is bookkeeping. None of it may take the server down
        # or hand the model an unscrubbed reply.
        try:
            result = self._finalize(result)
        except Exception as e:
            logger.warning("could not finalize the %s reply: %s", name, e)
            result = _error(f"{name}: the reply was withheld (internal error: {type(e).__name__})")
        try:
            self._log(name, args, result, time.monotonic() - started)
        except Exception as e:
            logger.warning("could not log the %s call: %s", name, e)
        try:
            self._maybe_grant_account_budget()
        except Exception as e:
            logger.warning("budget bookkeeping failed: %s", e)
        self._write_state()
        return result

    def _finalize(self, result: dict) -> dict:
        for item in result.get("content", []):
            if item.get("type") == "text":
                text = submission_audit.scrub_passwords(tool_words(str(item.get("text", ""))))
                text = self._hide(text)
                # A lone surrogate in page text cannot be written as UTF-8 (and a JSON
                # parser on the other side may refuse it): replace it.
                text = shorten_names(submission_audit.safe_text(text))
                limit = MAX_FULL_CHARS if len(text) > MAX_REPLY_CHARS and "[full view]" in text[:80] else MAX_REPLY_CHARS
                if len(text) > limit:
                    text = text[:limit] + f"\n[... reply cut at {limit} characters ...]"
                item["text"] = text
        return result

    def _hide(self, text: str) -> str:
        """Reset links carry one-time tokens: wherever one would be shown or stored, say so instead."""
        for hidden in self.hidden_urls:
            text = text.replace(hidden, "[reset link]")
        return text

    def _log(self, name: str, args: dict, result: dict, secs: float) -> None:
        if not self.log_path:
            return
        try:
            # Scrub the values, THEN serialize: JSON escapes a quote or backslash in a
            # password, after which the plain text no longer matches.
            shown = json.dumps(submission_audit.scrub_obj(args), ensure_ascii=False)[:300]
            first = next((i.get("text", "") for i in result.get("content", []) if i.get("type") == "text"), "[image]")
            with open(self.log_path, "a", encoding="utf-8", errors="replace") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} call#{self.calls} {name} {shown} "
                         f"({secs:.1f}s{' ERROR' if result.get('isError') else ''})\n"
                         f"    -> {' '.join(first.split())[:240]}\n")
        except OSError:
            pass

    # -- state file the driver reads -----------------------------------------

    def snapshot_state(self) -> dict:
        job = agent_driver._JOB
        return {
            "job_id": self.job_id, "pid": os.getpid(), "calls": self.calls, "tool_counts": dict(self.counts),
            "finished": self.finished, "long_form_extra": self.long_form_extra,
            "halted": bool(self.halted), "halt_reason": self.halted,
            "submit_maybe": self.submit_maybe, "submit_confirmed": self.submit_confirmed,
            "submit_refused": self.submit_refused,
            "refunds": dict(self.refunds),
            "actions": dict(self.actions), "action_total": sum(self.actions.values()),
            "captcha": dict(self.captcha), "extra_steps": self.extra_steps, "extra_sec": self.extra_sec,
            "last_url": self._hide(self.last_url),
            "password_fills": self.password_fills, "bitwarden_blocker": self.bitwarden_blocker,
            "resume": {
                "upload_name": job.upload_name, "uploads_ok": job.resume_uploads_ok,
                "easy_apply_seen": job.easy_apply_seen, "easy_apply_verified": job.easy_apply_verified,
                "upload_no_file_input": job.upload_no_file_input, "upload_failed": job.resume_upload_failed,
                "seen_on_page": job.resume_seen_on_page, "no_resume_field_at_submit": job.no_resume_field_at_submit,
            },
        }

    def _write_state(self) -> None:
        if not self.state_path:
            return
        try:
            job = agent_driver._JOB
            if job.upload_name and job.resume_uploads_ok == 0:
                job.absorb_page_evidence()  # the veto may have recorded a page showing our file
            tmp = self.state_path + ".tmp"
            Path(tmp).write_text(json.dumps(self.snapshot_state()), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except (OSError, ValueError, TypeError) as e:
            # ValueError: absorb_page_evidence parses files; a bad one must not kill a call.
            logger.warning("could not write the tool state file: %s", e)

    # -- guards ----------------------------------------------------------------

    def _gate(self, guard_tool: str, guard_args: dict) -> str | None:
        """module4/guards' pre-call checks, in their fixed order (guards.pre_call).

        A direct type (guard name browser_type) skips account_guard: its reply to a
        password-shaped value names the standard password, and this runner never
        shows it. Fails open: a guard bug must not break every tool."""
        return guards.pre_call(guard_tool, guard_args, guards.ref_name,
                               include_account=guard_tool != "browser_type")

    def _captcha_refusal(self) -> str:
        c = self.captcha
        return (f"REFUSED: a {c.get('kind') or 'captcha'} wall is flagged on this page"
                f"{' (' + c['host'] + ')' if c.get('host') else ''}. No input is accepted until the page "
                "changes: open a different page with open_url, or call finish. A bot wall is never solved "
                "or dragged; report it (finish status captcha_failed, or captcha_wall when the page notice "
                "says so).")

    def _observe(self, snap) -> list[str]:
        """Feed a page view to the guards' observers; return the notices to show."""
        raw = json.dumps({"success": True, "url": snap.url, "title": snap.title, "snapshot": snap.text})
        notices: list[str] = []
        self.last_url = snap.url or self.last_url
        try:
            signed_out = account_guard.observe_result("browser_snapshot", raw)
            if signed_out:
                notices.append(signed_out)
        except Exception as e:
            logger.debug("account observe failed: %s", e)
        try:
            seen = captcha_guard.observe("browser_snapshot", raw)
        except Exception as e:
            logger.debug("captcha observe failed: %s", e)
            seen = None
        if seen:
            kind, notice = seen
            notices.append(notice)
            if kind != "jigsaw":
                host = captcha_guard._host(snap.url)
                self.captcha = {"active": True, "kind": kind, "host": host, "seen": True}
            else:
                self.captcha["active"] = False
        else:
            self.captcha["active"] = False
        if account_guard._state.get("linkedin_signed_out"):
            notices.append("[jobo: the apply browser is showing LinkedIn signed out. Do not sign in; call "
                           'finish(status="linkedin_signed_out").]')
        return notices

    # -- page view -------------------------------------------------------------

    def page_view(self, head: str = "", *, full: bool = False, hide_url: bool = False) -> str:
        snap = self.browser.snapshot(full=full)
        # The label map the guards read is rebuilt from THIS view, never accumulated.
        account_guard._REF_NAMES.clear()
        account_guard._REF_NAMES.update({f"e{n}": f"{r['role']} {r['name']}" for n, r in snap.refs.items()})
        notices = self._observe(snap)
        body = snap.text
        if not full and len(body) >= snapshot_filter.MIN_FILTER_CHARS:
            reduced = snapshot_filter.filter_snapshot(body)
            if len(reduced) < len(body):
                body = reduced
        parts = []
        if head:
            parts.append(head)
        for note in self.browser.take_dialogs():
            parts.append(f"[jobo: a page dialog was accepted automatically: {note}]")
        shown_url = snap.url
        if hide_url and snap.url:
            # a reset link carries a one-time token: say where we are, not the address
            self.hidden_urls.append(snap.url)
            shown_url = f"{urlsplit(snap.url).scheme}://{urlsplit(snap.url).netloc}/ (address hidden: one-time link)"
        parts.append(f"[page] {snap.title or '(no title)'} | {shown_url}")
        try:
            tabs = len(self.browser.pages())
        except cdp_browser.CdpError:
            tabs = 1
        if tabs > 1:
            parts.append(f"[{tabs} tabs are open; you are on the newest one]")
        parts.extend(notices)
        parts.append(body)
        text = "\n".join(parts)
        return ("[full view]\n" + text) if full else text

    def _close_listing_tab(self) -> None:
        if not self.source_url:
            return
        try:
            page = self.browser.current_page()
            ids = tab_keeper.tabs_to_close(self.browser.pages(), str(page.get("url", "")), self.source_url)
            if ids:
                self.browser.close_tabs(ids)
        except Exception as e:  # a leftover tab beats a broken tool call
            logger.debug("tab keeper skipped: %s", e)

    # -- browser tools ---------------------------------------------------------

    def _need_browser(self):
        if self.browser is None:
            raise cdp_browser.CdpError("no browser is configured for this server (JOBO_TOOL_CDP_URL)")
        return self.browser

    def t_open_url(self, a: dict) -> dict:
        if self.halted:
            return _error(self._halt_refusal())
        self._need_browser()
        url = str(a.get("url") or "").strip()
        if not re.match(r"^https?://", url, re.I):
            return _error("Only http(s) URLs can be opened.")
        blocked = self._gate("browser_navigate", {"url": url})
        if blocked:
            return _error(blocked)
        self.browser.navigate(url)
        self._close_listing_tab()
        return _text(self.page_view(f"opened {url}"))

    def t_view_page(self, a: dict) -> dict:
        self._need_browser()
        page = self.page_view(full=bool(a.get("full")))
        if self.submit_maybe and self._on_linkedin() and self._note_linkedin_refusal(page):
            page += self._REFUSED_REPLY
        return _text(page)

    def _live_ref(self, ref) -> tuple[str, str, str]:
        """(role, label, ref text) read from the element as it is NOW, and the guards' label
        map updated to it: a control can change between the view and the action."""
        self.browser.ref_info(ref)  # raises StaleRef for a stale/unknown ref
        role, label = self.browser.live_label(ref)
        key = str(ref).lstrip("@")
        account_guard._REF_NAMES[key] = f"{role} {label}"
        return role, label, f"@{key}"

    def t_click(self, a: dict) -> dict:
        if self.halted:
            return _error(self._halt_refusal())
        self._need_browser()
        ref = a.get("ref")
        role, label, ref_text = self._live_ref(ref)
        blocked = self._gate("browser_click", {"ref": ref_text})
        if blocked:
            return _error(blocked)
        submitish = self._is_submitish_element(role, label, ref)
        self.note_action("click")
        if submitish:
            self.submit_maybe = True
        _, before_text = self._page_snapshot()
        self._write_state()  # recorded BEFORE the click: a crash mid-click still counts
        note = self.browser.click(ref)
        self._close_listing_tab()
        page = self.page_view(f"clicked {role} {label!r}" + (f" ({note})" if note else ""))
        if (page and agent_driver.SUBMITTED_CONFIRM_RE.search(page)
                and not (before_text and agent_driver.SUBMITTED_CONFIRM_RE.search(before_text))):
            # A newly shown confirmation proves a submission, even for an unlabelled SPA button.
            self.submit_maybe = True
            self.submit_confirmed = True
        if submitish and self._on_linkedin() and self._note_linkedin_refusal(page, wait=True, before=before_text):
            page += self._REFUSED_REPLY
        return _text(page)

    _PASSWORD_REFUSAL = ("REFUSED: that is a password field, and you never type passwords. Call "
                         "fill_password(ref, purpose) on it (ref from view_page; purpose sign_in, create_account or "
                         "reset): jobo types the right password from Bitwarden without showing it to you. Never invent one.")
    _PW_NAME_EXCEPTION = re.compile(r"forgot|reset|show|hide|strength", re.I)

    def _password_refusal(self, ref, text: str) -> str:
        info = self.browser.node_info(ref)
        label = info.get("label", "")
        itype = info.get("type") or ""
        if itype == "password" or self.browser.is_secret(ref):
            # The live input type decides. No label can excuse typing into a password input.
            return self._PASSWORD_REFUSAL
        if agent_driver._is_password_field(itype or "text", label) and not self._PW_NAME_EXCEPTION.search(label):
            return self._PASSWORD_REFUSAL
        known = submission_audit._known_passwords()
        if text and (text in known or account_guard._looks_invented_password(text)):
            return ("REFUSED: that value looks like a password, and passwords are never typed by you. If this "
                    "is not a password field, type the value from the candidate facts instead; if it is a password "
                    "field, use fill_password(ref, purpose).")
        return ""

    def t_type_text(self, a: dict) -> dict:
        if self.halted:
            return _error(self._halt_refusal())
        self._need_browser()
        ref, text = a.get("ref"), str(a.get("text") if a.get("text") is not None else "")
        newline = bool(re.search(r"[\r\n]", text))
        role, label, ref_text = self._live_ref(ref)
        refused = self._password_refusal(ref, text)
        if refused:
            return _error(refused)
        blocked = self._gate("browser_type", {"ref": ref_text, "text": text})
        if blocked:
            return _error(blocked)
        if newline:  # text with a line break can submit a form: count it like a key
            self.submit_maybe = True
            self.note_action("type_text")
            self._write_state()
        typed = self.browser.type_text(ref, text)
        if newline:
            self._check_submitted_confirmation()
        return _text(f"{typed} ({role} {label!r})")

    def t_press_key(self, a: dict) -> dict:
        if self.halted:
            return _error(self._halt_refusal())
        self._need_browser()
        key = str(a.get("key") or "")
        blocked = self._gate("browser_press", {"key": key})
        if blocked:
            return _error(blocked)
        submitish = key.strip().lower() in SUBMIT_KEYS
        self.note_action("press_key")  # ANY key: Space on a focused button and Enter in a field submit too
        if submitish:
            self.submit_maybe = True
        self._write_state()
        self.browser.press(key)
        self._close_listing_tab()
        page = self.page_view(f"pressed {key}")
        if submitish and agent_driver.SUBMITTED_CONFIRM_RE.search(page):
            self.submit_confirmed = True
        return _text(page)

    def t_scroll(self, a: dict) -> dict:
        self._need_browser()
        direction = str(a.get("direction") or "down")
        self.browser.scroll(direction)
        return _text(self.page_view(f"scrolled {direction}"))

    def t_screenshot(self, a: dict) -> dict:
        self._need_browser()
        blocked = self._gate("browser_vision", {})
        if blocked:
            return _error(blocked)
        data = self.browser.screenshot()
        return {"content": [{"type": "image", "data": base64.b64encode(data).decode("ascii"),
                             "mimeType": "image/jpeg"}], "isError": False}

    # -- budget extensions the driver adds to its step budget -------------------

    def _grant_account_budget(self) -> str:
        if self.account_extra:
            return ""
        self.account_extra = True
        self.extra_steps += agent_driver.ACCOUNT_SETUP_STEPS
        self.extra_sec += agent_driver.ACCOUNT_SETUP_SEC
        return (f"\n\n[jobo] Account setup does not count against the form: {agent_driver.ACCOUNT_SETUP_STEPS} "
                "model steps were added to this job's step budget.")

    def _maybe_grant_account_budget(self) -> None:
        # A Workday apply always signs in or creates an account first (GHO-20).
        if not self.account_extra and self.cdp_url and agent_driver._seen_workday(self.cdp_url):
            self._grant_account_budget()

    def _long_form_note(self, listing: str) -> str:
        total = agent_driver._listed_total(listing)
        if self.long_form_extra or total < agent_driver.LONG_FORM_CONTROLS:
            return ""
        self.long_form_extra = True
        self.extra_steps += agent_driver.LONG_FORM_STEPS
        self.extra_sec += agent_driver.LONG_FORM_SEC
        return (f"\n\n[jobo] This form has {total} controls, so {agent_driver.LONG_FORM_STEPS} model steps were "
                "added once to this job's step budget. Every control you type into or click yourself costs a "
                "step. Set them by number with set_field instead, text boxes too: every one you can answer in "
                "ONE turn.")

    # -- wrappers over the existing agent_driver._resolve_* handlers ---------------

    def t_list_fields(self, a: dict) -> dict:
        if self.halted:
            return _error(self._halt_refusal())
        if self.counts.get("list_fields", 0) > agent_driver.MAX_FIELD_LIST_ROUNDS:
            return self._halt_and_refuse(f"list_fields limit ({agent_driver.MAX_FIELD_LIST_ROUNDS} listings)")
        start = max(1, int(a.get("start") or 1))
        listing = agent_driver._resolve_fields_listing(cdp_url=self.cdp_url, job_id=self.job_id, start=start)
        return _text(listing + self._long_form_note(listing))

    def _live_control(self, number: int) -> dict | None:
        """The control #number from the page NOW (form_filler's own enumeration, so the
        number means what set_field will act on): its element type, tag and label. Both the
        control at that position and the one carrying the listed signature are looked at,
        because set_field follows a control that moved. None if the page cannot be read."""
        try:
            targets = form_filler._page_targets(self.cdp_url)
            if not targets:
                return None
            sigs = form_filler._LAST_LISTING.get(self.cdp_url) or []
            sig = sigs[number - 1] if 0 < number <= len(sigs) else ""
            expr = ("(function(i, sig) {" + form_filler._COLLECT_JS + """
              const out = [];
              const add = c => { if (c && c.el) out.push({type: c.el.hasAttribute('data-jobo-secret') ? 'password' : (c.el.getAttribute('type') || c.el.type || '').toLowerCase(),
                                 tag: c.el.tagName.toLowerCase(), label: String(c.label || c.meta || '')}); };
              add(controls[i]);
              if (sig) controls.filter(c => c.sig === sig).forEach(add);
              return JSON.stringify(out);
            })(""" + json.dumps(number - 1) + ", " + json.dumps(sig) + ")")
            with uploader._Cdp(targets[0]["webSocketDebuggerUrl"]) as cdp:
                cdp.call("Runtime.enable")
                r = cdp.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
            raw = r.get("result", {}).get("result", {}).get("value")
            rows = json.loads(raw) if raw else []
        except Exception as e:  # unreadable page: the handler will report the real problem
            logger.warning("live control probe failed for #%s: %s", number, e)
            return None
        return {"types": {row["type"] for row in rows}, "labels": [row["label"] for row in rows]} if rows else None

    def t_set_field(self, a: dict) -> dict:
        if self.halted:
            return _error(self._halt_refusal())
        if self.field_rounds >= agent_driver.MAX_FIELD_ROUNDS:
            return self._halt_and_refuse(f"set_field limit ({agent_driver.MAX_FIELD_ROUNDS} fields)")
        try:
            number = int(a.get("number"))
        except (TypeError, ValueError):
            return _error("number must be the control's number from list_fields.")
        value = re.sub(r"\s*\r?\n\s*", " ", str(a.get("value") if a.get("value") is not None else "")).strip()

        # What the listing said, and what the page holds right now. A stale or missing
        # listing must not let a password input through.
        listed = form_filler.listed_field(self.cdp_url, number)
        if listed:
            kind, label = listed
            if agent_driver._is_password_field(kind, label) and not re.search(r"forgot|reset link|strength", label, re.I):
                return _error(self._PASSWORD_REFUSAL)
        live = self._live_control(number)
        if live and "password" in live["types"]:
            return _error(self._PASSWORD_REFUSAL)
        if value and value in submission_audit._known_passwords():
            return _error("REFUSED: that value is an account password; passwords are never typed by you.")
        self.field_rounds += 1
        line = f'NEED_FIELD: #{number} = {value if value else chr(34) * 2}'
        reply = agent_driver._resolve_field(line, cdp_url=self.cdp_url, job_id=self.job_id,
                                            failures=self.field_failures)
        new_labels = [x for x in agent_driver._FIELD_SET_LABEL_RE.findall(reply) if x not in self.fields_set]
        self.fields_set.update(new_labels)
        if new_labels and self.refunds["new_field"] < agent_driver.MAX_NEW_FIELD_REFUNDS:
            self.field_rounds -= 1
            self.refunds["new_field"] += 1
        stale = agent_driver.FORM_CHANGED_NOTE in reply
        moved = agent_driver.FIELD_MOVED_NOTE in reply
        if stale and self.refunds["stale"] < agent_driver.MAX_STALE_REFUNDS:
            self.field_rounds -= 1
            self.refunds["stale"] += 1
        if (stale or moved) and self.auto_relists < agent_driver.MAX_STALE_REFUNDS:
            self.auto_relists += 1
            listing = agent_driver._resolve_fields_listing(cdp_url=self.cdp_url, job_id=self.job_id)
            reply += ("\n\nThe form changed while this field was being set, so it was re-listed for you below. "
                      "Use ONLY these new numbers from now on (the old ones are stale).\n\n"
                      + listing + self._long_form_note(listing))
        return _text(reply)

    def t_upload_file(self, a: dict) -> dict:
        if self.halted:
            return _error(self._halt_refusal())
        kind = str(a.get("kind") or "resume").strip().lower()
        if kind not in ("resume", "cover"):
            return _error("kind must be 'resume' or 'cover'.")
        if self.upload_rounds >= agent_driver.MAX_UPLOAD_ROUNDS:
            return self._halt_and_refuse(f"upload_file limit ({agent_driver.MAX_UPLOAD_ROUNDS} uploads)")
        self.upload_rounds += 1
        self.note_action("upload_file")
        self._write_state()
        hint = re.sub(r"\s+", " ", str(a.get("hint") or "")).strip()
        line = f"NEED_UPLOAD: {kind}" + (f" | {hint}" if hint else "")
        reply = agent_driver._resolve_upload(line, cdp_url=self.cdp_url, resume_path=self.resume_path,
                                             cover_path=self.cover_path, job_id=self.job_id)
        if reply.startswith(agent_driver.UPLOAD_ALREADY_PREFIX) and self.refunds["already"] < agent_driver.MAX_ALREADY_REFUNDS:
            self.upload_rounds -= 1
            self.refunds["already"] += 1
        return _text(reply)

    def t_click_button(self, a: dict) -> dict:
        if self.halted:
            return _error(self._halt_refusal())
        label = re.sub(r"\s+", " ", str(a.get("label") or "")).strip()
        if self.click_rounds >= agent_driver.MAX_CLICK_ROUNDS:
            return self._halt_and_refuse(f"click_button limit ({agent_driver.MAX_CLICK_ROUNDS} clicks)")
        before_fp, before_text = self._page_snapshot()
        self.click_rounds += 1
        submitish = self._is_submitish_label(label)
        self.note_action("click_button")
        self._write_state()  # before the click: a crash mid-click still counts
        reply = agent_driver._resolve_click(f"NEED_CLICK: {label}", cdp_url=self.cdp_url, job_id=self.job_id)
        after_fp, after_text = self._page_snapshot()
        if "Submit refused" in reply and self.refunds["resume"] < agent_driver.MAX_RESUME_REFUSALS:
            self.click_rounds -= 1
            self.refunds["resume"] += 1
            self.note_action("click_button", -1)
        elif (before_fp and after_fp and before_fp != after_fp
              and self.refunds["click_progress"] < agent_driver.MAX_CLICK_PROGRESS_REFUNDS):
            # The page really moved to a new step: progress, not a loop, so it is not charged.
            self.click_rounds -= 1
            self.refunds["click_progress"] += 1
        if submitish and self._click_reply_sent(reply):
            self.submit_maybe = True
        if (after_text and agent_driver.SUBMITTED_CONFIRM_RE.search(after_text)
                and not (before_text and agent_driver.SUBMITTED_CONFIRM_RE.search(before_text))):
            # A newly shown confirmation is proof of a submission, whatever the label said
            # (pre-existing text like "Previously: application submitted" is not new).
            self.submit_maybe = True
            self.submit_confirmed = True
        if submitish and self._on_linkedin() and self._note_linkedin_refusal(
                reply + "\n" + after_text, wait=self._click_reply_sent(reply), before=before_text):
            reply += self._REFUSED_REPLY
        if agent_driver._ACCOUNT_SETUP_CLICK.search(label):
            reply += self._grant_account_budget()
        self._close_listing_tab()
        return _text(reply)

    def t_solve_slider(self, a: dict) -> dict:
        if self.halted:
            return _error(self._halt_refusal())
        if self.counts.get("solve_slider", 0) > agent_driver.MAX_SLIDER_ROUNDS:
            return self._halt_and_refuse(f"solve_slider limit ({agent_driver.MAX_SLIDER_ROUNDS} solves)")
        self.note_action("solve_slider")
        self._write_state()
        return _text(agent_driver._resolve_slider(cdp_url=self.cdp_url, job_id=self.job_id))

    def t_get_email_code(self, a: dict) -> dict:
        if self.halted:
            return _error(self._halt_refusal())
        if self.counts.get("get_email_code", 0) > agent_driver.MAX_OTP_ROUNDS:
            return self._halt_and_refuse(f"get_email_code limit ({agent_driver.MAX_OTP_ROUNDS} codes)")
        sender = str(a.get("sender_domain") or "").strip()
        hint = str(a.get("subject_hint") or "").strip()
        seen: dict = {}
        code, note = agent_driver._resolve_otp(
            sender, hint, self.job_id, not_before=self.otp_not_before, seen=seen, company=self.company,
            employer_urls=tuple(u for u in (self.source_url,) if u), cdp_url=self.cdp_url)
        if code and isinstance(seen.get("received_at"), datetime):
            self.otp_not_before = max(self.otp_not_before, seen["received_at"] + timedelta(seconds=1))
        if code and code in self.otp_codes:
            return _text("No new verification code could be retrieved: the newest mail carries the same code "
                         "you were already given, which the page did not accept. Do not enter it again. If the "
                         "page offers to resend the code, do that once and ask again; otherwise call finish "
                         "with the reason.")
        if code:
            self.otp_codes.add(code)
            return _text(f"VERIFICATION_CODE: {code}\n\nThat is the code that was just emailed. Type it into the "
                         "verification field and continue the application through to submission. Do not restart "
                         "the form." + self._grant_account_budget())
        if note.startswith("REFUSED: "):
            self.counts["get_email_code"] = agent_driver.MAX_OTP_ROUNDS + 1
            return _text(f"OTP_REFUSED: {note[len('REFUSED: '):]}\n\nDo not request another code and do not "
                         "continue any LinkedIn or Google sign-in. Call finish now.")
        if note.startswith("BLOCKER: "):
            self.counts["get_email_code"] = agent_driver.MAX_OTP_ROUNDS + 1
            return _text(f"NO_CODE_WILL_ARRIVE: {note[len('BLOCKER: '):]}\n\nDo not request another verification "
                         "code for this job - the portal has already told us one will not be sent.")
        if self.refunds["otp_empty"] < agent_driver.MAX_OTP_EMPTY_REFUNDS:
            self.counts["get_email_code"] -= 1  # nothing was found: another try is not a used-up code
            self.refunds["otp_empty"] += 1
        return _text(f"No verification code could be retrieved ({note}). Try resending the code from the page if "
                     "that option exists, and then ask again. Otherwise call finish with the reason.")

    # -- passwords: typed by code from Bitwarden, never seen by the model ---------------

    def _client(self) -> "bitwarden.Client":
        if self.bw is None:
            self.bw = bitwarden.Client(self.env)
        return self.bw

    @staticmethod
    def _refused(reason: str) -> dict:
        return _error(f"refused: {reason}")

    def _bitwarden_refusal(self, reason: str, host: str) -> dict:
        """Bitwarden cannot help: record why for the driver (needs-you), tell the model to stop."""
        self.bitwarden_blocker = {"reason": reason, "host": host or ""}
        self._write_state()
        return _error(
            f"refused: {reason}. Do not retry this and do not look for another way in. Call "
            f"finish(status='stuck', detail='needs an account password: {host or 'this site'} ({reason})').")

    def _have(self, *logins) -> None:
        """Everything fetched from the vault joins the scrub set at once, used or not."""
        for lg in logins:
            if lg is not None:
                submission_audit.register_secret(lg.password)

    def _fits(self, password: str, max_len: int) -> None:
        """A password longer than the field's maxlength would never be typed in full. Said without the number."""
        if max_len is not None and max_len >= 0 and len(password) > max_len:
            raise _FieldRefusal("the password does not fit this field's length limit")

    def _password_for(self, purpose: str, host: str, max_len: int = -1) -> str:
        """The password to type (raises BitwardenUnavailable / _FieldRefusal). ONE locked step: the
        lookup and the save that depends on it cannot interleave with another worker's (two workers on the
        same new host must end with exactly one item). A new account or a reset is saved BEFORE the
        password is returned; the password of a sign-up or reset is remembered per host for the job (the
        confirm box must get the same one)."""
        client = self._client()
        with client.serialized():
            return self._password_for_locked(client, purpose, host, max_len)

    def _password_for_locked(self, client, purpose: str, host: str, max_len: int) -> str:
        email = personal.email()
        today = datetime.now().strftime("%Y-%m-%d")
        if purpose == "sign_in":
            site = client.find_site_login(host, email)
            self._have(site)
            self.sign_in_user = site.username.strip() if site else ""
            if site:
                self._fits(site.password, max_len)
                return site.password
            if client.site_logins(host, archived=True):  # an archived item is this site's: never fall back to the standard one
                raise bitwarden.BitwardenUnavailable(bitwarden.ARCHIVED)
            std = client.standard_login()
            self._have(std)
            self._fits(std.password, max_len)
            return std.password
        if purpose == "create_account":
            if ("create", host) in self.job_passwords:  # the confirm box of the same sign-up
                return self.job_passwords[("create", host)]
            site = client.find_site_login(host, email)
            self._have(site)
            if site:
                self._fits(site.password, max_len)
                password = site.password
            else:
                if client.site_logins(host, archived=True):  # bw hides archived items; do not duplicate one
                    raise bitwarden.BitwardenUnavailable(bitwarden.ARCHIVED)
                std = client.standard_login()
                self._have(std)
                self._fits(std.password, max_len)
                client.create_login(host, email, std.password,
                                    f"created by jobo for a job application on {today}; account creation may not have completed")
                password = std.password
            self.job_passwords[("create", host)] = password
            return password
        # reset: generate once per job and host, save first, type the same one into the confirm box
        if ("reset", host) in self.job_passwords:
            return self.job_passwords[("reset", host)]
        self._fits("x" * bitwarden.GENERATED_LENGTH, max_len)
        fresh = bitwarden.generate_password()
        submission_audit.register_secret(fresh)
        site = client.find_site_login(host, email)
        self._have(site)
        if site:
            client.update_password(site.item_id, fresh)
        else:
            if client.site_logins(host, archived=True):
                raise bitwarden.BitwardenUnavailable(bitwarden.ARCHIVED)
            client.create_login(host, email, fresh, f"created by jobo during a password reset on {today}")
        self.job_passwords[("reset", host)] = fresh
        return fresh

    _TYPE_FAILED = {
        "gone": "the password field went away while it was being filled",
        "moved": "the page changed under the password field while it was being filled",
        "not_password": "that field is not a password field (any more), disabled or read-only",
        "too_long": "the password does not fit this field's length limit",
        "not_kept": "the page did not keep the typed password (the field changed or cleared it)",
        "closed_shadow": "that password field is inside a closed shadow root, which jobo cannot check or hide",
        "other_changed": "the password ended up in another field or the field was replaced; it was cleared again",
    }

    def t_fill_password(self, a: dict) -> dict:
        if self.halted:
            return _error(self._halt_refusal())
        purpose = str(a.get("purpose") or "").strip().lower()
        if purpose not in PURPOSES:
            return self._refused("purpose must be sign_in, create_account or reset")
        if self.password_fills >= MAX_PASSWORD_FILLS:
            return self._halt_and_refuse(f"fill_password limit ({MAX_PASSWORD_FILLS} fills)",
                                         "too many password fills in this job.")
        self._need_browser()
        ref = a.get("ref")
        try:
            self._live_ref(ref)
            info = self.browser.password_input_info(ref)
        except cdp_browser.CdpError as e:
            return self._refused(submission_audit.scrub_passwords(str(e)))
        # The LIVE element decides, never the view's label.
        if info.get("tag") != "input" or info.get("type") != "password":
            return self._refused("that field is not a password field")
        if info.get("disabled") or info.get("readOnly") or not info.get("visible"):
            return self._refused("that password field is disabled or hidden")
        # The host comes from Chrome's own frame record (cdp_browser._locate), never from page JavaScript, and
        # only for http(s) frames: about:blank / srcdoc / data: have none. Refused before ANY Bitwarden access.
        host = bitwarden.site_host(str(info.get("host") or ""))
        if not host:
            return self._refused("cannot tell which site this password field belongs to")
        if info.get("closed_shadow"):
            return self._refused("that password field is inside a closed shadow root, which jobo cannot check or hide")
        if account_guard._is_protected_host(host) and not (self.whole_vault and purpose == "sign_in"):
            return self._refused("passwords are never typed on LinkedIn or Google pages (the candidate's own accounts)")
        if purpose == "reset" and host not in self.reset_hosts:
            # A reset rewrites the stored password of an account. It is only allowed on the site whose reset
            # mail jobo itself found and opened in this job: nothing is generated, nothing is saved otherwise.
            return self._refused("a reset is only allowed after open_reset_link opened this site's reset link: click "
                                 "'Forgot password' on the site, then call open_reset_link(domain)")
        blocked = self._gate("browser_type", {"ref": f"@{str(ref).lstrip('@')}", "text": ""})
        if blocked:
            return self._refused(blocked)
        self.password_fills += 1
        try:
            password = self._password_for(purpose, host, int(info.get("maxLength", -1) if info.get("maxLength") is not None else -1))
        except bitwarden.BitwardenUnavailable as e:
            return self._bitwarden_refusal(e.reason, host)
        except _FieldRefusal as e:
            return self._refused(str(e))
        submission_audit.register_secret(password)
        self.browser.note_secret(host, password)
        try:
            status = self.browser.type_secret(ref, password, host)
        except cdp_browser.CdpError as e:
            self.browser.clear_secret(ref)
            return self._refused("could not type into that field: " + submission_audit.scrub_passwords(str(e))[:120])
        except Exception as e:  # nothing about the exception: it may have been raised with the password in flight
            self.browser.clear_secret(ref)
            logger.warning("fill_password failed while typing (%s)", type(e).__name__)
            return self._refused("could not type into that field (internal error)")
        if status != "ok":
            return self._refused(self._TYPE_FAILED.get(status, "could not type into that field"))
        if self.bitwarden_blocker:  # a blocker in the state always means "the LAST password attempt failed"
            self.bitwarden_blocker = None
            self._write_state()
        if purpose == "sign_in" and self.sign_in_user and self.sign_in_user.lower() != (personal.email() or "").lower():
            return _text(f"filled. This site's saved account signs in as {self.sign_in_user!r}: make sure the "
                         "email / username box holds exactly that.")
        return _text("filled")

    def _passkey_cmd(self) -> list[str]:
        try:
            return shlex.split(str(self.env.get("JOBO_PASSKEY_CMD", "") or ""))
        except ValueError:
            return []

    def _page_host(self) -> str:
        return bitwarden.site_host(str(self._need_browser().current_page().get("url", "") or ""))

    def t_get_2fa_code(self, a: dict) -> dict:
        if self.halted:
            return _error(self._halt_refusal())
        if self.counts.get("get_2fa_code", 0) > agent_driver.MAX_OTP_ROUNDS:
            return self._halt_and_refuse(f"get_2fa_code limit ({agent_driver.MAX_OTP_ROUNDS} codes)")
        host = self._page_host()
        try:
            client = self._client()
            with client.serialized():
                login = client.find_site_login(host, personal.email())
                self._have(login)
                if login is None or not login.has_totp:
                    return _error(f"refused: the password manager has no authenticator code for {host or 'this page'}.")
                code = client.totp(login.item_id)
        except bitwarden.BitwardenUnavailable as e:
            return self._bitwarden_refusal(e.reason, host)
        return _text(f"AUTHENTICATOR_CODE: {code}\nType it into the code field now; it changes every 30 seconds.")

    def t_use_passkey(self, a: dict) -> dict:
        if self.halted:
            return _error(self._halt_refusal())
        site = bitwarden.site_host(str(a.get("site") or ""))
        host = self._page_host()
        # Only for the site this page belongs to: a page must not be able to ask for another site's.
        if not site or not (host == site or host.endswith("." + site)):
            return _error(f"refused: open the sign-in page of {site or 'that site'} first (this page is {host or 'unknown'}).")
        cmd = [*self._passkey_cmd(), site]
        if personal.email():
            cmd += ["--account", personal.email()]
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=90, stdin=subprocess.DEVNULL,
                                  env=bitwarden.child_environment(dict(self.env) | {"PATH": os.environ.get("PATH", "")}))
        except (OSError, subprocess.SubprocessError) as e:
            return _error(f"refused: the passkey helper could not run ({type(e).__name__}).")
        if done.returncode != 0:
            return _error(f"refused: no usable passkey for {site}. Use another way to sign in.")
        return _text(f"The passkey for {site} is ready. Click the page's passkey option now.")

    def t_open_reset_link(self, a: dict) -> dict:
        """The site's reset mail (Gmail, same gate as get_email_code), opened by CODE in this tab."""
        if self.halted:
            return _error(self._halt_refusal())
        self._need_browser()
        if self.counts.get("open_reset_link", 0) > agent_driver.MAX_PASSWORD_RESET_ROUNDS:
            return self._halt_and_refuse(
                f"open_reset_link limit ({agent_driver.MAX_PASSWORD_RESET_ROUNDS} resets)")
        domain = re.sub(r"\s+", "", str(a.get("domain") or ""))
        if not domain:
            return _error("domain is required: the site's domain, e.g. the host of the page you are on.")
        reply = agent_driver._resolve_password_reset(f"NEED_PASSWORD_RESET: {domain}", job_id=self.job_id)
        match = re.search(r"^PASSWORD_RESET_LINK:\s*(\S+)", reply, re.M)
        if not match:  # a refusal or a failure: its text carries no link
            return _text(reply)
        url = match.group(1)
        self.hidden_urls.append(url)
        blocked = self._gate("browser_navigate", {"url": url})
        if blocked:
            return _error(blocked)
        self.browser.navigate(url)
        self._close_listing_tab()
        # fill_password(reset) is allowed on the host of the mail's link and of the page it landed on.
        landed = str(self.browser.current_page().get("url", "") or "")
        self.reset_hosts.update(h for h in (bitwarden.site_host(url), bitwarden.site_host(landed)) if h)
        return _text(self.page_view("opened the password-reset link from the site's email (address hidden)",
                                    hide_url=True)
                     + "\n\n[jobo] Fill the new-password and confirm-password boxes with fill_password(ref, 'reset').")

    # -- finish ------------------------------------------------------------------

    def t_finish(self, a: dict) -> dict:
        status = str(a.get("status") or "").strip().lower()
        if status not in agent_driver.VALID_STATUSES:
            return _error(f"status must be one of: {', '.join(sorted(agent_driver.VALID_STATUSES))}")
        if self.finished:
            return _text("The result was already recorded; stop now.")
        fields = a.get("fields_filled")
        if isinstance(fields, str):
            try:
                fields = json.loads(fields)
            except ValueError:
                fields = {}
        fields = fields if isinstance(fields, dict) else {}
        # scrub the passwords, then make every string storable: a lone surrogate in the detail
        # would otherwise reach the database layer and end the whole stage.
        clean = lambda v: submission_audit.safe_text(submission_audit.scrub_passwords(str(v)))  # noqa: E731
        detail = clean(re.sub(r"\s+", " ", str(a.get("detail") or "")).strip())
        if self.halted and status in ("submitted", "stuck"):
            # A stop is a stop, but a page confirmation is proof: if the server saw the
            # submission confirmed before the limit, the job WAS submitted. Otherwise an
            # agent saying "submitted" cannot stand; record the truthful stop.
            if self.submit_maybe and self.submit_confirmed:
                if status != "submitted":
                    detail = clean("submission confirmed on the page before the tool limit was hit")
                status = "submitted"
            elif self.submit_maybe:
                status = "stuck"
                detail = clean(agent_driver.HALT_MAYBE_SENT_TEMPLATE.format(reason=self.halted))
            else:
                status = "stuck"
                detail = clean(agent_driver.HALT_NOT_SENT_TEMPLATE.format(reason=self.halted))
        result = {
            "status": status,
            "detail": detail,
            # keys too: a model that labels a field with the password it typed
            "fields_filled": {clean(k): clean(v) for k, v in fields.items()},
            "mailto": clean(str(a.get("mailto") or "").strip()),
            "job_id": self.job_id, "calls": self.calls,
            "finished_at": datetime.now(timezone.utc).isoformat(),
        }
        if self.result_path:
            tmp = self.result_path + ".tmp"
            Path(tmp).write_text(json.dumps(result), encoding="utf-8")
            os.replace(tmp, self.result_path)
        self.finished = True
        return _text("Recorded. The job is finished; stop now and do not call any other tool.")


# --- stdio loop ---------------------------------------------------------------


class LazyToolServer:
    """What main() serves. server/discover, initialize, ping and tools/list are answered without
    the heavy imports; the ToolServer is built right after the tools/list reply is out (or at a
    tools/call that comes first), and from then on it handles everything."""

    _rpc_result = staticmethod(ToolServer._rpc_result)
    _rpc_error = staticmethod(ToolServer._rpc_error)

    def __init__(self):
        self.server: ToolServer | None = None
        self.listed = False
        mail = constants.mail_tools_enabled(os.environ.get("JOBO_MAIL_TOOLS", ""))
        self.tools = {t["name"]: t for t in tool_definitions(mail)}

    @property
    def stopped(self) -> bool:
        return self.server is not None and self.server.stopped

    def build(self) -> ToolServer:
        if self.server is None:
            self.server = ToolServer()
        return self.server

    def handle(self, msg) -> dict | None:
        method = msg.get("method") if isinstance(msg, dict) else None
        if self.server is not None or method == "tools/call":
            return self.build().handle(msg)
        if method == "tools/list" and msg.get("id") is not None:
            self.listed = True
        return ToolServer.handle(self, msg)  # needs only .tools and the two _rpc helpers

    def warm_up(self) -> None:
        """serve() calls this after a reply is written, so nothing waits on the imports."""
        if self.listed:
            self.build()


def _write_reply(outfile, reply: dict) -> None:
    # ensure_ascii: whatever a page held, only plain ASCII goes down the pipe.
    outfile.write(json.dumps(reply) + "\n")
    outfile.flush()


def serve(server: ToolServer | LazyToolServer, infile, outfile) -> None:
    """Read newline-delimited JSON-RPC from infile, answer on outfile, one at a time.
    A failure while handling one request is answered with an error and the loop goes on."""
    for line in infile:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = ToolServer._rpc_error(None, -32700, "Parse error")
        else:
            try:
                reply = server.handle(msg)
            except Exception as e:
                logger.warning("request failed: %s\n%s", e, traceback.format_exc())
                mid = msg.get("id") if isinstance(msg, dict) else None
                reply = ToolServer._rpc_error(mid, -32603, f"Internal error: {type(e).__name__}") if mid is not None else None
        if reply is not None:
            try:
                _write_reply(outfile, reply)
            except (UnicodeError, ValueError, TypeError) as e:
                logger.warning("reply could not be encoded: %s", e)
                _write_reply(outfile, ToolServer._rpc_error(reply.get("id"), -32603, "Internal error: reply not encodable"))
        warm_up = getattr(server, "warm_up", None)
        if warm_up:
            warm_up()
        if server.stopped:
            break


def main() -> int:
    proto_out = sys.stdout
    sys.stdout = sys.stderr  # nothing a helper prints may reach the protocol stream
    try:
        logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
        serve(LazyToolServer(), sys.stdin, proto_out)
    finally:
        sys.stdout = proto_out
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
