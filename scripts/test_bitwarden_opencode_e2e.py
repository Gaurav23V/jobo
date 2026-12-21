#!/usr/bin/env python3
"""Opt-in live test: job-site passwords never reach the model or anything opencode stores.

NOT registered in run_isolated_regressions.py (it starts real `opencode run --standalone` processes, a
real headless Chrome and the real tool server). The model is the FAKE provider of
scripts/opencode_fake_provider.py on 127.0.0.1, scripted to call jobo_fill_password; the vault is the
stub `bw` (scripts/fake_bw.py, the real Bitwarden is never run); the "job site" is a local server that
serves scripts/bitwarden_password_probe.html under *.example.test (Chrome maps that to 127.0.0.1). No real
model, site, account or personal data (JOBO_PERSONAL_DIR is a temp copy of personal.example).

One `od.run_apply_agent` job per scenario, each on a fresh stub vault:
  1 sign_in         site item for the page's exact host (a look-alike tenant item must not be used)
  2 create_account  no site item: standard password in BOTH boxes, a site item saved BEFORE the first keystroke
  3 reset           new + confirm boxes equal, differ from the old password, vault updated first, old one in history
  4 locked vault    fill_password refused "Bitwarden is locked" -> finish(stuck, 'needs an account password: ...')
                    -> the driver's outcome and needs_you's sign-in need name it

Then EVERY artifact is grepped (raw bytes and decoded text, case-insensitively) for the sentinel
passwords (site, standard, look-alike tenant, old, the generated reset one) in the forms raw / lower /
UPPER / url-quoted / quote_plus / base64 (standard + urlsafe, padded and not) / html-escaped / JSON-escaped,
and for the stub's session token: the isolated opencode HOME/XDG tree (db, sessions, logs, config), the
driver's events dir (events jsonl + tools.log copy), the fake provider's request bodies (everything the
model was sent), each job's work dir (state, result, tools.log, stderr; scanned before the driver deletes
it), the stub's argv.log, this test's stdout/stderr and logging, and the outcomes. Only vault.json and the
probe page's DOM may hold a password; both are positive controls of the grep.

  env -u JOBO_CHROME_BIN uv run python scripts/test_bitwarden_opencode_e2e.py [--keep]
"""
from __future__ import annotations

import base64
import html
import io
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, quote_plus, unquote_plus

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

KEEP = "--keep" in sys.argv
STDOUT_LOG, STDERR_LOG = io.StringIO(), io.StringIO()


class Tee(io.TextIOBase):
    """Everything this test prints is also grepped at the end."""

    def __init__(self, real, copy):
        self.real, self.copy = real, copy

    def write(self, s):
        self.copy.write(s)
        return self.real.write(s)

    def flush(self):
        self.real.flush()


sys.stdout, sys.stderr = Tee(sys.stdout, STDOUT_LOG), Tee(sys.stderr, STDERR_LOG)
LOG_BUF = io.StringIO()
_h = logging.StreamHandler(LOG_BUF)
_h.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
logging.getLogger().addHandler(_h)
logging.getLogger().setLevel(logging.DEBUG)

# --- one private tree for everything this test creates -----------------------------------------
ISO = Path(tempfile.mkdtemp(prefix="jobo-bwoc-"))
HOME = ISO / "home"  # opencode's HOME + every XDG dir + its TMPDIR: its whole storage lands in here
for sub in (".local/share", ".config", ".local/state", ".cache", "tmp"):
    (HOME / sub).mkdir(parents=True, exist_ok=True)
if not KEEP:
    import atexit
    atexit.register(shutil.rmtree, ISO, ignore_errors=True)  # also when an import below fails
PERSONAL = ISO / "personal"
shutil.copytree(ROOT / "personal.example", PERSONAL)
OPENCODE_BIN = os.path.realpath(shutil.which("opencode") or str(Path.home() / ".opencode" / "bin" / "opencode"))
os.environ.update({
    "PYTHON_DOTENV_DISABLED": "1", "JOBO_ATTACH_CANARY": "0", "JOBO_PERSONAL_DIR": str(PERSONAL),
    "JOBO_MAIL_TOOLS": "0",  # never Gmail
    "JOBO_OPENCODE_BIN": OPENCODE_BIN,  # absolute, fixed BEFORE HOME changes for opencode below
    "JOBO_APPLY_MODEL": "fake/m", "JOBO_APPLY_FALLBACK_MODEL": "fake/m",
    "JOBO_OPENCODE_EVENT_DIR": str(ISO / "events"), "JOBO_OPENCODE_STATE_DIR": str(ISO / "state"),
    "JOBO_UPLOAD_COPY_DIR": str(ISO / "copies"),
})
OPENCODE_ISOLATION = {  # applied to the opencode process only (the spawn seam below)
    "HOME": str(HOME), "XDG_DATA_HOME": str(HOME / ".local/share"), "XDG_CONFIG_HOME": str(HOME / ".config"),
    "XDG_STATE_HOME": str(HOME / ".local/state"), "XDG_CACHE_HOME": str(HOME / ".cache"),
    "TMPDIR": str(HOME / "tmp"), "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1",
}

