#!/usr/bin/env python3
"""LinkedIn Easy Apply must send THIS job's resume (TODO item 18).

2026-10-11: 13 of 27 applications went out through Easy Apply with LinkedIn's
saved, pre-selected resume (the user's old one) and zero uploads; each was sent with
`NEED_CLICK: Submit application`. This suite replays that against
scripts/easy_apply_probe.html, a replica of the real modal (captured read-only
2026-10-12: pre-selected saved cards incl. "resume.pdf", "Upload resume"
button with NO file input in the DOM, radios, Next/Review/"Submit
application"), served by a local server that records what was uploaded and
submitted, under the host www.linkedin.com (mapped to 127.0.0.1) in its own
headless Chromium on a random port. Never 9333.

The tools are the real ToolServer's (module4/tool_server.py: upload_file,
click_button, click, press_key, finish) driven one call at a time in place of
the model, so the real upload and click handoffs act on the page. The guards'
pre-call chain (module4/guards) is called through guards.pre_call.

Part 1 is offline (names, rule table, prompt, guard parsing); part 2 drives
the replica. On origin/main the bad path SUBMITS with resume.pdf, so the
browser checks fail there.
"""
from __future__ import annotations

import sys as _tb_sys, pathlib as _tb_pl
_tb_sys.path.insert(0, str(_tb_pl.Path(__file__).resolve().parent))
import testbrowser as _tb  # noqa: E402
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from module4 import agent_driver, guards, prompts_tools, tool_server, upload_names  # noqa: E402
from module4.guards import resume_guard  # noqa: E402

PROBE = Path(__file__).with_name("easy_apply_probe.html")
JOB_ID = 1543

results: list[bool] = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"  [{detail}]" if detail and not ok else ""), flush=True)


def guarded(name, fn):
    """Run one check group; an exception (e.g. a missing module on an old
    branch) is a FAIL of that group, not a crash of the suite."""
    try:
        fn()
    except Exception as e:
        check(f"{name} (raised {type(e).__name__}: {str(e)[:160]})", False)


# --- local LinkedIn stand-in ---------------------------------------------------


