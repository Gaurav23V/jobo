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
  get_email_code  (only when JOBO_MAIL_TOOLS=1)                     emailed codes
  finish                                                            the verdict

reset_password is NOT offered: agent_driver._resolve_password_reset returns the
account password to the model. Field replies can leak the standard password too
(agent_driver._enforce_account_password), so every tool that could type into a
password field refuses it first. Every reply goes through
submission_audit.scrub_passwords as a last line of defence.

The browser tools wrap module4/cdp_browser.py. The numbered-field / upload / click /
slider tools wrap the SAME agent_driver._resolve_* handlers the Hermes runner uses,
through a small adapter that builds the old NEED_* line, so their behaviour is
unchanged. The guards of hermes_plugin/jobo-browser (account, captcha, resume,
workday, made-up values) are loaded by path and run before each action.

Configuration comes from the environment the driver puts in the MCP config:
  JOBO_TOOL_CDP_URL        http://127.0.0.1:<port> of this job's Chrome
  JOBO_TOOL_JOB_ID         job id
  JOBO_TOOL_RESUME / _COVER  upload copies named for the job (upload_names.prepare)
  JOBO_TOOL_RESULT         file finish() writes
  JOBO_TOOL_STATE          file rewritten after every call (counters, flags)
  JOBO_TOOL_SOURCE_URL / _COMPANY / JOBO_TOOL_LOG / JOBO_TOOL_MAX_CALLS
  JOBO_RESUME_GUARD_FILE   the resume guard's state file (as in agent_driver)
  JOBO_MAIL_TOOLS=1        offer get_email_code