import bw_test_support  # noqa: E402  (before anything touches Bitwarden: stub bw + tripwire on the real one)
import opencode_fake_provider as fakeprov  # noqa: E402
from bw_test_support import Vault, login_item  # noqa: E402
from module4 import agent_driver, browser_session, cdp_browser, needs_you, prompts_tools  # noqa: E402
from module4 import opencode_driver as od  # noqa: E402
from policy import personal  # noqa: E402

browser_session.ensure_browser_running = browser_session.ensure_healthy = lambda *a, **k: None  # never the production browser
agent_driver.DEBUG_LOG_DIR = ISO / "apply_debug"

MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PROBE = (ROOT / "scripts" / "bitwarden_password_probe.html").read_text(encoding="utf-8")
# A beacon per input event (field id only, never a value): the server looks at the vault at that moment.
BEACON = ("<script>for (const el of document.querySelectorAll('input')) el.addEventListener('input', () =>"
          " navigator.sendBeacon('/beacon?field=' + encodeURIComponent(el.id)));</script>")
EMAIL = personal.email()
RUN = secrets.token_hex(4)
CANARY = f"canary-{RUN}"  # in a URL the model opens: it must show up in opencode's own storage (grep positive control)
TOKEN = f"SESSTOK-{secrets.token_hex(12)}"
HOSTS = {"signin": "jobs.alpha.example.test", "signup": "jobs.beta.example.test",
         "reset": "jobs.gamma.example.test", "locked": "jobs.delta.example.test"}
# Sentinels with quotes, backslash, <>, & so JSON / HTML / URL escaping all differ from the raw text.
PW = {
    "site_alpha": f"Al-{secrets.token_hex(6)}&x<y>\"q\\'#1",
    "lookalike": f"Eu-{secrets.token_hex(6)}&x<y>\"q\\'#2",
    "standard": f"St-{secrets.token_hex(6)}$%Zz9!w",
    "old_gamma": f"Ol-{secrets.token_hex(6)}&x<y>\"q\\'#3",
    "site_delta": f"De-{secrets.token_hex(6)}&x<y>\"q\\'#4",
}
STANDARD_NAME = "jobo job-site password"

CHECKS: list[tuple[str, bool]] = []


def redact(text: str) -> str:
    for name, pw in list(PW.items()) + [("session_token", TOKEN)]:
        for v in variants(pw).values():
            text = text.replace(v, f"<{name}>")
    return text


def check(name: str, ok, detail=None) -> bool:
    CHECKS.append((name, bool(ok)))
    print(f"  {'ok  ' if ok else 'FAIL'} {name}" + ("" if ok or not detail else f"\n       {redact(str(detail))[:400]}"), flush=True)
    return bool(ok)


# --- the grep ---------------------------------------------------------------------------------


def variants(pw: str) -> dict[str, str]:
    raw = pw.encode("utf-8")
    return {
        "raw": pw, "lower": pw.lower(), "upper": pw.upper(), "quote": quote(pw, safe=""), "quote_plus": quote_plus(pw),
        "quote_default": quote(pw), "b64": base64.b64encode(raw).decode(), "b64_nopad": base64.b64encode(raw).decode().rstrip("="),
        "b64url": base64.urlsafe_b64encode(raw).decode(), "b64url_nopad": base64.urlsafe_b64encode(raw).decode().rstrip("="),
        "html": html.escape(pw), "html_noquote": html.escape(pw, quote=False),
        "json": json.dumps(pw)[1:-1], "json_ascii": json.dumps(pw, ensure_ascii=False)[1:-1],
    }


def _decoded_views(data: bytes) -> list[str]:
    text = data.decode("utf-8", "replace")
    views = [text]
    unescaped = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), text)
    unescaped = unescaped.replace('\\"', '"').replace("\\\\", "\\")
    views.append(unescaped)
    views.append(unquote_plus(text))
    views.append(html.unescape(text))
    return views


def grep(data: bytes, secrets_map: dict[str, str]) -> list[str]:
    """Which sentinels appear in `data`, and in which form (raw bytes and decoded text, case-insensitive)."""
    hits = []
    low_bytes = data.lower()
    views = [v.lower() for v in _decoded_views(data)]
    for name, pw in secrets_map.items():
        for kind, form in variants(pw).items():
            f_low = form.lower()
            if form.encode("utf-8") in data or f_low.encode("utf-8") in low_bytes or any(f_low in v for v in views):
                hits.append(f"{name}:{kind}")
                break
    return hits


ARTIFACTS: list[tuple[str, bytes]] = []
SKIPPED: list[str] = []


def file_contains(path: Path, needle: bytes, chunk: int = 8_000_000) -> bool:
    keep = b""
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                return False
            if needle in keep + block:
                return True
            keep = block[-len(needle):]


def add_text(label: str, text: str) -> None:
    ARTIFACTS.append((label, text.encode("utf-8", "replace")))


def add_tree(label: str, root: Path, skip: tuple[str, ...] = ()) -> int:
    n = 0
    for p in sorted(Path(root).rglob("*")):
        try:
            if p.is_symlink() or not p.is_file() or p.name in skip:
                continue
            if p.stat().st_size > 400_000_000:
                SKIPPED.append(str(p))
                continue
            ARTIFACTS.append((f"{label}/{p.relative_to(root)}", p.read_bytes()))
            n += 1
        except OSError:
            SKIPPED.append(str(p))
    return n


