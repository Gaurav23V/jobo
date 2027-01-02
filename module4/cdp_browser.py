"""A small browser layer over the Chrome DevTools Protocol for the OpenCode tool server.

What it gives the model (module4/tool_server.py wraps these as MCP tools):

  * snapshot(): the page's accessibility tree as `- role "name" [ref=eN]` lines,
    the line shape module4/guards (snapshot_filter and the guards) read, so
    that code is reused as it is.
  * VERSIONED refs: every snapshot hands out new numbers (e12, e13, ...). A ref
    from an older snapshot is refused as stale instead of silently acting on a
    different control after the page re-rendered.
  * real mouse clicks (Input.dispatchMouseEvent at the element's box, after
    scrolling it into view and hit-testing that nothing covers it), typing with
    Input.insertText, key presses, wheel scrolls, JPEG screenshots.
  * following a tab the page opened (LinkedIn's "Apply on company website"),
    and closing the job's listing tab once the agent is elsewhere.

Out of scope: cross-origin iframes (their content is another CDP target; the
numbered-field / upload helpers in form_filler.py and uploader.py already walk
frame targets themselves).

Nothing here knows about jobs, guards or passwords; that is tool_server.py.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from module4 import submission_audit
from module4.bitwarden import site_host as bitwarden_site_host
from policy import quiet_browser
from urllib.parse import urlsplit


def web_host(url: str) -> str:
    """The site host of an http(s) URL, '' for anything else (about:blank, about:srcdoc, data:, blob:, ...)."""
    try:
        if urlsplit(str(url or "").strip()).scheme.lower() not in ("http", "https"):
            return ""
    except ValueError:
        return ""
    return bitwarden_site_host(url)

try:  # websocket-client is a project dependency
    import websocket
except ImportError:  # pragma: no cover
    websocket = None

CALL_TIMEOUT_SEC = 30.0
# Cap for one rendered view; a longer page is cut with a note saying so.
MAX_VIEW_CHARS = 60000


logger = logging.getLogger("jobo.cdp_browser")


class CdpError(RuntimeError):
    """A CDP call or an action failed; the message is meant for the model."""


class StaleRef(CdpError):
    """The ref belongs to an older snapshot or no longer exists on the page."""


# --- one websocket to one page target ---------------------------------------


class Session:
    """Synchronous CDP client for one page target. Accepts JS dialogs."""

    def __init__(self, ws_url: str, timeout: float = CALL_TIMEOUT_SEC):
        if websocket is None:  # pragma: no cover
            raise CdpError("websocket-client is not installed")
        self.timeout = timeout
        # Chromium rejects a browser-style Origin header unless launched with
        # --remote-allow-origins; real CDP clients send none.
        self.ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)
        self._id = 0
        self._dialog_id = 1_000_000
        self.dialogs: list[str] = []
        # Set when the websocket dropped or timed out: Browser._s() then opens a new
        # one instead of failing every later call on a closed socket.
        self.dead = False
        self.call("Page.enable")

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass

    def _event(self, msg: dict) -> None:
        if msg.get("method") == "Page.javascriptDialogOpening":
            params = msg.get("params") or {}
            self.dialogs.append(f"{params.get('type', 'dialog')}: {params.get('message', '')}"[:200])
            self._dialog_id += 1
            # Accept, never dismiss: a confirm() raised by resume autofill asks
            # "overwrite the fields?" and the page's JS thread is blocked until
            # somebody answers.
            self.ws.send(json.dumps({"id": self._dialog_id, "method": "Page.handleJavaScriptDialog",
                                     "params": {"accept": True}}))

    def call(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
        self._id += 1
        mid = self._id
        try:
            self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        except (websocket.WebSocketException, OSError) as e:
            self.dead = True
            raise CdpError(f"browser connection lost during {method} ({e})") from None
        deadline = time.monotonic() + (timeout or self.timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.dead = True
                raise CdpError(f"{method} timed out")
            self.ws.settimeout(remaining)
            try:
                raw = self.ws.recv()
            except websocket.WebSocketTimeoutException:
                self.dead = True  # a late reply would be mistaken for the next call's
                raise CdpError(f"{method} timed out") from None
            except (websocket.WebSocketConnectionClosedException, OSError) as e:
                self.dead = True
                raise CdpError(f"browser connection lost during {method} ({e})") from None
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if "id" not in msg:
                self._event(msg)
                continue
            if msg["id"] != mid:
                continue
            if "error" in msg:
                raise CdpError(f"{method}: {(msg['error'] or {}).get('message', 'error')}")
            return msg.get("result") or {}

    def evaluate(self, expression: str, timeout: float | None = None):
        r = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                           "awaitPromise": True}, timeout=timeout)
        if r.get("exceptionDetails"):
            raise CdpError("page script failed: " + json.dumps(r["exceptionDetails"])[:200])
        return (r.get("result") or {}).get("value")


# --- accessibility tree -> text ----------------------------------------------

_REF_ROLES = {
    "button", "link", "textbox", "searchbox", "combobox", "checkbox", "radio", "switch",
    "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "slider", "spinbutton",
    "listbox", "treeitem", "option", "PopUpButton", "DisclosureTriangle", "ComboBoxSelect",
}
_STRUCTURE_ROLES = {
    "heading", "dialog", "alertdialog", "alert", "status", "group", "radiogroup",
    "tablist", "form", "Iframe", "iframe", "main", "navigation", "banner", "region",
    "list", "table", "img", "image", "separator",
}
_SKIP_ROLES = {"none", "presentation", "InlineTextBox", "LineBreak", "RootWebArea", "WebArea",
               "ListMarker", "generic", "Section"}
_TEXT_ROLES = {"StaticText", "paragraph", "LabelText", "text"}
_MASK_CHARS = set("\u2022\u25cf")  # what a password box's AX value is drawn with
_FLAG_PROPS = ("checked", "disabled", "required", "invalid", "expanded", "selected", "readonly")
_HOLDS_TEXT = {"button", "link", "heading", "option", "tab", "menuitem", "checkbox", "radio",
               "LabelText", "label", "cell", "listitem"}


def _clean(text: str, limit: int = 300) -> str:
    # Scrub the RAW text first: once quotes are swapped and whitespace is collapsed, a password with a
    # `"` or a double space no longer matches itself (and a cut at `limit` would leave a prefix).
    text = submission_audit.scrub_passwords(str(text or ""))
    text = re.sub(r"\s+", " ", str(text or "")).strip().replace('"', "'")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _prop(node: dict, name: str):
    for p in node.get("properties") or []:
        if p.get("name") == name:
            return (p.get("value") or {}).get("value")
    return None


@dataclass
class Snapshot:
    text: str
    refs: dict[int, dict] = field(default_factory=dict)  # number -> {backend, role, name}
    url: str = ""
    title: str = ""


def render_ax_tree(nodes: list[dict], first_ref: int, *, full: bool = False, secret=frozenset()) -> Snapshot:
    """Accessibility nodes (Accessibility.getFullAXTree) -> `- role "name" [ref=eN]` lines."""
    by_id = {n["nodeId"]: n for n in nodes}
    if not nodes:
        return Snapshot("")
    lines: list[str] = []
    refs: dict[int, dict] = {}
    counter = first_ref
    last_texts: list[str] = []  # name and value of the line emitted just before

    def walk(nid: str, parent_name: str, parent_role: str, in_native_popup: bool) -> None:
        nonlocal counter
        node = by_id.get(nid)
        if node is None:
            return
        role = str((node.get("role") or {}).get("value") or "")
        name = _clean((node.get("name") or {}).get("value") or "")
        child_name, child_role, popup = parent_name, parent_role, in_native_popup
        if not node.get("ignored") and role not in _SKIP_ROLES:
            value = (node.get("value") or {}).get("value")
            flags = []
            for pname in _FLAG_PROPS:
                pv = _prop(node, pname)
                if pv in (True, "true", "mixed"):
                    flags.append(pname if pv != "mixed" else f"{pname}=mixed")
            if role == "MenuListPopup":
                popup = True
            elif role in _REF_ROLES:
                backend = node.get("backendDOMNodeId")
                native_option = role == "option" and (in_native_popup or parent_role == "combobox")
                if backend is not None and not native_option:
                    refs[counter] = {"backend": backend, "role": role, "name": name}
                    line = f'- {role} "{name}" [ref=e{counter}]'
                    counter += 1
                else:
                    line = f'- {role} "{name}"'
                for fl in flags:
                    line += f" [{fl}]"
                if role == "link":
                    href = _prop(node, "url")
                    if href and (full or str(href).lower().startswith("mailto:")):
                        line += f" [url={_clean(href, 200)}]"
                # A password box. Chrome does not always set `protected`; it shows the value as a run
                # of bullets, whose COUNT is the password's length: never print that either.
                # `secret`: backend ids of every element fill_password filled, masked whatever their type is NOW
                # (a site's "show password" toggle flips type=password to text and the value would be shown).
                protected = (_prop(node, "protected") in (True, "true") or backend in secret or (
                    isinstance(value, str) and value != "" and set(value) <= _MASK_CHARS))
                if (value not in (None, "") and not protected
                        and role in ("textbox", "searchbox", "combobox", "spinbutton", "slider")):
                    line += f": {_clean(value, 120)}"
                lines.append(line)
                last_texts[:] = [name, _clean(value, 120) if value else ""]
                child_name, child_role = name, role
            elif role in _TEXT_ROLES:
                if name and name not in last_texts and not (
                        parent_role in _HOLDS_TEXT and (name in parent_name or parent_name in name)):
                    lines.append(f'- {"StaticText" if role == "StaticText" else role} "{name}"')
            elif role in _STRUCTURE_ROLES:
                level = _prop(node, "level")
                if name or role in ("dialog", "alertdialog", "alert"):
                    line = f'- {role} "{name}"'
                    if level:
                        line += f" [level={level}]"
                    lines.append(line)
                child_name, child_role = name or parent_name, role
            elif name and role in _HOLDS_TEXT:
                lines.append(f'- {role} "{name}"')
                child_name, child_role = name, role
        for cid in node.get("childIds") or []:
            walk(cid, child_name, child_role, popup)

    walk(nodes[0]["nodeId"], "", "", False)
    return Snapshot("\n".join(lines), refs)


# --- the browser ---------------------------------------------------------------

_KEYS = {
    "enter": ("Enter", "Enter", 13, "\r"), "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""), "escape": ("Escape", "Escape", 27, ""),
    "esc": ("Escape", "Escape", 27, ""), "backspace": ("Backspace", "Backspace", 8, ""),
    "delete": ("Delete", "Delete", 46, ""), "space": (" ", "Space", 32, " "),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, ""), "arrowup": ("ArrowUp", "ArrowUp", 38, ""),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, ""), "arrowright": ("ArrowRight", "ArrowRight", 39, ""),
    "pagedown": ("PageDown", "PageDown", 34, ""), "pageup": ("PageUp", "PageUp", 33, ""),
    "home": ("Home", "Home", 36, ""), "end": ("End", "End", 35, ""),
}

_NODE_INFO_JS = """function() {
  const tag = this.tagName ? this.tagName.toLowerCase() : '';
  return {tag, type: (this.type || '').toLowerCase(), ce: !!this.isContentEditable,
          name: this.name || '', id: this.id || '', autocomplete: this.autocomplete || '',
          readOnly: !!this.readOnly, disabled: !!this.disabled};
}"""
_HIT_TEST_JS = """function(x, y) {
  const h = document.elementFromPoint(x, y);
  if (!h) return 'nothing is at that point (off screen?)';
  if (this === h || this.contains(h) || h.contains(this)) return '';
  const l = this.closest && this.closest('label');
  if (l && (l === h || l.contains(h))) return '';
  const cls = (typeof h.className === 'string' && h.className) ? '.' + h.className.trim().split(/\\s+/)[0] : '';
  return h.tagName.toLowerCase() + (h.id ? '#' + h.id : '') + cls;
}"""
_SELECT_JS = """function(want) {
  const norm = s => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const w = norm(want), opts = [...this.options];
  let o = opts.find(o => norm(o.text) === w) || opts.find(o => norm(o.value) === w) ||
          opts.find(o => w && norm(o.text).includes(w));
  if (!o) return {ok: false, options: opts.map(o => o.text.trim()).filter(Boolean).slice(0, 40)};
  this.value = o.value;
  this.dispatchEvent(new Event('input', {bubbles: true}));
  this.dispatchEvent(new Event('change', {bubbles: true}));
  return {ok: true, text: o.text.trim()};
}"""
_FOCUS_SELECT_JS = """function() {
  this.scrollIntoView({block: 'center'});
  this.focus();
  if (this.isContentEditable) { document.execCommand('selectAll'); return; }
  try { this.select(); } catch (e) { try { this.value = ''; } catch (e2) {} }
}"""
_READ_JS = "function() { return this.value !== undefined ? String(this.value) : String(this.innerText || ''); }"
# --- secrets: everything below runs in an ISOLATED WORLD -----------------------------------
# A page can redefine almost anything in its own world: ownerDocument, location, Node.prototype,
# Array.prototype.some, the input value setter, Event. The scripts that read where a password is going,
# set it, verify it and hide it therefore run in an isolated world (Page.createIsolatedWorld): same DOM,
# separate JavaScript globals and prototypes that the page cannot reach. The HOST a password is typed for
# is not read from the page at all: it comes from Chrome's own frame record (Page.getFrameTree), matched
# to the element through Chrome's DOM tree (Browser._frame_of).
_WORLD_NAME = "jobo-secrets"
# (property, value) set on a masked element, !important. Glyphs are made transparent and every other way the
# glyph shapes could still show is closed: a text stroke, an outline-only text shadow, a gradient clipped to the
# text (background-clip: text) and a colour transition that would still be running at capture time.
_MASK_PROPS = (("-webkit-text-fill-color", "transparent"), ("color", "transparent"), ("text-shadow", "none"),
               ("caret-color", "transparent"), ("-webkit-text-stroke", "0"), ("transition", "none"))
# Only for an element whose background is clipped to its text: there a gradient shows through the glyph shapes.
# (Not set on every element: forcing a background-clip on a plain input makes Chrome repaint it differently from
# one capture to the next.)
_MASK_CLIP_PROPS = (("-webkit-background-clip", "border-box"), ("background-clip", "border-box"))
_ROOTS_JS = """
  const gather = () => {
    const roots = [], seen = new Set();
    const add = (r) => {
      if (!r || seen.has(r)) return;
      seen.add(r); roots.push(r);
      let all; try { all = r.querySelectorAll('*'); } catch (e) { return; }
      for (const n of all) {
        if (n.shadowRoot) add(n.shadowRoot);
        if (n.tagName === 'IFRAME' || n.tagName === 'FRAME') { try { if (n.contentDocument) add(n.contentDocument); } catch (e) {} }
      }
    };
    let top = null; try { top = window.top.document; } catch (e) {}
    add(top); add(document);
    return roots;
  };
  const fieldsOf = () => gather().flatMap(r => [...r.querySelectorAll('input,textarea,select')]);