"""

from __future__ import annotations

import base64
import importlib.util
import json
import logging
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from module4 import agent_driver, cdp_browser, easy_apply, submission_audit  # noqa: E402

logger = logging.getLogger("jobo.tool_server")

SERVER_NAME = "jobo-apply-tools"
SERVER_VERSION = "1"
PLUGIN_DIR = REPO / "hermes_plugin" / "jobo-browser"
DEFAULT_MAX_CALLS = 400
# Replies are cut here (view_page(full=true) may be longer, see MAX_FULL_CHARS).
MAX_REPLY_CHARS = 24000
MAX_FULL_CHARS = 60000

# Per-tool call caps are the agent_driver constants (MAX_UPLOAD_ROUNDS, MAX_CLICK_ROUNDS,
# MAX_SLIDER_ROUNDS, MAX_FIELD_LIST_ROUNDS, MAX_FIELD_ROUNDS, MAX_OTP_ROUNDS), so the two
# runners enforce the same limits; JOBO_TOOL_MAX_CALLS caps the job's calls overall.
# Tools that put input into the page. A flagged captcha wall refuses all of them.
INPUT_TOOLS = {"click", "type_text", "press_key", "set_field", "upload_file", "click_button",
               "solve_slider", "get_email_code"}


def _load_plugin(name: str):
    spec = importlib.util.spec_from_file_location(f"jobo_tool_{name}", PLUGIN_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


account_guard = _load_plugin("account_guard")
captcha_guard = _load_plugin("captcha_guard")
workday_guard = _load_plugin("workday_guard")
fact_guard = _load_plugin("fact_guard")
snapshot_filter = _load_plugin("snapshot_filter")
tab_keeper = _load_plugin("tab_keeper")
resume_guard = easy_apply.guard  # the one module the driver-side gates already use

# --- NEED_* wording -> tool wording --------------------------------------------

_TOOL_FOR = {
    "FIELDS": "list_fields", "FIELD": "set_field", "UPLOAD": "upload_file", "CLICK": "click_button",
    "SLIDER": "solve_slider", "OTP": "get_email_code",
    "PASSWORD_RESET": "(no password-reset tool exists; finish with status 'stuck' naming the site)",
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


def _text(msg: str) -> dict:
    return {"content": [{"type": "text", "text": msg}], "isError": False}


def _error(msg: str) -> dict:
    return {"content": [{"type": "text", "text": msg}], "isError": True}


def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or []}


_STR = {"type": "string"}


def tool_definitions(mail_tools: bool) -> list[dict]:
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
    if mail_tools:
        tools.append({
            "name": "get_email_code",
            "description": ("Fetch the verification code (or sign-in link) just emailed to the candidate. Trigger the "
                            "site's 'send code' control FIRST. sender_domain is the site that sends it."),
            "inputSchema": _schema({"sender_domain": _STR, "subject_hint": _STR}, ["sender_domain"])})
    tools.append({
        "name": "finish",
        "description": ("Report the final result. Call exactly once, last. status is the verdict, detail one short "
                        "specific sentence, fields_filled maps every form field label you filled to its value, "
                        "mailto the full mailto: link for status email_apply."),
        "inputSchema": _schema({
            "status": {"type": "string", "enum": sorted(agent_driver.VALID_STATUSES)},
            "detail": _STR,
            "fields_filled": {"type": "object", "additionalProperties": True},
            "mailto": _STR}, ["status", "detail"])})
    return tools


class ToolServer:
    """State and handlers of one job's tool server (one instance per process)."""

    def __init__(self, env: dict | None = None, browser=None):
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
        self.max_calls = int(env.get("JOBO_TOOL_MAX_CALLS", "") or DEFAULT_MAX_CALLS)
        self.mail_tools = env.get("JOBO_MAIL_TOOLS", "").strip() == "1"
        # The plugin's guards read these (they were written for a Hermes process).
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
        self.submit_like = 0
        self.captcha: dict = {"active": False, "kind": "", "host": "", "seen": False}
        self.field_failures: dict[str, int] = {}
        self.fields_set: set[str] = set()
        self.refunds = {"new_field": 0, "stale": 0, "already": 0, "resume": 0}
        self.auto_relists = 0
        self.extra_steps = 0
        self.extra_sec = 0
        self.account_extra = False
        self.long_form_extra = False
        self.otp_codes: set[str] = set()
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
        self.tools = {t["name"]: t for t in tool_definitions(self.mail_tools)}
        self._write_state()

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
            if name not in self.tools:
                return self._rpc_error(mid, -32602, f"Unknown tool: {name}")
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
        started = time.monotonic()
        try:
            if self.finished and name != "finish":
                result = _error("The job is already finished (finish was called). Stop now.")
            elif self.calls > self.max_calls and name != "finish":
                result = _error(f"Tool-call limit reached ({self.max_calls} calls). Call finish now "
                                "with the status that fits what you have done.")
            elif name in INPUT_TOOLS and self.captcha["active"]:
                result = _error(self._captcha_refusal())
            else:
                result = getattr(self, f"t_{name}")(args)
        except cdp_browser.CdpError as e:
            result = _error(str(e))
        except Exception as e:  # a tool bug must not kill the server loop
            logger.warning("tool %s raised: %s\n%s", name, e, traceback.format_exc())
            result = _error(f"{name} failed: {type(e).__name__}: {e}")
        result = self._finalize(result)
        self._log(name, args, result, time.monotonic() - started)
        self._maybe_grant_account_budget()
        self._write_state()
        return result

    def _finalize(self, result: dict) -> dict:
        for item in result.get("content", []):
            if item.get("type") == "text":
                text = submission_audit.scrub_passwords(tool_words(str(item.get("text", ""))))
                limit = MAX_FULL_CHARS if len(text) > MAX_REPLY_CHARS and "[full view]" in text[:80] else MAX_REPLY_CHARS
                if len(text) > limit:
                    text = text[:limit] + f"\n[... reply cut at {limit} characters ...]"
                item["text"] = text
        return result

    def _log(self, name: str, args: dict, result: dict, secs: float) -> None:
        if not self.log_path:
            return
        try:
            shown = submission_audit.scrub_passwords(json.dumps(args, ensure_ascii=False))[:300]
            first = next((i.get("text", "") for i in result.get("content", []) if i.get("type") == "text"), "[image]")
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} call#{self.calls} {name} {shown} "
                         f"({secs:.1f}s{' ERROR' if result.get('isError') else ''})\n"
                         f"    -> {' '.join(first.split())[:240]}\n")
        except OSError:
            pass

    # -- state file the driver reads -----------------------------------------

    def snapshot_state(self) -> dict:
        job = agent_driver._JOB
        return {
            "job_id": self.job_id, "calls": self.calls, "tool_counts": dict(self.counts),
            "finished": self.finished, "submit_like_clicks": self.submit_like,
            "captcha": dict(self.captcha), "extra_steps": self.extra_steps, "extra_sec": self.extra_sec,
            "last_url": self.last_url,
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
        except OSError as e:
            logger.warning("could not write the tool state file: %s", e)

    # -- guards ----------------------------------------------------------------

    @staticmethod
    def _ref_name(ref: str) -> str:
        return account_guard._REF_NAMES.get(str(ref or "").lstrip("@"), "")

    def _gate(self, hermes_tool: str, hermes_args: dict) -> str | None:
        """The jobo-browser plugin's pre_tool_call guards, in the plugin's order.

        Raw browser_type is excluded: account_guard's reply to a password-shaped
        value names the standard password, and this runner never shows it."""
        try:
            checks = []
            if hermes_tool != "browser_type":
                checks.append(lambda: account_guard.check_tool_call(hermes_tool, hermes_args))
            checks += [
                lambda: captcha_guard.check_tool_call(hermes_tool, hermes_args),
                lambda: resume_guard.check_tool_call(hermes_tool, hermes_args, self._ref_name),
                lambda: workday_guard.check_tool_call(hermes_tool, hermes_args, self._ref_name),
                lambda: fact_guard.check_tool_call(hermes_tool, hermes_args, self._ref_name),
            ]
            for check in checks:
                message = check()
                if message:
                    logger.warning("guard blocked %s: %s", hermes_tool, message[:100])
                    return message
        except Exception as e:  # fail open, like the plugin: a guard bug must not break every tool
            logger.warning("guard skipped for %s: %s", hermes_tool, e)
        return None

    def _captcha_refusal(self) -> str:
        c = self.captcha
        return (f"REFUSED: a {c.get('kind') or 'captcha'} wall is flagged on this page"
                f"{' (' + c['host'] + ')' if c.get('host') else ''}. No input is accepted until the page "
                "changes: open a different page with open_url, or call finish. A bot wall is never solved "
                "or dragged; report it (finish status captcha_failed, or captcha_wall when the page notice "
                "says so).")

    def _observe(self, snap) -> list[str]:
        """Feed a page view to the plugin's observers; return the notices to show."""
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

    def page_view(self, head: str = "", *, full: bool = False) -> str:
        snap = self.browser.snapshot(full=full)
        notices = self._observe(snap)
        body = snap.text
        if not full and len(body) >= snapshot_filter.MIN_FILTER_CHARS:
            reduced = snapshot_filter.filter_snapshot(body).replace(
                snapshot_filter.MARKER,
                "[jobo: form view - interactive elements, headings and status text only. "
                "Call view_page(full=true) to read the page's full text.]")
            if len(reduced) < len(body):
                body = reduced
        parts = []
        if head:
            parts.append(head)
        for note in self.browser.take_dialogs():
            parts.append(f"[jobo: a page dialog was accepted automatically: {note}]")
        parts.append(f"[page] {snap.title or '(no title)'} | {snap.url}")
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
        return _text(self.page_view(full=bool(a.get("full"))))

    def _form_activity(self) -> bool:
        """Has the agent put anything into a form yet (typed, set, uploaded)?"""
        return any(self.counts.get(n) for n in ("type_text", "set_field", "upload_file"))

    def _is_submit_like(self, label: str) -> bool:
        """Could a click on `label` send the application? Recorded so that a model
        switch after a quota error never re-runs a job that may have been sent.
        A bare "Apply" only counts once the form has been touched: on a listing
        page it just opens the form."""
        if re.search(r"^\s*$|\bsubmit\b|\bsend\b|\bfinish\b", label or "", re.I):
            return True
        return bool(agent_driver._SUBMITISH_CLICK_RE.search(label or "")) and self._form_activity()

    def _ref_label(self, ref) -> tuple[str, str]:
        info = self.browser.ref_info(ref)
        return info["role"], info["name"]

    def t_click(self, a: dict) -> dict:
        self._need_browser()
        ref = a.get("ref")
        role, label = self._ref_label(ref)  # raises StaleRef for a stale/unknown ref
        blocked = self._gate("browser_click", {"ref": f"@{str(ref).lstrip('@')}"})
        if blocked:
            return _error(blocked)
        if self._is_submit_like(label):
            self.submit_like += 1
            self._write_state()  # recorded BEFORE the click: a crash mid-click still counts
        note = self.browser.click(ref)
        self._close_listing_tab()
        return _text(self.page_view(f"clicked {role} {label!r}" + (f" ({note})" if note else "")))

    def _password_refusal(self, ref, text: str) -> str:
        info = self.browser.node_info(ref)
        label = info.get("label", "")
        kind = "password" if info.get("type") == "password" else (info.get("type") or "text")
        if agent_driver._is_password_field(kind, label) and not re.search(r"forgot|reset|show|hide|strength", label, re.I):
            return ("REFUSED: that is a password field. This runner has no account password to type, and you "
                    "must never invent one. If the site needs sign-in or an account, call finish with "
                    "status 'stuck' and detail 'needs an account password: <site>'.")
        known = submission_audit._known_passwords()
        if text and (text in known or account_guard._looks_invented_password(text)):
            return ("REFUSED: that value looks like a password, and passwords are never typed by you. If this "
                    "is not a password field, type the value from the candidate facts instead; if the site needs "
                    "an account, finish with status 'stuck' and detail 'needs an account password: <site>'.")
        return ""

    def t_type_text(self, a: dict) -> dict:
        self._need_browser()
        ref, text = a.get("ref"), str(a.get("text") if a.get("text") is not None else "")
        self.browser.ref_info(ref)
        refused = self._password_refusal(ref, text)
        if refused:
            return _error(refused)
        blocked = self._gate("browser_type", {"ref": f"@{str(ref).lstrip('@')}", "text": text})
        if blocked:
            return _error(blocked)
        role, label = self._ref_label(ref)
        return _text(f"{self.browser.type_text(ref, text)} ({role} {label!r})")

    def t_press_key(self, a: dict) -> dict:
        self._need_browser()
        key = str(a.get("key") or "")
        blocked = self._gate("browser_press", {"key": key})
        if blocked:
            return _error(blocked)
        if key.strip().lower() in ("enter", "return", "numpadenter") and self._form_activity():
            self.submit_like += 1
            self._write_state()
        self.browser.press(key)
        self._close_listing_tab()
        return _text(self.page_view(f"pressed {key}"))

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
        if self.counts.get("list_fields", 0) > agent_driver.MAX_FIELD_LIST_ROUNDS:
            return _error("No further field listings can be provided for this job (request limit reached). "
                          "Fill the remaining fields with the numbers you already have, or call finish now.")
        start = max(1, int(a.get("start") or 1))
        listing = agent_driver._resolve_fields_listing(cdp_url=self.cdp_url, job_id=self.job_id, start=start)
        return _text(listing + self._long_form_note(listing))

    def t_set_field(self, a: dict) -> dict:
        try:
            number = int(a.get("number"))
        except (TypeError, ValueError):
            return _error("number must be the control's number from list_fields.")
        value = re.sub(r"\s*\r?\n\s*", " ", str(a.get("value") if a.get("value") is not None else "")).strip()
        from module4 import form_filler

        listed = form_filler.listed_field(self.cdp_url, number)
        if listed:
            kind, label = listed
            if agent_driver._is_password_field(kind, label) and not re.search(r"forgot|reset link|strength", label, re.I):
                return _error("REFUSED: that is a password field. This runner has no account password to type, "
                              "and you must never invent one. If the site needs sign-in or an account, call "
                              "finish with status 'stuck' and detail 'needs an account password: <site>'.")
        if value and value in submission_audit._known_passwords():
            return _error("REFUSED: that value is an account password; passwords are never typed by you.")
        if self.field_rounds >= agent_driver.MAX_FIELD_ROUNDS:
            return _error("No further field-set requests can be performed for this job (request limit reached). "
                          "Fill any remaining fields yourself, or call finish now.")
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
        kind = str(a.get("kind") or "resume").strip().lower()
        if kind not in ("resume", "cover"):
            return _error("kind must be 'resume' or 'cover'.")
        if self.upload_rounds >= agent_driver.MAX_UPLOAD_ROUNDS:
            return _error("No further file uploads can be performed for this job (request limit reached). "
                          "Continue with the remaining fields, or call finish now.")
        self.upload_rounds += 1
        hint = re.sub(r"\s+", " ", str(a.get("hint") or "")).strip()
        line = f"NEED_UPLOAD: {kind}" + (f" | {hint}" if hint else "")
        reply = agent_driver._resolve_upload(line, cdp_url=self.cdp_url, resume_path=self.resume_path,
                                             cover_path=self.cover_path, job_id=self.job_id)
        if reply.startswith(agent_driver.UPLOAD_ALREADY_PREFIX) and self.refunds["already"] < agent_driver.MAX_ALREADY_REFUNDS:
            self.upload_rounds -= 1
            self.refunds["already"] += 1
        return _text(reply)

    def t_click_button(self, a: dict) -> dict:
        label = re.sub(r"\s+", " ", str(a.get("label") or "")).strip()
        if self.click_rounds >= agent_driver.MAX_CLICK_ROUNDS:
            return _error("No further clicks of this kind can be performed for this job (request limit "
                          "reached). Call finish now.")
        self.click_rounds += 1
        if self._is_submit_like(label):
            self.submit_like += 1
            self._write_state()  # before the click: a crash mid-click still counts
        reply = agent_driver._resolve_click(f"NEED_CLICK: {label}", cdp_url=self.cdp_url, job_id=self.job_id)
        if "Submit refused" in reply and self.refunds["resume"] < agent_driver.MAX_RESUME_REFUSALS:
            self.click_rounds -= 1
            self.refunds["resume"] += 1
            self.submit_like = max(0, self.submit_like - 1)  # refused: no click was sent
        if agent_driver._ACCOUNT_SETUP_CLICK.search(label):
            reply += self._grant_account_budget()
        self._close_listing_tab()
        return _text(reply)

    def t_solve_slider(self, a: dict) -> dict:
        if self.counts.get("solve_slider", 0) > agent_driver.MAX_SLIDER_ROUNDS:
            return _error("No further slider solves can be performed for this job (request limit reached). "
                          "Do not drag the slider yourself; finish with captcha_failed if it is not verified.")
        return _text(agent_driver._resolve_slider(cdp_url=self.cdp_url, job_id=self.job_id))

    def t_get_email_code(self, a: dict) -> dict:
        if self.counts.get("get_email_code", 0) > agent_driver.MAX_OTP_ROUNDS:
            return _error("No further verification codes can be retrieved for this job (request limit reached). "
                          "If you cannot proceed, call finish with the reason.")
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
        return _text(f"No verification code could be retrieved ({note}). Try resending the code from the page if "
                     "that option exists, and then ask again. Otherwise call finish with the reason.")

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
        result = {
            "status": status,
            "detail": submission_audit.scrub_passwords(re.sub(r"\s+", " ", str(a.get("detail") or "")).strip()),
            "fields_filled": {str(k): submission_audit.scrub_passwords(str(v)) for k, v in fields.items()},
            "mailto": str(a.get("mailto") or "").strip(),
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


def serve(server: ToolServer, infile, outfile) -> None:
    """Read newline-delimited JSON-RPC from infile, answer on outfile, one at a time."""
    for line in infile:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = ToolServer._rpc_error(None, -32700, "Parse error")
        else:
            reply = server.handle(msg)
        if reply is not None:
            outfile.write(json.dumps(reply, ensure_ascii=False) + "\n")
            outfile.flush()


def main() -> int:
    proto_out = sys.stdout
    sys.stdout = sys.stderr  # nothing a helper prints may reach the protocol stream
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
    serve(ToolServer(), sys.stdin, proto_out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