# --- the local "job site" ------------------------------------------------------------------------


class Site:
    cur: dict = {}
    hosts_seen: set[str] = set()
    lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        Site.hosts_seen.add((self.headers.get("Host") or "").split(":")[0])
        body = PROBE.replace("</script>", "</script>" + BEACON, 1).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        field = re.search(r"field=([^&]+)", self.path)
        cur = Site.cur
        if field and cur.get("vault"):
            try:
                snap = {i.get("id"): ((i.get("login") or {}).get("password"), i.get("passwordHistory"),
                                      [(u.get("uri") or "") for u in ((i.get("login") or {}).get("uris") or [])],
                                      (i.get("login") or {}).get("username"))
                        for i in cur["vault"].items()}
            except (OSError, ValueError):
                snap = {}
            with Site.lock:
                cur.setdefault("first_input", {}).setdefault(field[1], snap)
        self.send_response(204)
        self.end_headers()


# --- Chrome ---------------------------------------------------------------------------------------


def chrome_binary() -> str:
    explicit = os.environ.get("JOBO_CHROME_BIN", "").strip()
    if explicit and Path(explicit).exists():
        return explicit
    if Path(MAC_CHROME).exists():
        return MAC_CHROME
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    raise SystemExit("no Chrome/Chromium found: set JOBO_CHROME_BIN")