"""
# what the element IS right now (the host is NOT asked of the page)
_PASSWORD_INFO_JS = """function() {
  const tag = this.tagName ? this.tagName.toLowerCase() : '';
  const r = this.getBoundingClientRect();
  const cs = this.ownerDocument.defaultView.getComputedStyle(this);
  return {tag, type: String(this.type || '').toLowerCase(), disabled: !!this.disabled, readOnly: !!this.readOnly,
          visible: r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none',
          maxLength: this.maxLength};
}"""
_HOLDS_JS = "function(t) { return this.value === t; }"
# Set a password on THIS element only (native setter + input/change), and prove it from inside the page:
# the target holds exactly the text, and no OTHER field (any same-origin frame, any open shadow root)
# holds the password, now or a moment later. Other fields that merely changed (a strength meter, a CSRF
# token) are counted, not refused. On failure everything that could have received the text is put back.
# Returns {status, otherChanged}, never a value.
_SET_SECRET_JS = """async function(text, expectedHost) {
  const el = this;
  __ROOTS__
  const norm = h => String(h || '').toLowerCase().replace(/[.]$/, '').replace(/^www[.]/, '');
  if (!el.isConnected || el.tagName !== 'INPUT') return {status: 'gone'};
  const doc = el.ownerDocument;
  if (norm(doc.location && doc.location.hostname) !== norm(expectedHost)) return {status: 'moved'};
  if (el.type !== 'password' || el.disabled || el.readOnly) return {status: 'not_password'};
  if (el.maxLength >= 0 && text.length > el.maxLength) return {status: 'too_long'};
  const setter = Object.getOwnPropertyDescriptor(doc.defaultView.HTMLInputElement.prototype, 'value').set;
  const fire = (n) => { n.dispatchEvent(new Event('input', {bubbles: true})); n.dispatchEvent(new Event('change', {bubbles: true})); };
  const form = el.form;
  let formOk = false;
  try {
    if (form) {
      const u = new URL(form.getAttribute('action') || doc.location.href, doc.location.href);
      formOk = (u.protocol === 'http:' || u.protocol === 'https:') && u.origin === doc.location.origin;
    }
  } catch (e) {}
  // A hidden input of THIS form (same document, same origin, same action) that mirrors the password is
  // how some honest sign-in pages submit it. It cannot show the text, and it submits only
  // where the target's own form already sends the password. Any other field holding it still counts.
  const isMirror = (f) => formOk && f.tagName === 'INPUT' && String(f.type || '').toLowerCase() === 'hidden'
      && f.ownerDocument === doc && f.form === form;
  const before = new Map(fieldsOf().map(f => [f, f.value]));
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const changed = (f) => (before.has(f) ? before.get(f) !== f.value : f.value !== '');
  const wipe = (copies) => {
    try { setter.call(el, ''); fire(el); } catch (e) { try { el.value = ''; } catch (e2) {} }
    for (const f of copies) { try { f.value = before.get(f) || ''; fire(f); } catch (e) {} }
  };
  // Elements this script has filled (kept in this world's own global, which the page cannot reach): the
  // confirm box of a sign-up legitimately holds the same password as the first box.
  const G = globalThis;
  const filled = (G.__joboFilled = G.__joboFilled || new Set());
  el.setAttribute('data-jobo-secret', '1');
  setter.call(el, text);
  fire(el);
  for (const wait of [60, 240]) {   // let the page's own handlers (and a late copy) run before judging
    await sleep(wait);
    const holders = fieldsOf().filter(f => f !== el && !filled.has(f) && String(f.value).includes(text));
    const copies = holders.filter(f => !isMirror(f));
    if (copies.length) { wipe(holders); return {status: 'other_changed'}; }
    if (!el.isConnected || el.value !== text) { wipe([]); return {status: 'not_kept'}; }
  }
  filled.add(el);
  return {status: 'ok', otherChanged: fieldsOf().filter(f => f !== el && !isMirror(f) && changed(f)).length};
}""".replace("__ROOTS__", _ROOTS_JS)
_CLEAR_SECRET_JS = """function() {
  try {
    const setter = Object.getOwnPropertyDescriptor(this.ownerDocument.defaultView.HTMLInputElement.prototype, 'value').set;
    setter.call(this, '');
    this.dispatchEvent(new Event('input', {bubbles: true})); this.dispatchEvent(new Event('change', {bubbles: true}));
  } catch (e) {}
  return true;
}"""
# Screenshot mask. Draws transparent the text of: every password input, every element jobo filled, EVERY
# input/textarea whose value contains one of this job's passwords (a "show password" toggle that builds a new
# element, or swaps outerHTML, is caught by its value), and every leaf element whose text contains one. Only
# the properties it sets are touched, and put back one by one (a style attribute that did not exist does not
# come back empty). Reports how many it masked and how many it could not confirm (computed style).
_MASK_JS = """function(mask, passwords, baseProps, clipProps) {
  const G = globalThis;
  G.__joboMasked = G.__joboMasked || new Map();
  __ROOTS__
  if (!mask) {
    let n = 0;
    for (const [el, rec] of [...G.__joboMasked]) {
      try {
        for (const [p, v, pr] of rec.props) { if (v === '') el.style.removeProperty(p); else el.style.setProperty(p, v, pr); }
        if (!rec.hadStyle && el.getAttribute('style') === '') el.removeAttribute('style');
      } catch (e) {}
      G.__joboMasked.delete(el); n++;
    }
    return {restored: n};
  }
  const pws = passwords.filter(p => p && p.length >= 4);
  const has = (t) => { t = String(t || ''); return pws.some(p => t.includes(p)); };
  const targets = new Set();
  for (const r of gather()) {
    for (const el of r.querySelectorAll('input,textarea')) {
      if ((el.tagName === 'INPUT' && el.type === 'password') || el.hasAttribute('data-jobo-secret') || (G.__joboFilled && G.__joboFilled.has(el))
          || has(el.value)) targets.add(el);
    }
    if (pws.length) for (const el of r.querySelectorAll('*')) {
      if (el.children.length === 0 && !['INPUT', 'TEXTAREA', 'SCRIPT', 'STYLE'].includes(el.tagName) && has(el.textContent)) targets.add(el);
    }
  }
  let bad = 0;
  for (const el of targets) {
    if (!G.__joboMasked.has(el)) {
      const cs0 = el.ownerDocument.defaultView.getComputedStyle(el);
      const props = (cs0.webkitBackgroundClip === 'text' || cs0.backgroundClip === 'text') ? baseProps.concat(clipProps) : baseProps;
      G.__joboMasked.set(el, {hadStyle: el.hasAttribute('style'),
        props: props.map(([p]) => [p, el.style.getPropertyValue(p), el.style.getPropertyPriority(p)])});
      for (const [p, v] of props) el.style.setProperty(p, v, 'important');
    }
    const cs = el.ownerDocument.defaultView.getComputedStyle(el);
    const clear = (v) => /^rgba[(][^)]*,\\s*0[)]$/.test(v) || v === 'transparent';
    if (!(clear(cs.color) && clear(cs.webkitTextFillColor)) || parseFloat(cs.webkitTextStrokeWidth) !== 0) bad++;
  }
  return {masked: targets.size, bad};
}""".replace("__ROOTS__", _ROOTS_JS)


def _decode_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


class Browser:
    """One job's view of its Chrome (by CDP http endpoint)."""

    def __init__(self, cdp_url: str):
        self.cdp_url = cdp_url.rstrip("/")
        self.session: Session | None = None
        self.target_id = ""
        self.known: set[str] = set()
        self.next_ref = 1
        self.refs: dict[int, dict] = {}
        self.last_issued = 0
        self.dialog_notes: list[str] = []
        self.secrets_by_host: dict[str, set[str]] = {}  # host -> passwords jobo typed on a page of that host (mask scope)
        self.secret_backends: set[int] = set()  # elements fill_password has filled (never shown, never typed into by the model)

    # -- targets -----------------------------------------------------------

    def _http(self, path: str, method: str = "GET", timeout: float = 5.0):
        req = urllib.request.Request(self.cdp_url + path, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError) as e:
            raise CdpError(f"cannot reach the browser's DevTools endpoint ({e})") from None
        return _decode_json(body)

    def pages(self) -> list[dict]:
        tabs = self._http("/json/list") or []
        return [t for t in tabs if isinstance(t, dict) and t.get("type") == "page"
                and t.get("webSocketDebuggerUrl")
                and not str(t.get("url", "")).startswith(("devtools://", "chrome-extension://"))]

    def _open_blank(self) -> None:
        if quiet_browser.open_tab(self.cdp_url, "about:blank"):
            return
        try:
            self._http("/json/new?about:blank", method="PUT")
        except CdpError:
            self._http("/json/new?about:blank")

    def sync(self, follow_new: bool = True) -> dict:
        """Attach to the right tab: the current one, a tab opened since the last
        time we looked (when follow_new), or the most recent one if the current one
        closed. A dropped websocket is replaced here too.

        `known` is only advanced by a follow_new look. An action's own sync
        (follow_new=False) must not mark a tab that opened between two views as
        seen, or the next view would never follow it."""
        pages = self.pages()
        if not pages:
            self._open_blank()
            time.sleep(0.3)
            pages = self.pages()
        if not pages:
            raise CdpError("the browser has no open tab")
        ids = {p["id"] for p in pages}
        chosen = next((p for p in pages if p["id"] == self.target_id), None)
        fresh = [p for p in pages if p["id"] not in self.known]
        if follow_new and self.known and fresh:
            nonblank = [p for p in fresh if str(p.get("url", "")) not in ("", "about:blank")]
            chosen = (nonblank or fresh)[0]
        if chosen is None:
            chosen = pages[0]
        if follow_new or not self.known:
            self.known = ids
        else:
            self.known &= ids
        if chosen["id"] != self.target_id or self.session is None or self.session.dead:
            if self.session is not None:
                self.session.close()
            self.session = Session(chosen["webSocketDebuggerUrl"])
            if self.target_id and chosen["id"] != self.target_id:
                self._activate(chosen["id"], first=chosen["id"] == pages[0]["id"])
            self.target_id = chosen["id"]
        return chosen

    def _activate(self, target_id: str, *, first: bool) -> None:
        """Make the followed tab the browser's active one.

        Activating also brings the window to the front. On macOS a tab that is
        already first in the list (the one the click and upload helpers take) and
        already draws (the one the browser opened or switched to) is left alone.
        """
        if quiet_browser.enabled():
            if first and self._draws():
                return
            quiet_browser.watch(quiet_browser.APPLY, self.cdp_url).arm()
        try:
            self._http(f"/json/activate/{target_id}")
        except CdpError:
            pass

    def _draws(self) -> bool:
        try:
            return self.session is not None and self.session.evaluate("document.visibilityState", timeout=3) == "visible"
        except CdpError:
            return False

    def current_page(self) -> dict:
        for p in self.pages():
            if p["id"] == self.target_id:
                return p
        return self.sync(follow_new=False)

    def close_tabs(self, ids: list[str]) -> None:
        for tid in ids:
            if tid == self.target_id:
                continue
            try:
                self._http(f"/json/close/{tid}")
            except CdpError:
                pass
        self.known &= {p["id"] for p in self.pages()}

    def close(self) -> None:
        if self.session is not None:
            self.session.close()
            self.session = None

    def _s(self) -> Session:
        if self.session is None or self.session.dead:
            self.sync(follow_new=False)
        assert self.session is not None
        return self.session

    def take_dialogs(self) -> list[str]:
        out = list(self.session.dialogs) if self.session else []
        if self.session:
            self.session.dialogs.clear()
        return out

    # -- page state --------------------------------------------------------

    def settle(self, timeout: float = 4.0) -> None:
        end = time.monotonic() + timeout
        time.sleep(0.25)
        while time.monotonic() < end:
            try:
                if self._s().evaluate("document.readyState", timeout=3) == "complete":
                    return
            except CdpError:
                pass
            time.sleep(0.2)

    def navigate(self, url: str) -> None:
        self.sync(follow_new=False)
        r = self._s().call("Page.navigate", {"url": url})
        if r.get("errorText"):
            raise CdpError(f"could not open {url}: {r['errorText']}")
        self.settle(15.0)
        self.sync(follow_new=True)

    def snapshot(self, *, full: bool = False) -> Snapshot:
        self.sync(follow_new=True)
        try:
            nodes = self._s().call("Accessibility.getFullAXTree").get("nodes") or []
        except CdpError:
            if self.session is None or not self.session.dead:
                raise
            # The page websocket dropped or hung: reading is safe to repeat on a new one.
            self.sync(follow_new=False)
            nodes = self._s().call("Accessibility.getFullAXTree").get("nodes") or []
        snap = render_ax_tree(nodes, self.next_ref, full=full, secret=self.secret_backends)
        self.refs = snap.refs
        if snap.refs:
            self.next_ref = max(snap.refs) + 1
            self.last_issued = self.next_ref - 1
        page = self.current_page()
        snap.url, snap.title = str(page.get("url", "")), str(page.get("title", ""))
        if len(snap.text) > MAX_VIEW_CHARS:
            snap.text = snap.text[:MAX_VIEW_CHARS] + "\n[... view cut: the page has more text than fits ...]"
        return snap

    def ref_info(self, ref) -> dict:
        m = re.fullmatch(r"@?e?(\d+)", str(ref or "").strip())
        if not m:
            raise StaleRef(f"'{ref}' is not a ref. Refs look like e12 and come from view_page.")
        n = int(m.group(1))
        info = self.refs.get(n)
        if info is None:
            if n <= self.last_issued:
                raise StaleRef(f"ref e{n} is stale: the page was viewed again since it was issued. "
                               "Call view_page and use the fresh refs.")
            raise StaleRef(f"ref e{n} does not exist. Call view_page to get refs.")
        return info

    # -- node helpers ------------------------------------------------------

    def _object_id(self, backend: int) -> str:
        try:
            return self._s().call("DOM.resolveNode", {"backendNodeId": backend})["object"]["objectId"]
        except (CdpError, KeyError):
            raise StaleRef("that element is gone: the page changed since view_page. "
                           "Call view_page for fresh refs.") from None

    def _call_on(self, backend: int, fn: str, args: tuple = ()):
        r = self._s().call("Runtime.callFunctionOn", {
            "objectId": self._object_id(backend), "functionDeclaration": fn,
            "arguments": [{"value": a} for a in args], "returnByValue": True, "awaitPromise": True})
        if r.get("exceptionDetails"):
            raise CdpError("page script failed: " + json.dumps(r["exceptionDetails"])[:200])
        return (r.get("result") or {}).get("value")

    def live_label(self, ref) -> tuple[str, str]:
        """(role, name) of the element NOW, not as it was at the last view: a
        single-page app can relabel a control in place ("Next" -> "Submit
        application") and the ref stays valid. Falls back to the view's label
        when the live tree cannot be read."""
        info = self.ref_info(ref)
        try:
            nodes = self._s().call("Accessibility.getPartialAXTree",
                                   {"backendNodeId": info["backend"], "fetchRelatives": False}).get("nodes") or []
        except CdpError:
            return info["role"], info["name"]
        node = next((n for n in nodes if n.get("backendDOMNodeId") == info["backend"]), nodes[0] if nodes else None)
        if not node or node.get("ignored"):
            return info["role"], info["name"]
        role = str((node.get("role") or {}).get("value") or info["role"])
        return role, _clean((node.get("name") or {}).get("value") or "")

    def node_info(self, ref) -> dict:
        info = self.ref_info(ref)
        out = dict(self._call_on(info["backend"], _NODE_INFO_JS) or {})
        role, label = self.live_label(ref)
        out.update(role=role, label=label, viewed_label=info["name"])
        return out

    def _center(self, backend: int) -> tuple[float, float] | None:
        s = self._s()
        try:
            s.call("DOM.scrollIntoViewIfNeeded", {"backendNodeId": backend})
        except CdpError:
            pass
        try:
            quads = s.call("DOM.getContentQuads", {"backendNodeId": backend}).get("quads") or []
        except CdpError:
            return None
        for q in quads:
            xs, ys = q[0::2], q[1::2]
            if len(q) == 8 and (max(xs) - min(xs)) > 1 and (max(ys) - min(ys)) > 1:
                return sum(xs) / 4.0, sum(ys) / 4.0
        return None

    def _mouse(self, kind: str, x: float, y: float, **extra) -> None:
        self._s().call("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, **extra})

    # -- actions -----------------------------------------------------------

    def click(self, ref) -> str:
        info = self.ref_info(ref)
        self.sync(follow_new=False)
        if (self._call_on(info["backend"], _NODE_INFO_JS) or {}).get("type") == "file":
            # A real click would open the OS file chooser, which nobody can answer.
            raise CdpError("that is a file input: a click only opens the computer's file chooser. "
                           "Use upload_file to attach the resume or cover letter.")
        tabs = {p["id"] for p in self.pages()}  # before aiming: the page may move meanwhile
        point = self._center(info["backend"])
        if point is None:
            self._call_on(info["backend"], "function() { this.click(); }")
            self.settle(3.0)
            self.sync(follow_new=True)
            return "had no visible box, so it was clicked by script"
        x, y = point
        covered = self._call_on(info["backend"], _HIT_TEST_JS, (x, y))
        if covered:
            raise CdpError(f"not clicked: <{covered}> covers that control. Close the overlay or "
                           "dialog first, or use click_button with the control's label, which "
                           "scrolls and clears overlays.")
        self._mouse("mouseMoved", x, y)
        self._mouse("mousePressed", x, y, button="left", buttons=1, clickCount=1)
        try:
            self._mouse("mouseReleased", x, y, button="left", buttons=0, clickCount=1)
        except CdpError:
            # A visible Chrome can leave this unanswered when the click opened a new
            # tab. The tab proves the click landed: saying it failed invites a second one.
            if not {p["id"] for p in self.pages()} - tabs:
                raise
        self.settle(3.0)
        self.sync(follow_new=True)
        return ""

    def type_text(self, ref, text: str) -> str:
        info = self.node_info(ref)
        backend = self.ref_info(ref)["backend"]
        tag, kind = info.get("tag", ""), info.get("type", "")
        if info.get("disabled") or info.get("readOnly"):
            raise CdpError("that control is disabled or read-only")
        if tag == "select":
            res = self._call_on(backend, _SELECT_JS, (text,)) or {}
            if not res.get("ok"):
                raise CdpError(f"no option matches {text!r}. The options are: "
                               + " | ".join(res.get("options") or []))
            return f"selected {res['text']!r}"
        if kind in ("checkbox", "radio"):
            raise CdpError("that is a checkbox/radio: use click (or click_button with its label)")
        if kind in ("file", "submit", "button", "image", "reset"):
            raise CdpError("that control takes no text: file inputs use upload_file, buttons use click")
        if tag not in ("input", "textarea") and not info.get("ce") and info.get("role") not in (
                "textbox", "searchbox", "combobox", "spinbutton"):
            raise CdpError("that control does not take typed text")
        self._call_on(backend, _FOCUS_SELECT_JS)
        s = self._s()
        if text == "":
            for typ in ("keyDown", "keyUp"):
                s.call("Input.dispatchKeyEvent", {"type": typ, "key": "Backspace", "code": "Backspace",
                                                  "windowsVirtualKeyCode": 8})
        else:
            s.call("Input.insertText", {"text": text})
        now = str(self._call_on(backend, _READ_JS) or "")
        if text and now != text:
            return f"typed, but the field now reads {now[:80]!r} (the page may have reformatted or wiped it)"
        return f"typed; the field reads {now[:80]!r}"

    # -- secrets: Chrome's own frame record + an isolated world ------------------------

    def _frames(self) -> tuple[str, dict]:
        """(main frame id, {frame id: Chrome's frame record}) from Page.getFrameTree."""
        tree = self._s().call("Page.getFrameTree")["frameTree"]
        frames: dict = {}

        def flat(t: dict) -> None:
            frames[t["frame"]["id"]] = t["frame"]
            for c in t.get("childFrames") or []:
                flat(c)

        flat(tree)
        return tree["frame"]["id"], frames

    def _locate(self, backend: int) -> tuple[str, str, bool]:
        """(frame id, the frame's URL, inside a CLOSED shadow root) of the node, from Chrome's records only:
        the DOM tree (an iframe element names its child frame; documentURL is the DOM agent's record; a shadow
        root says whether it is open or closed) and the frame tree. Nothing here asks the page. Raises CdpError
        when the node is not found (it is in a cross-process frame, or it is gone) or when Chrome's two records
        disagree."""
        s = self._s()
        main_id, frames = self._frames()
        root = s.call("DOM.getDocument", {"depth": -1, "pierce": True})["root"]
        stack = [(root, main_id, str(root.get("documentURL") or ""), False)]
        while stack:
            node, frame_id, doc_url, closed = stack.pop()
            if node.get("backendNodeId") == backend:
                record = frames.get(frame_id)
                if record is None:
                    raise CdpError("the frame of that element is not known to the browser")
                if web_host(record.get("url", "")) != web_host(doc_url):
                    raise CdpError("the frame's address changed while it was being read")
                return frame_id, str(record.get("url") or ""), closed
            for child in node.get("children") or []:
                stack.append((child, frame_id, doc_url, closed))
            for child in node.get("shadowRoots") or []:
                stack.append((child, frame_id, doc_url, closed or str(child.get("shadowRootType") or "") == "closed"))
            content = node.get("contentDocument")
            if content is not None:  # a frame has its own tree: a closed root above the iframe does not carry over
                stack.append((content, str(node.get("frameId") or ""), str(content.get("documentURL") or ""), False))
        raise CdpError("that element is not in a frame this browser session can reach")

    def _frame_of(self, backend: int) -> tuple[str, str]:
        frame_id, url, _closed = self._locate(backend)
        return frame_id, url

    def _iso_context(self, frame_id: str) -> int:
        return int(self._s().call("Page.createIsolatedWorld", {"frameId": frame_id, "worldName": _WORLD_NAME,
                                                              "grantUniveralAccess": False})["executionContextId"])

    def _iso_call(self, backend: int, frame_id: str, fn: str, args: tuple = ()):
        """Run `fn` with `this` = the node, in the isolated world of the frame that owns it."""
        s = self._s()
        ctx = self._iso_context(frame_id)
        try:
            obj = s.call("DOM.resolveNode", {"backendNodeId": backend, "executionContextId": ctx})["object"]["objectId"]
        except (CdpError, KeyError):
            raise StaleRef("that element is gone: the page changed since view_page. "
                           "Call view_page for fresh refs.") from None
        r = s.call("Runtime.callFunctionOn", {"objectId": obj, "functionDeclaration": fn,
                                              "arguments": [{"value": a} for a in args],
                                              "returnByValue": True, "awaitPromise": True})
        if r.get("exceptionDetails"):
            raise CdpError("page script failed: " + json.dumps(r["exceptionDetails"])[:200])
        return (r.get("result") or {}).get("value")

    def password_input_info(self, ref) -> dict:
        """tag / type / disabled / readOnly / visible / maxLength of the element behind `ref` (read in an
        isolated world), plus `host` and `frame_id` from Chrome's frame record. `host` is '' when the
        frame has no usable address (about:blank, srcdoc, data:)."""
        backend = self.ref_info(ref)["backend"]
        frame_id, frame_url, closed = self._locate(backend)
        info = dict(self._iso_call(backend, frame_id, _PASSWORD_INFO_JS) or {})
        info.update(host=web_host(frame_url), frame_id=frame_id, closed_shadow=closed)
        return info

    def is_secret(self, ref) -> bool:
        """Did fill_password fill the element behind this ref? (it stays secret whatever its type becomes)"""
        try:
            return self.ref_info(ref)["backend"] in self.secret_backends
        except CdpError:
            return False

    def type_secret(self, ref, text: str, expected_host: str) -> str:
        """Put `text` (a password) into the input behind `ref`, and ONLY into it: no focus, no key events,
        no `Input.insertText` (those go to whatever has focus, which a page can move). Immediately before
        setting, the host of the element's frame is read again from Chrome's frame record and must still be
        `expected_host`. The script that sets and verifies runs in an isolated world, sets the value on this
        element itself and proves, in the page, that it holds exactly the text and that no other field
        holds it (it clears everything again otherwise). Returns 'ok' or a short reason word (gone / moved /
        not_password / too_long / not_kept / other_changed). Nothing here returns, logs or raises with the
        text; CDP params are never printed by Session.call or CdpError."""
        backend = self.ref_info(ref)["backend"]
        self.secret_backends.add(backend)  # from now on never shown, even if the call below fails half way
        try:
            frame_id, frame_url, closed = self._locate(backend)
        except CdpError:
            return "gone"
        if closed:
            return "closed_shadow"  # the mask and the copy check cannot see inside a closed shadow root
        if not web_host(frame_url) or web_host(frame_url) != bitwarden_site_host(expected_host):
            return "moved"
        try:
            res = self._iso_call(backend, frame_id, _SET_SECRET_JS, (text, expected_host)) or {}
        except StaleRef:
            return "gone"
        status = str(res.get("status") or "gone") if isinstance(res, dict) else "gone"
        if status == "ok" and res.get("otherChanged"):
            logger.info("fill_password: %s other field(s) changed while the password was set (not refused: "
                        "none of them holds it)", res.get("otherChanged"))
        return status

    def note_secret(self, host: str, password: str) -> None:
        """Remember that `password` was typed on a page of `host` (the screenshot mask uses only those)."""
        if host and password:
            self.secrets_by_host.setdefault(host, set()).add(password)

    def clear_secret(self, ref) -> None:
        """Best effort: empty the element behind `ref` (after a failure that may have left a password in it)."""
        try:
            backend = self.ref_info(ref)["backend"]
            frame_id, _ = self._frame_of(backend)
            self._iso_call(backend, frame_id, _CLEAR_SECRET_JS)
        except CdpError:
            pass

    def press(self, key: str) -> None:
        spec = _KEYS.get(key.strip().lower().replace(" ", "")) if key.strip() else None
        s = self._s()
        if spec is None:
            if len(key) != 1:
                raise CdpError(f"unknown key {key!r}. Use Enter, Tab, Escape, Backspace, Delete, Space, "
                               "ArrowDown/Up/Left/Right, PageDown, PageUp, Home, End or one character.")
            s.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": key, "text": key})
            s.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": key})
        else:
            k, code, vk, text = spec
            down = {"type": "keyDown", "key": k, "code": code, "windowsVirtualKeyCode": vk}
            if text:
                down["text"] = text
            s.call("Input.dispatchKeyEvent", down)
            s.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": k, "code": code,
                                              "windowsVirtualKeyCode": vk})
        self.settle(3.0)
        self.sync(follow_new=True)

    def scroll(self, direction: str) -> None:
        sign = -1 if direction.lower().startswith("u") else 1
        m = self._s().call("Page.getLayoutMetrics")
        vp = m.get("cssVisualViewport") or m.get("visualViewport") or {}
        w, h = float(vp.get("clientWidth") or 800), float(vp.get("clientHeight") or 600)
        self._s().call("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": w / 2, "y": h / 2,
                                                    "deltaX": 0, "deltaY": sign * h * 0.8})
        time.sleep(0.3)

    def _mask_secrets(self, mask: bool) -> None:
        """Draw the text of every password box, every element fill_password filled and every field or leaf
        element that holds one of this job's passwords transparent (mask=True), or put the page's own
        style back (mask=False). Masking RAISES CdpError when it cannot be confirmed (the computed style of
        every masked element is transparent); un-masking never raises."""
        try:
            main_id, frames = self._frames()
            ctx = self._iso_context(main_id)
            # Only passwords jobo typed on a page of THIS page's host: a page must not be able to learn, from what gets
            # masked, which of its own strings equal another site's password or the standard one. (A password shown
            # as text on a page of another host was never typed there and is not masked.)
            page_host = web_host(str((frames.get(main_id) or {}).get("url") or ""))
            pws = sorted(p for p in self.secrets_by_host.get(page_host, ()) if len(p) >= 4) if page_host else []
            r = self._s().call("Runtime.callFunctionOn", {
                "executionContextId": ctx, "functionDeclaration": _MASK_JS,
                "arguments": [{"value": bool(mask)}, {"value": pws}, {"value": [list(p) for p in _MASK_PROPS]},
                              {"value": [list(p) for p in _MASK_CLIP_PROPS]}],
                "returnByValue": True, "awaitPromise": True})
            if r.get("exceptionDetails"):
                raise CdpError("mask script failed")
            out = (r.get("result") or {}).get("value") or {}
        except (CdpError, KeyError, ValueError):
            if mask:
                raise CdpError("screenshot refused: could not hide the password fields on this page") from None
            return
        if mask and (not isinstance(out, dict) or out.get("bad")):
            raise CdpError("screenshot refused: could not confirm that the password fields are hidden")

    def screenshot(self) -> bytes:
        self.sync(follow_new=True)
        # A screenshot shows the glyphs of a password box (bullets: their number is the password's length,
        # and a "show password" toggle shows the password itself, in the same element or in a new one). Hide
        # them for the capture only; if hiding cannot be confirmed there is no screenshot.
        try:
            self._mask_secrets(True)
            data = self._s().call("Page.captureScreenshot", {"format": "jpeg", "quality": 60}).get("data") or ""
        finally:
            self._mask_secrets(False)
        return base64.b64decode(data)