class Server:
    def __init__(self):
        self.uploads: list[dict] = []
        self.submits: list[dict] = []
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype="text/html"):
                data = body.encode() if isinstance(body, str) else body
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path == "/jobs/view/1/":
                    self._send(200, PROBE.read_text())
                elif path == "/ats":
                    self._send(200, "<!doctype html><title>Acme ATS</title><h1>Apply</h1>"
                                    "<form><label>Resume <input type=file id=resume name=resume "
                                    "accept='.pdf'></label><button type=submit>Submit application"
                                    "</button></form>")
                else:
                    self._send(404, "nope")

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                path = self.path.split("?", 1)[0]
                if path == "/api/upload":
                    msg = BytesParser(policy=email_policy).parsebytes(
                        b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
                    for part in msg.iter_parts():
                        if part.get_filename():
                            data = part.get_payload(decode=True)
                            srv.uploads.append({"name": part.get_filename(),
                                                "sha256": hashlib.sha256(data).hexdigest()})
                            self._send(200, json.dumps({"id": len(srv.uploads)}), "application/json")
                            return
                    self._send(400, "no file")
                elif path == "/api/submit":
                    srv.submits.append(json.loads(body or b"{}"))
                    self._send(200, "{}", "application/json")
                else:
                    self._send(404, "nope")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def reset(self):
        self.uploads.clear()
        self.submits.clear()


class Page:
    """Tiny CDP helper on the browser's one page target."""

    def __init__(self, cdp: str):
        self.cdp = cdp

    def _ws(self):
        from module4 import uploader
        pages = [t for t in json.load(urllib.request.urlopen(self.cdp + "/json/list", timeout=5))
                 if t["type"] == "page"]
        return uploader._Cdp(pages[0]["webSocketDebuggerUrl"])

    def eval(self, expr):
        with self._ws() as c:
            msg = c.call("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        return ((msg.get("result") or {}).get("result") or {}).get("value")

    def goto(self, url, settle=0.8):
        with self._ws() as c:
            c.call("Page.enable")
            c.call("Page.navigate", {"url": url})
        for _ in range(50):
            time.sleep(0.1)
            if self.eval("document.readyState") == "complete" and url.split("?")[0] in (self.eval("location.href") or ""):
                break
        time.sleep(settle)

    def open_modal(self):
        self.eval("document.getElementById('easy').click()")
        time.sleep(0.3)

    def selected(self):
        return self.eval("(() => { const r = document.querySelector('#modal fieldset input[type=radio]:checked');"
                         " return r ? r.getAttribute('aria-label') : null; })()")

    def submit_point(self):
        return self.eval("(() => { const b = document.getElementById('submit').getBoundingClientRect();"
                         " return [b.left + b.width/2, b.top + b.height/2]; })()")


# --- the real tool server, driven call by call ------------------------------------

WORK: list[Path] = []  # [tmp dir], set by main()
_servers = [0]


def tools(cdp: str, resume: Path, job_id: int = JOB_ID):
    """A real ToolServer for this job, on a fresh resume guard state."""
    _servers[0] += 1
    work = WORK[0] / f"srv{_servers[0]}"
    work.mkdir(parents=True)
    named = upload_names.prepare(job_id, str(resume))
    return tool_server.ToolServer({
        "JOBO_TOOL_CDP_URL": cdp, "JOBO_TOOL_JOB_ID": str(job_id), "JOBO_TOOL_RESUME": named,
        "JOBO_TOOL_RESULT": str(work / "result.json"), "JOBO_TOOL_STATE": str(work / "state.json"),
        "JOBO_RESUME_GUARD_FILE": str(work / "resume_guard.json")})


def call(server, name: str, **args) -> tuple[bool, str]:
    """One tool call -> (is_error, text)."""
    res = server.call_tool(name, args)
    return bool(res.get("isError")), "\n".join(c.get("text", "[image]") for c in res["content"])


def verdict(detail: str = "Easy Apply application submitted.", job_id: int = JOB_ID):
    """The agent says 'submitted': the outcome the driver would record, resume rule applied."""
    return agent_driver._check_resume_rule(agent_driver.ApplyOutcome("submitted", detail), job_id)


# --- part 1: offline ---------------------------------------------------------------


def test_names(resume: Path):
    name = upload_names.upload_name(JOB_ID, resume)
    sha = hashlib.sha256(resume.read_bytes()).hexdigest()
    check("upload name is Alex_Example_Resume_<job>_<sha6>.pdf",
          name == f"Alex_Example_Resume_{JOB_ID}_{sha[:6]}.pdf", name)
    copy = Path(upload_names.prepare(JOB_ID, str(resume)))
    check("named copy is byte-identical to module3_resume_pdf_path",
          copy.name == name and copy.read_bytes() == resume.read_bytes() and copy != resume, str(copy))
    check("prepare is idempotent on the named copy", upload_names.prepare(JOB_ID, str(copy)) == str(copy))
    check("another job gets another name", upload_names.upload_name(JOB_ID + 1, resume) != name)
    check("cover letter copy is named Alex_Example_Cover_Letter_<job>_<sha6>.pdf",
          Path(upload_names.prepare(JOB_ID, str(resume), "cover")).name.startswith(f"Alex_Example_Cover_Letter_{JOB_ID}_"))
    check("missing source passes through unchanged", upload_names.prepare(JOB_ID, "/nope/r.pdf") == "/nope/r.pdf")


def test_rule():
    g = resume_guard
    ours = f"Alex_Example_Resume_{JOB_ID}_abc123.pdf"
    card = lambda n, c: {"name": n, "checked": c}  # noqa: E731
    pre = {"modal": True, "cards": [card("resume.pdf", True), card(ours, False)], "selected": ["resume.pdf"]}
    rows = [
        ("pre-selected saved resume.pdf: refuse", pre, False, False),
        ("our card selected: allow", {"modal": True, "cards": [card(ours, True)], "selected": [ours]}, False, True),
        ("no card selected: refuse", {"modal": True, "cards": [card(ours, False)], "selected": []}, True, False),
        ("review step shows our file: allow", {"modal": True, "shown_docs": [ours]}, False, True),
        ("review step shows resume.pdf: refuse", {"modal": True, "shown_docs": ["resume.pdf"]}, True, False),
        ("review shows our cover letter only, verified: allow",
         {"modal": True, "shown_docs": [f"Alex_Example_Cover_Letter_{JOB_ID}_ffffff.pdf"]}, True, True),
        ("no resume on step, never verified: refuse", {"modal": True}, False, False),
        ("no resume on step, verified earlier: allow", {"modal": True}, True, True),
        ("no Easy Apply modal: allow", {"modal": False}, False, True),
        ("a saved card named like ours but another job: refuse",
         {"modal": True, "cards": [card(f"Alex_Example_Resume_{JOB_ID + 7}_abc123.pdf", True)],
          "selected": [f"Alex_Example_Resume_{JOB_ID + 7}_abc123.pdf"]}, True, False),
    ]
    for label, state, verified, want in rows:
        ok, reason = g.judge(state, ours, verified)
        check(f"rule: {label}", ok is want, reason)


def test_prompt(resume: Path):
    sp = " ".join(prompts_tools.system_prompt().split())
    check("prompt: Easy Apply resume step always calls upload_file('resume')",
          "LinkedIn Easy Apply resume step" in sp and "upload_file('resume')" in sp and "pre-selects one" in sp)
    check("prompt: never click another card / never deselect ours",
          "never click another resume card and never deselect ours" in sp)
    check("prompt: generic rule for every ATS (saved resume / resume from profile)",
          "use resume from profile" in sp and "previously saved resume" in sp)
    named = upload_names.prepare(JOB_ID, str(resume))
    up = prompts_tools.user_prompt(job_id=JOB_ID, company="Acme", title="Dev", url="u", resume_path=named, cover_path=None)
    check("task prompt names this job's upload file", f"resume_upload_name: {Path(named).name}" in up, up[:300])
    check("no em dash in the prompt", "\u2014" not in sp.replace("No em dashes (\u2014), ever", ""))


def test_guard_parsing():
    rg = resume_guard
    guards.account_guard.remember_refs('- button "Submit application" [ref=e9]\n- button "Next" [ref=e10]')
    gated = lambda t, a: rg._submit_attempt(t, a, guards.ref_name)[0]  # noqa: E731
    check("guards: a click on the Submit ref is gated", gated("browser_click", {"ref": "@e9"}))
    check("guards: a click on Next is not gated", not gated("browser_click", {"ref": "e10"}))
    check("guards: a console script clicking Submit is gated",
          gated("browser_console", {"expression": "[...document.querySelectorAll('button')].find(b=>/Submit/.test(b.innerText)).click()"}))
    check("guards: a read-only console script is not gated",
          not gated("browser_console", {"expression": "document.title"}))
    old = os.environ.pop("JOBO_UPLOAD_RESUME_NAME", None)
    try:
        check("guards: outside a jobo apply run the guard does nothing",
              rg.check_tool_call("browser_click", {"ref": "e9"}, guards.ref_name) is None)
    finally:
        if old is not None:
            os.environ["JOBO_UPLOAD_RESUME_NAME"] = old


# --- part 2: the replica in a real browser ---------------------------------------


def test_bad_path_single_step(cdp, srv, page, base, resume):
    """The 2026-10-11 shape: one page, saved resume.pdf pre-selected."""
    srv.reset()
    page.goto(base + "/jobs/view/1/?steps=1")
    page.open_modal()
    check("replica: resume.pdf is pre-selected and the DOM has no file input",
          page.selected() == "resume.pdf" and page.eval("document.querySelectorAll('input[type=file]').length") == 0)
    s = tools(cdp, resume)
    _, first = call(s, "click_button", label="Submit application")
    sel_after_refusal = page.selected()
    _, upload_reply = call(s, "upload_file", kind="resume")
    sel_after_upload = page.selected()
    call(s, "click_button", label="Submit application")
    want = upload_names.upload_name(JOB_ID, resume)
    sha = hashlib.sha256(resume.read_bytes()).hexdigest()
    check("bad path: click_button Submit with the saved resume.pdf selected is REFUSED (no click sent)",
          first.startswith("CLICK_FAILED") and "Easy Apply Submit refused" in first
          and "resume.pdf" in first and sel_after_refusal == "resume.pdf",
          first[:200] or f"submits={srv.submits}")
    check("refusal tells the agent to call upload_file('resume')", "upload_file" in first, first[:300])
    check("upload: the server received exactly one file, named for this job",
          [u["name"] for u in srv.uploads] == [want], str(srv.uploads))
    check("upload: the uploaded bytes are the job's own resume (sha256 match)",
          bool(srv.uploads) and srv.uploads[0]["sha256"] == sha)
    check("upload: our new card is the selected one and the agent is told so",
          sel_after_upload == want and upload_reply.startswith("UPLOAD_DONE") and want in upload_reply,
          upload_reply[:200])
    check("submit: exactly one application sent, carrying our uploaded file",
          len(srv.submits) == 1 and srv.submits[0].get("resume") == want and srv.submits[0].get("upload_id"),
          str(srv.submits))
    out = verdict()
    check("outcome records the verified Easy Apply upload, no rule violation",
          out.easy_apply_resume_verified and out.resume_uploads_ok == 1 and not out.resume_rule_violation, f"{out}")


def test_never_uploads(cdp, srv, page, base, resume):
    srv.reset()
    page.goto(base + "/jobs/view/1/?steps=1")
    page.open_modal()
    s = tools(cdp, resume)
    replies = [call(s, "click_button", label=label)[1]
               for label in ("Submit application", "", "Submit application", "Submit application", "Submit application")]
    refused = [r for r in replies if "Easy Apply Submit refused" in r]
    check("an agent that never uploads can NEVER submit (5 attempts incl. a blank click_button)",
          not srv.submits and len(refused) >= 4, f"submits={srv.submits} refused={len(refused)}")
    out = verdict()
    check("its claimed 'submitted' verdict is flagged as a resume-rule violation",
          bool(out.resume_rule_violation) and "Easy Apply" in out.resume_rule_violation, out.resume_rule_violation)


def test_switch_back(cdp, srv, page, base, resume):
    """Upload does not auto-select; later the agent clicks an old card."""
    srv.reset()
    page.goto(base + "/jobs/view/1/?steps=1&autoselect=0")
    page.open_modal()
    want = upload_names.upload_name(JOB_ID, resume)
    s = tools(cdp, resume)
    call(s, "upload_file", kind="resume")
    after_upload = page.selected()
    page.eval("document.querySelectorAll('#modal fieldset input[type=radio]')[1].click()")  # an old card
    picked = page.selected()
    _, refusal = call(s, "click_button", label="Submit application")
    _, reupload = call(s, "upload_file", kind="resume")
    after_reupload = page.selected()
    call(s, "click_button", label="Submit application")
    check("upload that LinkedIn does not auto-select: the driver selects our card itself",
          after_upload == want, str(after_upload))
    check("agent switches to an old saved card: Submit refused again",
          picked != want and "Easy Apply Submit refused" in refusal, refusal[:160])
    check("upload_file again re-selects our card without a second upload",
          after_reupload == want and len(srv.uploads) == 1 and "ALREADY_ATTACHED" in reupload,
          f"{reupload[:120]} uploads={len(srv.uploads)}")
    check("then exactly one submission, with our file",
          len(srv.submits) == 1 and srv.submits[0].get("resume") == want, str(srv.submits))


def test_multi_step(cdp, srv, page, base, resume):
    want = upload_names.upload_name(JOB_ID, resume)
    # Agent skips the resume step entirely, reaches Review.
    srv.reset()
    page.goto(base + "/jobs/view/1/?steps=4")
    page.open_modal()
    for _ in range(3):
        page.eval("[...document.querySelectorAll('#modal footer button')].find(b => !b.classList.contains('hidden') && /Next|Review/.test(b.innerText)).click()")
        time.sleep(0.1)
    s = tools(cdp, resume)
    _, refusal = call(s, "click_button", label="Submit application")
    review = page.eval("document.getElementById('review').innerText")
    check("multi-step: Review shows resume.pdf (resume step skipped) -> Submit refused",
          "resume.pdf" in (review or "") and "Easy Apply Submit refused" in refusal and not srv.submits,
          f"{review!r} {refusal[:120]}")

    # Proper flow: Next to the resume step, upload, Next, Review, Submit.
    srv.reset()
    page.goto(base + "/jobs/view/1/?steps=4")
    page.open_modal()
    s = tools(cdp, resume)
    page.eval("document.getElementById('next').click()")
    _, upload = call(s, "upload_file", kind="resume")
    page.eval("document.getElementById('next').click()")
    page.eval("document.getElementById('reviewbtn').click()")
    review = page.eval("document.getElementById('review').innerText")
    call(s, "click_button", label="Submit application")
    check("multi-step: upload on the resume step, Review shows our file, one submission with it",
          upload.startswith("UPLOAD_DONE") and want in (review or "")
          and len(srv.submits) == 1 and srv.submits[0].get("resume") == want,
          f"{upload[:100]} {review!r} {srv.submits}")


def test_guard_veto(cdp, srv, page, base, resume, tmp: Path):
    named = Path(upload_names.prepare(JOB_ID, str(resume)))
    state = tmp / "guard_state.json"
    state.write_text(json.dumps({"verified": False}))
    env = {"BROWSER_CDP_URL": cdp, "JOBO_UPLOAD_RESUME_NAME": named.name, "JOBO_RESUME_GUARD_FILE": str(state)}
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        srv.reset()
        page.goto(base + "/jobs/view/1/?steps=1")
        page.open_modal()
        guards.reset_job_state()
        guards.account_guard.remember_refs('- button "Submit application" [ref=e9]\n- button "Upload resume" [ref=e8]')
        x, y = page.submit_point()
        blocked = guards.pre_call("browser_click", {"ref": "@e9"})
        check("guard veto: a click on Submit with saved resume.pdf selected is BLOCKED",
              bool(blocked) and "resume.pdf" in blocked, str(blocked)[:200])
        cdpm = guards.pre_call("browser_cdp", {"method": "Input.dispatchMouseEvent",
                                               "params": {"type": "mousePressed", "x": x, "y": y}})
        check("guard veto: a raw CDP mouse press on Submit is BLOCKED", bool(cdpm))
        js = guards.pre_call("browser_console", {"expression": "document.getElementById('submit').click()"})
        check("guard veto: a console script clicking Submit is BLOCKED", bool(js))
        check("guard veto: clicking 'Upload resume' is never blocked",
              guards.pre_call("browser_click", {"ref": "e8"}) is None)
        check("guard veto: a mouse press elsewhere is not blocked",
              guards.pre_call("browser_cdp", {"method": "Input.dispatchMouseEvent",
                                              "params": {"type": "mousePressed", "x": 5, "y": 5}}) is None)
        # Now upload ours through the driver path and re-check.
        from module4 import easy_apply
        res = easy_apply.upload_and_select(cdp, str(named))
        check("easy_apply.upload_and_select attaches the uniquely named file and selects its card",
              res is not None and res.ok and page.selected() == named.name, res and res.detail)
        check("guard veto lifts once our card is selected",
              guards.pre_call("browser_click", {"ref": "e9"}) is None)
        check("nothing was submitted by any guard check", not srv.submits, str(srv.submits))
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_tool_veto(cdp, srv, page, base, resume):
    """The same veto through the agent's own click tool, on the live page."""
    srv.reset()
    page.goto(base + "/jobs/view/1/?steps=1")
    page.open_modal()
    s = tools(cdp, resume)
    _, view = call(s, "view_page")
    ref = lambda name: re.search(rf'- button "{name}"[^\n]*?\[ref=(e\d+)\]', view).group(1)  # noqa: E731
    err, text = call(s, "click", ref=ref("Submit application"))
    check("tool veto: click on Submit with saved resume.pdf selected is refused, nothing sent",
          err and "resume.pdf" in text and not srv.submits and page.selected() == "resume.pdf", text[:200])
    call(s, "upload_file", kind="resume")
    _, view = call(s, "view_page")
    err, text = call(s, "click", ref=ref("Submit application"))
    check("tool veto lifts once our card is selected: the same click sends one application",
          not err and len(srv.submits) == 1, f"{text[:160]} {srv.submits}")


def test_other_sites(cdp, srv, page, base, resume):
    want = upload_names.upload_name(JOB_ID, resume)
    # Same modal markup but NOT on linkedin.com: the Easy Apply gate stays out
    # of the way. The form has an "Upload resume" field and nothing was
    # uploaded, so the external gate (GHO-70) refuses instead.
    srv.reset()
    page.goto(f"http://127.0.0.1:{srv.port}/jobs/view/1/?steps=1")
    page.open_modal()
    s = tools(cdp, resume)
    _, reply = call(s, "click_button", label="Submit application")
    check("non-LinkedIn site: no Easy Apply refusal; the external resume gate holds Submit",
          not srv.submits and "Easy Apply Submit refused" not in reply
          and "Submit refused, resume not verified" in reply,
          f"{srv.submits} {reply[:120]}")
    # Generic ATS input: the uniquely named copy is what lands in the input.
    page.goto(f"http://127.0.0.1:{srv.port}/ats")
    s = tools(cdp, resume)
    _, reply = call(s, "upload_file", kind="resume")
    got = page.eval("document.getElementById('resume').files[0] && document.getElementById('resume').files[0].name")
    check("generic ATS: upload_file attaches the job-named copy (file chip shows the job id)",
          got == want and reply.startswith("UPLOAD_DONE"), f"{got} {reply[:120]}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="jobo-easyapply-", ignore_cleanup_errors=True) as tmpd:
        tmp = Path(tmpd)
        os.environ["JOBO_UPLOAD_COPY_DIR"] = str(tmp / "copies")
        resume = tmp / "artifacts" / str(JOB_ID) / "resume.pdf"
        resume.parent.mkdir(parents=True)
        resume.write_bytes(b"%PDF-1.4\n% jobo easy apply regression resume\n" + os.urandom(64) + b"\n%%EOF\n")
        WORK[:] = [tmp / "work"]

        guarded("names", lambda: test_names(resume))
        guarded("rule", test_rule)
        guarded("prompt", lambda: test_prompt(resume))
        guarded("guard parsing", test_guard_parsing)

        srv = Server()
        profile = tmp / "profile"
        proc = subprocess.Popen(
            [_tb.chromium_bin(), "--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
             "--remote-debugging-port=0", "--window-size=1280,1000", "--user-data-dir=" + str(profile),
             f"--host-resolver-rules=MAP www.linkedin.com 127.0.0.1:{srv.port}, MAP * ~NOTFOUND, "
             "EXCLUDE localhost, EXCLUDE 127.0.0.1",
             "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            portfile = profile / "DevToolsActivePort"
            for _ in range(200):
                if portfile.exists() and portfile.read_text().strip():
                    break
                time.sleep(0.05)
            cdp = "http://127.0.0.1:" + portfile.read_text().splitlines()[0]
            assert not cdp.endswith(":9333")
            page = Page(cdp)
            base = f"http://www.linkedin.com:{srv.port}"
            page.goto(base + "/jobs/view/1/?steps=1")
            check("replica is served under www.linkedin.com", page.eval("location.hostname") == "www.linkedin.com")
            guarded("bad path", lambda: test_bad_path_single_step(cdp, srv, page, base, resume))
            guarded("never uploads", lambda: test_never_uploads(cdp, srv, page, base, resume))
            guarded("switch back", lambda: test_switch_back(cdp, srv, page, base, resume))
            guarded("multi step", lambda: test_multi_step(cdp, srv, page, base, resume))
            guarded("guard veto", lambda: test_guard_veto(cdp, srv, page, base, resume, tmp))
            guarded("tool veto", lambda: test_tool_veto(cdp, srv, page, base, resume))
            guarded("other sites", lambda: test_other_sites(cdp, srv, page, base, resume))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            srv.httpd.shutdown()
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