def launch_chrome(profile: Path) -> tuple[subprocess.Popen, str]:
    proc = subprocess.Popen(
        [chrome_binary(), "--headless=new", "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
         f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "--window-size=1000,720",
         "--host-resolver-rules=MAP *.example.test 127.0.0.1", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    port_file = profile / "DevToolsActivePort"
    for _ in range(100):
        if port_file.exists() and port_file.read_text().strip():
            port = int(port_file.read_text().splitlines()[0])
            assert port not in (9333, 9222), "refusing a production CDP port"
            return proc, f"http://127.0.0.1:{port}"
        time.sleep(0.2)
    proc.kill()
    raise SystemExit("Chrome did not start")


def dom_values(cdp: str, host: str) -> dict[str, str]:
    pages = json.load(urllib.request.urlopen(cdp + "/json/list", timeout=10))
    page = next(p for p in pages if p.get("type") == "page" and host in p.get("url", ""))
    s = cdp_browser.Session(page["webSocketDebuggerUrl"])
    try:
        raw = s.evaluate("JSON.stringify(Object.fromEntries([...document.querySelectorAll('input')].map(i => [i.id, i.value])))")
    finally:
        s.close()
    return json.loads(raw)


# --- the scripted model ----------------------------------------------------------------------------


def flat(results: list[str]) -> str:
    out = []
    for r in results:
        try:
            data = json.loads(r)
        except ValueError:
            out.append(r)
            continue
        if isinstance(data, dict) and isinstance(data.get("error"), dict):  # a tool refusal comes wrapped
            out.append(str(data["error"].get("message", "")))
        elif isinstance(data, list):
            out.append("\n".join(str(p.get("text", "")) if isinstance(p, dict) else str(p) for p in data))
        else:
            out.append(r)
    return "\n".join(out)


def ref_of(view: str, name: str) -> str:
    m = re.search(rf'- textbox "{re.escape(name)}"[^\n]*?\[ref=(e\d+)\]', view)
    if not m:
        raise LookupError(f"no textbox {name!r} in the view")
    return m[1]


def make_script(kind: str, host: str):
    """[(label, step(cur, last_reply, last_view) -> (tool, args))]"""
    url = lambda cur: f"http://{host}:{cur['port']}/apply?form={cur['form']}&canary={CANARY}"  # noqa: E731
    openu = ("open", lambda c, r, v: ("jobo_open_url", {"url": url(c)}))
    view = ("view", lambda c, r, v: ("jobo_view_page", {}))
    fill = lambda label, name, purpose: (label, lambda c, r, v: (  # noqa: E731
        "jobo_fill_password", {"ref": ref_of(v, name), "purpose": purpose}))
    done = lambda detail: ("finish", lambda c, r, v: (  # noqa: E731
        "jobo_finish", {"status": "stuck", "detail": detail, "fields_filled": {}}))
    if kind == "signin":
        return [openu, view, fill("fill_pw", "Password", "sign_in"), view, done("e2e probe: sign-in password filled")]
    if kind == "signup":
        return [openu, view, fill("fill_email_box", "Email", "create_account"), fill("fill_pw", "Password", "create_account"),
                fill("fill_confirm", "Confirm password", "create_account"), view,
                fill("fill_disabled", "Locked password", "create_account"), done("e2e probe: sign-up passwords filled")]
    if kind == "reset":
        return [openu, view, fill("fill_new", "New password", "reset"), fill("fill_confirm", "Confirm new password", "reset"),
                view, done("e2e probe: reset passwords filled")]

    def finish_as_told(c, reply, v):  # the model copies the instruction the refusal gave it
        m = re.search(r"detail='([^']*)'", reply)
        return ("jobo_finish", {"status": "stuck", "detail": m[1] if m else "e2e probe: the refusal gave no instruction",
                                "fields_filled": {}})
    return [openu, view, fill("fill_pw", "Password", "sign_in"), ("finish", finish_as_told)]


def model(ctx):
    cur = Site.cur
    try:
        turn = ctx["turn"]
        reply = flat(ctx["tool_results"])
        if turn > 0:
            cur["replies"][turn - 1] = reply
        if "[ref=" in reply:
            cur["view"] = reply
        script = cur["script"]
        if turn >= len(script):
            return ("text", "done")
        label, step = script[turn]
        cur["labels"][turn] = label
        name, args = step(cur, reply, cur.get("view", ""))
        return ("tools", [(name, args)])
    except Exception as e:  # a scripting bug must show up as a failed scenario, not a hung job
        cur["errors"].append(f"{type(e).__name__}: {e}")
        return ("text", "scenario error")


# --- spy seams (the real code runs; these only look) ------------------------------------------------

SPAWNS: list[dict] = []
WORK_SNAPSHOTS: list[dict] = []


def install_spies():
    real_spawn, real_run_once = od.spawn, od.run_once

    def spawn(cmd, env, cwd, stderr_path):
        cfg_text = env.get("OPENCODE_CONFIG_CONTENT", "")
        mcp_env = (json.loads(cfg_text).get("mcp", {}).get("jobo", {}) or {}).get("environment", {})
        sess = mcp_env.get("JOBO_BW_SESSION_FILE", "")
        rec = {"vault_token": Site.cur["vault"].token, "cmd": list(cmd), "session_file": sess,
               "env_bw_names": sorted(k for k in env if k in od.STRIPPED_ENV or k.startswith("BW_")
                                      or od.SECRET_JOBO_ENV_RE.match(k))}
        tok = rec["vault_token"]
        rec["token_in_argv"] = any(tok in a for a in cmd)
        rec["token_in_config"] = tok in cfg_text
        rec["token_in_env"] = any(tok in str(v) for v in env.values())
        if sess and Path(sess).is_file():
            rec["session_mode"] = oct(Path(sess).stat().st_mode & 0o777)
            rec["dir_mode"] = oct(Path(sess).parent.stat().st_mode & 0o777)
            rec["session_holds_token"] = Path(sess).read_text().strip() == tok
        SPAWNS.append(rec)
        add_text(f"spawn argv+config+env names (job {Site.cur['job_id']})",
                 json.dumps({"cmd": cmd, "config": cfg_text, "env": {k: str(v) for k, v in env.items()}}))
        env = {**env, **OPENCODE_ISOLATION, "FAKE_BW_DIR": str(Site.cur["vault"].dir)}
        return real_spawn(cmd, env, cwd, stderr_path)

    def run_once(**kw):
        report = real_run_once(**kw)
        work = Path(kw["work_dir"])
        priv = work / od.PRIVATE_DIR
        WORK_SNAPSHOTS.append({
            "job_id": Site.cur["job_id"], "state": report.state, "ended": report.ended, "steps": report.steps,
            "session_file_left": sorted(p.name for p in priv.glob("*")) if priv.exists() else [],
            "files": sorted(p.name for p in work.rglob("*") if p.is_file())})
        add_tree(f"workdir job {Site.cur['job_id']}", work)  # before the driver deletes it
        return report

    od.spawn, od.run_once = spawn, run_once
    return real_spawn, real_run_once


def procs(pattern: str) -> set[str]:
    out = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True).stdout.split()
    return {p for p in out if p != str(os.getpid())}


# --- scenarios ---------------------------------------------------------------------------------------


def run_job(kind: str, job_id: int, items: list, state: str, cdp: str, port: int) -> dict:
    host = HOSTS[kind]
    vault = Vault(items, state=state, token=TOKEN)
    os.environ["BW_SESSION"] = vault.token  # jobo's own session: the driver must hand it on as a 0600 file only
    form = {"signin": "signin", "signup": "signup", "reset": "reset", "locked": "signin"}[kind]
    Site.cur = {"vault": vault, "job_id": job_id, "port": port, "form": form, "replies": {}, "labels": {}, "errors": [],
                "script": make_script(kind, host)}
    cur = Site.cur
    resume = str(PERSONAL / "resume.pdf")
    url = f"http://{host}:{port}/apply?form={form}&canary={CANARY}"
    user = prompts_tools.user_prompt(job_id=job_id, company="Local Co", title="Eng", url=url, resume_path=resume,
                                     cover_path=None, step_budget=agent_driver.step_budget(is_retry=False, budget_boost=False))
    before_ts, before_oc = procs("module4/tool_server.py"), procs("opencode")
    t0 = time.monotonic()
    outcome = od.run_apply_agent(system_prompt=prompts_tools.system_prompt(), user_prompt=user, cdp_url=cdp, job_id=job_id,
                                 resume_path=resume, source_url=url, company="Local Co")
    cur["seconds"] = round(time.monotonic() - t0, 1)
    cur["outcome"], cur["host"], cur["vault_obj"] = outcome, host, vault
    cur["dom"] = dom_values(cdp, host)
    left = set()
    for _ in range(60):  # the driver kills the servers by pid; give a slow machine a moment to reap them
        left = (procs("module4/tool_server.py") - before_ts) | (procs("opencode") - before_oc)
        if not left:
            break
        time.sleep(0.25)
    cur["leftover"] = sorted(left)
    add_text(f"outcome job {job_id}", repr(outcome) + "\n" + json.dumps(
        {"detail": outcome.detail, "fields_filled": outcome.fields_filled, "status": outcome.status}, default=str))
    cur["snapshot"] = WORK_SNAPSHOTS[-1] if WORK_SNAPSHOTS else {}
    return cur


def fill_replies(cur: dict, label_prefix: str = "fill") -> dict[str, str]:
    """label -> the reply the model got for that call (text of the next request)."""
    return {cur["labels"][i]: cur["replies"].get(i, "") for i in sorted(cur["labels"]) if cur["labels"][i].startswith(label_prefix)}


def common_checks(tag: str, cur: dict) -> None:
    o = cur["outcome"]
    check(f"{tag}: no scripting error, the model ran its whole script",
          not cur["errors"] and len(cur["labels"]) == len(cur["script"]), cur["errors"] or cur["labels"])
    check(f"{tag}: the job ended on the model's finish call (a verdict, not a timeout)",
          cur["snapshot"].get("ended") in ("finished", "eof") and "no verdict" not in o.detail, f"{cur['snapshot'].get('ended')} {o.detail}")
    sp = SPAWNS[-1]
    check(f"{tag}: opencode got no BW_*/session/secret env, and the token is not in its argv, config or env",
          not sp["env_bw_names"] and not sp["token_in_argv"] and not sp["token_in_config"] and not sp["token_in_env"], sp["env_bw_names"])
    check(f"{tag}: the tool server got the session as a 0600 file in a 0700 dir (never the key)",
          sp.get("session_mode") == "0o600" and sp.get("dir_mode") == "0o700" and sp.get("session_holds_token"), sp)
    check(f"{tag}: the session file is gone after the job and the work dir held no key",
          cur["snapshot"].get("session_file_left") == [], cur["snapshot"].get("session_file_left"))
    check(f"{tag}: no tool server / opencode process left behind", not cur["leftover"], cur["leftover"])
    check(f"{tag}: the page was served under the mapped host", cur["host"] in Site.hosts_seen, Site.hosts_seen)
    # the page host the vault lookup used is the page's own host, so the stub saw `list items --search <host>`
    argv = cur["vault_obj"].argv_log()
    check(f"{tag}: the stub saw the session only in the environment (has_session, token never in argv)",
          any(a["has_session"] for a in argv) and TOKEN not in cur["vault_obj"].argv_text(), len(argv))


def scenario_signin(cdp, port):
    print("\n[1] sign_in: site item for the exact host (a look-alike tenant item exists)", flush=True)
    items = [login_item("alpha jobs", HOSTS["signin"], EMAIL, PW["site_alpha"]),
             login_item("eu tenant", "eu." + HOSTS["signin"], EMAIL, PW["lookalike"]),
             login_item(STANDARD_NAME, None, "", PW["standard"])]
    cur = run_job("signin", 99971, items, "unlocked", cdp, port)
    common_checks("1", cur)
    dom, rep = cur["dom"], fill_replies(cur)
    check("1: the password box holds the site item's password (jobo typed it)", dom.get("si_pw") == PW["site_alpha"], dom.get("si_pw") == PW["lookalike"])
    check("1: not the look-alike tenant's, not the standard one", dom.get("si_pw") not in (PW["lookalike"], PW["standard"]))
    check("1: the email box was left alone", dom.get("si_user") == "")
    check("1: the model's only reply to fill_password was exactly `filled`", rep.get("fill_pw", "").strip() == "filled", rep)
    after_view = cur["replies"].get(3, "")
    pw_line = next((ln for ln in after_view.splitlines() if 'textbox "Password"' in ln), "")
    check("1: the page view after the fill lists the password box ...", bool(pw_line), after_view)
    check("1: ... with no value and no length hint (no bullets, nothing after the ref)",
          bool(pw_line) and "\u2022" not in pw_line and not re.search(r"\]:\s*\S", pw_line), pw_line)
    cmds = [(a["argv"] + [""])[1:3] for a in cur["vault_obj"].argv_log()]
    check("1: the vault was only read (no create / edit)", not any(c[0] in ("create", "edit") for c in cmds), cmds)
    o = cur["outcome"]
    check("1: outcome is the model's own finish (stuck, no Bitwarden blocker)",
          o.status == "stuck" and "e2e probe: sign-in password filled" in o.detail and not (cur["snapshot"]["state"].get("bitwarden_blocker")),
          o.detail)
    return cur


def scenario_signup(cdp, port):
    print("\n[2] create_account: no site item -> standard password in both boxes, item saved before the first keystroke", flush=True)
    items = [login_item(STANDARD_NAME, None, "", PW["standard"])]
    cur = run_job("signup", 99972, items, "unlocked", cdp, port)
    common_checks("2", cur)
    dom, rep, host = cur["dom"], fill_replies(cur), HOSTS["signup"]
    check("2: the password box holds the standard password", dom.get("su_pw") == PW["standard"], dom.get("su_pw"))
    check("2: the confirm box holds the same password", dom.get("su_pw2") == PW["standard"])
    check("2: the disabled and the hidden password inputs stayed empty", dom.get("su_dis") == "" and dom.get("su_hidden") == "")
    check("2: the email box (also a text field) was never given a password", dom.get("su_user") == "")
    check("2: replies: `filled` for password and confirm",
          rep.get("fill_pw", "").strip() == "filled" and rep.get("fill_confirm", "").strip() == "filled", rep)
    check("2: a non-password field is refused", "refused" in rep.get("fill_email_box", "") and "not a password field" in rep.get("fill_email_box", ""), rep)
    check("2: a disabled password field is refused", rep.get("fill_disabled", "").startswith("refused") and "disabled" in rep.get("fill_disabled", ""), rep)
    mine = [i for i in cur["vault_obj"].items() if any(u.get("uri", "").endswith(host) or host in u.get("uri", "")
                                                         for u in (i.get("login") or {}).get("uris", []))]
    check("2: the vault now has exactly one item for the site host", len(mine) == 1, len(mine))
    item = mine[0] if mine else {"login": {}}
    check("2: ... with the candidate's email as username and the standard password",
          item["login"].get("username") == EMAIL and item["login"].get("password") == PW["standard"], item["login"].get("username"))
    check("2: ... and a note that account creation may not have completed", "may not have completed" in (item.get("notes") or ""), item.get("notes"))
    first = (cur.get("first_input") or {}).get("su_pw")
    saved_first = bool(first) and any(v[3] == EMAIL and v[0] == PW["standard"] and any(host in u for u in v[2]) for v in first.values())
    check("2: the site item already existed at the FIRST keystroke in the page (saved before typed)", saved_first, first is None)
    log = cur["vault_obj"].argv_log()
    creates = [a for a in log if a["argv"][1:3] == ["create", "item"]]
    check("2: `bw create item` got its data on stdin, not in argv", len(creates) == 1 and creates[0]["stdin_bytes"] > 0 and len(creates[0]["argv"]) == 3, creates)
    check("2: the standard item itself was not touched",
          cur["vault_obj"].item_named(STANDARD_NAME)["login"]["password"] == PW["standard"])
    return cur


def scenario_reset(cdp, port):
    print("\n[3] reset: new + confirm equal, differ from the old password; vault updated first, old one in history", flush=True)
    items = [login_item("gamma jobs", HOSTS["reset"], EMAIL, PW["old_gamma"], item_id="item-gamma"),
             login_item(STANDARD_NAME, None, "", PW["standard"])]
    cur = run_job("reset", 99973, items, "unlocked", cdp, port)
    common_checks("3", cur)
    dom, rep = cur["dom"], fill_replies(cur)
    item = next((i for i in cur["vault_obj"].items() if i.get("id") == "item-gamma"), {"login": {}})
    new = (item["login"] or {}).get("password") or ""
    if new:
        PW["generated_reset"] = new  # now a sentinel too (read from the vault, as the task says)
    check("3: replies: `filled` for new and confirm", rep.get("fill_new", "").strip() == "filled" and rep.get("fill_confirm", "").strip() == "filled", rep)
    check("3: new and confirm boxes hold the same value", bool(dom.get("rs_pw")) and dom.get("rs_pw") == dom.get("rs_pw2"))
    check("3: ... which is the new password now in the vault item", dom.get("rs_pw") == new and bool(new))
    check("3: ... and differs from the old password", new != PW["old_gamma"] and dom.get("rs_pw") != PW["old_gamma"])
    check("3: the generated password is long and mixed (>=16, upper, lower, digit, symbol)",
          len(new) >= 16 and re.search(r"[A-Z]", new) and re.search(r"[a-z]", new) and re.search(r"\d", new) and re.search(r"[^A-Za-z0-9]", new))
    hist = item.get("passwordHistory") or []
    check("3: the old password is in the item's passwordHistory", any(h.get("password") == PW["old_gamma"] for h in hist), len(hist))
    check("3: still exactly one item for the host (updated, not duplicated)",
          sum(1 for i in cur["vault_obj"].items() if any(HOSTS["reset"] in u.get("uri", "") for u in (i.get("login") or {}).get("uris", []))) == 1)
    first = (cur.get("first_input") or {}).get("rs_pw")
    updated_first = bool(first) and first.get("item-gamma") and first["item-gamma"][0] != PW["old_gamma"] \
        and any(h.get("password") == PW["old_gamma"] for h in (first["item-gamma"][1] or []))
    check("3: the vault already held the new password (old in history) at the FIRST keystroke", updated_first, first is None)
    edits = [a for a in cur["vault_obj"].argv_log() if a["argv"][1:3] == ["edit", "item"]]
    check("3: `bw edit item` got its data on stdin, not in argv", len(edits) == 1 and edits[0]["stdin_bytes"] > 0 and len(edits[0]["argv"]) == 4, edits)
    return cur


def scenario_locked(cdp, port):
    print("\n[4] locked vault: refused, finish(stuck, ...), outcome + needs-you name Bitwarden", flush=True)
    items = [login_item("delta jobs", HOSTS["locked"], EMAIL, PW["site_delta"]),
             login_item(STANDARD_NAME, None, "", PW["standard"])]
    cur = run_job("locked", 99974, items, "locked", cdp, port)
    common_checks("4", cur)
    dom, rep, o = cur["dom"], fill_replies(cur), cur["outcome"]
    host = HOSTS["locked"]
    check("4: fill_password was refused with `Bitwarden is locked`", rep.get("fill_pw", "").startswith("refused") and "Bitwarden is locked" in rep.get("fill_pw", ""), rep)
    check("4: the refusal tells the model to finish stuck with the needs-an-account-password detail",
          f"needs an account password: {host} (Bitwarden is locked)" in rep.get("fill_pw", ""), rep)
    check("4: nothing was typed", dom.get("si_pw") == "")
    state = cur["snapshot"].get("state", {})
    check("4: the tool server's state file recorded the blocker", state.get("bitwarden_blocker") == {"reason": "Bitwarden is locked", "host": host},
          state.get("bitwarden_blocker"))
    check("4: the driver outcome is stuck with `needs an account password: <host> (Bitwarden is locked)`",
          o.status == "stuck" and o.detail.startswith(f"needs an account password: {host} (Bitwarden is locked)"), (o.status, o.detail))
    need = needs_you.need_for_outcome(o.status, o.detail, f"http://{host}/job")
    check("4: needs_you lists it as a sign-in need whose reason names Bitwarden is locked",
          need is not None and need.kind == needs_you.SIGNIN and "Bitwarden is locked" in need.reason, need)
    cmds = {a["argv"][1] for a in cur["vault_obj"].argv_log() if len(a["argv"]) > 1}
    check("4: the stub vault saw only `status` calls (no list / get / create / edit)", cmds <= {"status"}, cmds)
    if need is not None:
        add_text("need job 99974", repr(need) + need.needed + need.detail)
    return cur


# --- final scan ----------------------------------------------------------------------------------------


def final_scan(vault_dirs: list[Path]) -> None:
    print("\n[5] grep every artifact for the sentinel passwords and the session token", flush=True)
    # 5a: the grep itself works, on every form (synthetic) ...
    probe = "Zz-" + secrets.token_hex(4) + "&<>\"\\'!"
    missed = [k for k, v in variants(probe).items() if not grep(("junk " + v + " junk").encode(), {"p": probe})]
    # inside a JSON document (what opencode's db and the event logs hold), the raw text is escaped
    missed += ["in-json-" + k for k in ("raw", "upper") if not grep(json.dumps({"x": variants(probe)[k]}).encode(), {"p": probe})]
    check("5a: the grep finds a sentinel in each of its forms (raw/lower/UPPER/quote/quote_plus/b64 x4/html/json)", not missed, missed)
    check("5a: ... and does not flag unrelated text", not grep(b"nothing to see here " + os.urandom(64), {"p": probe}))
    # ... and on the real positive controls: only vault.json may hold a password
    vault_text = b"".join((d / "vault.json").read_bytes() for d in vault_dirs)
    check("5a: positive control: the stub's vault.json holds the sentinels (site, standard, look-alike, old, delta)",
          all(grep(vault_text, {n: PW[n]}) for n in ("site_alpha", "standard", "lookalike", "old_gamma", "site_delta")), grep(vault_text, PW))
    check("5a: positive control: vault.json holds the generated reset password and the session token",
          bool(grep(vault_text, {"g": PW.get("generated_reset", "<none>")})) and bool(grep(vault_text, {"t": TOKEN})))
    check("5a: positive control: the probe page's DOM held each password the jobs typed",
          all(DOM_SEEN.get(n) for n in ("site_alpha", "standard", "generated_reset")), DOM_SEEN)
    # opencode really stored its session inside the isolated tree: the URL the model opened (canary) is there
    oc_files = {label: data for label, data in ARTIFACTS if label.startswith("opencode ")}
    canary_hits = [label for label, data in oc_files.items() if CANARY.encode() in data]
    check("5b: opencode's storage is inside the isolated tree and greppable (the canary URL is in it)", bool(canary_hits), len(oc_files))
    print(f"       opencode files scanned: {len(oc_files)}; canary found in: {[Path(c).name for c in canary_hits][:5]}", flush=True)
    tool_text_hits = [label for label, data in oc_files.items() if b"Choose a new password" in data and b"Bitwarden is locked" in data]
    check("5b: opencode stored what the tools returned to the model (page view, refusal text): a leaked password there would be found",
          bool(tool_text_hits), len(oc_files))
    user_store = Path.home() / ".local/share/opencode"  # read-only look for this run's canary, nothing printed
    outside = [f.name for f in (user_store / "opencode.db", user_store / "opencode.db-wal", user_store / "log")
               if f.is_file() and file_contains(f, CANARY.encode())]
    outside += [f.name for f in sorted((user_store / "log").glob("*"))[-3:] if f.is_file() and file_contains(f, CANARY.encode())]
    check("5b: nothing of this run reached the user's own ~/.local/share/opencode/opencode.db", not outside)
    # 5c: the real scan
    add_text("test stdout", STDOUT_LOG.getvalue())
    add_text("test stderr", STDERR_LOG.getvalue())
    add_text("python logging", LOG_BUF.getvalue())
    for d in vault_dirs:
        add_tree(f"stub vault {d.name}", d, skip=("vault.json",))
    secret_map = {**PW, "session_token": TOKEN}
    leaks = [(label, grep(data, secret_map)) for label, data in ARTIFACTS]
    leaks = [(l, h) for l, h in leaks if h]
    total = sum(len(d) for _, d in ARTIFACTS)
    groups: dict[str, int] = {}
    for label, _ in ARTIFACTS:
        key = label.split("/")[0] if "/" in label else label
        groups[re.sub(r" job \d+| vault-\w+| \(job \d+\)", "", key)] = groups.get(re.sub(r" job \d+| vault-\w+| \(job \d+\)", "", key), 0) + 1
    print(f"       artifacts grepped: {len(ARTIFACTS)} files/blobs, {total / 1e6:.1f} MB, {len(secret_map)} sentinels x "
          f"{len(variants('x'))} forms; groups: {dict(sorted(groups.items()))}; skipped: {len(SKIPPED)}", flush=True)
    check("5c: NO sentinel password or session token appears in any artifact", not leaks, [(l, h) for l, h in leaks][:6])
    kinds = {"opencode tree": any(l.startswith("opencode ") for l, _ in ARTIFACTS),
             "events jsonl": any(l.endswith(".events.jsonl") for l, _ in ARTIFACTS),
             "events tools.log": any(l.startswith("events/") and l.endswith(".tools.log") for l, _ in ARTIFACTS),
             "model requests": any(l.startswith("fake provider requests/req_") for l, _ in ARTIFACTS),
             "work dir state": any("workdir" in l and l.endswith(".state.json") for l, _ in ARTIFACTS),
             "work dir result": any("workdir" in l and l.endswith(".result.json") for l, _ in ARTIFACTS),
             "work dir tools.log": any("workdir" in l and l.endswith(".tools.log") for l, _ in ARTIFACTS),
             "work dir stderr": any("workdir" in l and l.endswith(".stderr") for l, _ in ARTIFACTS),
             "stub argv.log": any(l.endswith("argv.log") for l, _ in ARTIFACTS),
             "stdout/stderr/logging": any(l in ("test stdout", "python logging") for l, _ in ARTIFACTS),
             "outcomes": any(l.startswith("outcome job") for l, _ in ARTIFACTS)}
    check("5c: every artifact class was really collected: " + ", ".join(kinds), all(kinds.values()), [k for k, v in kinds.items() if not v])
    bullets = [l for l, d in ARTIFACTS if l.startswith("fake provider requests/") and (("\u2022" * 3).encode() in d or b"\\u2022\\u2022\\u2022" in d)]
    check("5c: nothing the model was sent shows a masked-password bullet run (its length would leak)", not bullets,
          f"{len(bullets)} request bodies, e.g. {bullets[:2]}")
    n_req = sum(1 for l, _ in ARTIFACTS if l.startswith("fake provider requests/req_"))
    check("5c: the model-request logs cover all four jobs (>=15 requests)", n_req >= 15, n_req)


DOM_SEEN: dict[str, bool] = {}


def main() -> int:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    fake = fakeprov.Fake({"m": model}, ISO / "reqs")
    real_build = fakeprov.patch_config(fake)
    real_spawn, real_run_once = install_spies()
    chrome, cdp = launch_chrome(ISO / "profile")
    os.environ["JOBO_BROWSER_PROFILE"] = str(ISO / "profile")  # if anything "recovers" Chrome, it is THIS one
    os.environ["JOBO_BROWSER_CDP_PORT"] = cdp.rsplit(":", 1)[-1]
    vault_dirs: list[Path] = []
    t0 = time.monotonic()
    try:
        runs = []
        for fn in (scenario_signin, scenario_signup, scenario_reset, scenario_locked):
            cur = fn(cdp, srv.server_port)
            vault_dirs.append(cur["vault_obj"].dir)
            runs.append(cur)
            print(f"       ({cur['seconds']}s, {len(cur['labels'])} model turns, vault argv calls: {len(cur['vault_obj'].argv_log())})", flush=True)
        DOM_SEEN.update({
            "site_alpha": runs[0]["dom"].get("si_pw") == PW["site_alpha"],
            "standard": runs[1]["dom"].get("su_pw") == PW["standard"],
            "generated_reset": bool(PW.get("generated_reset")) and runs[2]["dom"].get("rs_pw") == PW.get("generated_reset")})
        # opencode's own storage + everything else produced
        n = add_tree("opencode home", HOME)
        for label, d in (("events", ISO / "events"), ("state", ISO / "state"), ("copies", ISO / "copies"),
                         ("apply_debug", ISO / "apply_debug"), ("fake provider requests", ISO / "reqs")):
            n += add_tree(label, d)
        for i, (label, data) in enumerate(ARTIFACTS):  # name the opencode tree files for the report
            if label.startswith("opencode home/"):
                ARTIFACTS[i] = ("opencode " + label[len("opencode home/"):], data)
        final_scan(vault_dirs)
        print(f"       total run time {time.monotonic() - t0:.0f}s", flush=True)
    finally:
        od.spawn, od.run_once, od.build_config = real_spawn, real_run_once, real_build
        chrome.terminate()
        try:
            chrome.wait(timeout=10)
        except subprocess.TimeoutExpired:
            chrome.kill()
        srv.shutdown()
        fake.close()
        bw_test_support.cleanup()
        if KEEP:
            print(f"kept {ISO}", flush=True)
        else:
            shutil.rmtree(ISO, ignore_errors=True)
    passed = sum(1 for _, ok in CHECKS if ok)
    print(f"\n{passed}/{len(CHECKS)} passed")
    for name, ok in CHECKS:
        if not ok:
            print("FAILED:", name)
    return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
