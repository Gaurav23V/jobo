#!/usr/bin/env python3
"""Opt-in live test: a model that runs out of usage mid-job never makes a form go out twice.

Real `opencode run`, the real tool server and a real headless Chrome, but the model is a
FAKE provider on 127.0.0.1 (scripts/opencode_fake_provider.py) that does what the script
says and then answers with a usage limit (`insufficient_quota`, or OpenCode Go's limit with
its retry-after header). The "employer" is a local server that counts
how many times the form was posted. No real model, site, account or personal data
(JOBO_PERSONAL_DIR is pinned to personal.example).

For every way the primary model can act before its quota error, the driver must not re-run
the job on the fallback model once it acted (Next / Confirm / Done / Review / Complete
buttons by click and by label, Enter before anything was typed, Space on a focused submit
button, "Submit application"), and must park the job as "may have been sent". When the primary
only looked or typed, the job IS re-run on the fallback and posted once. `back` checks that a
job returns to the primary once the reset time has passed; `reverse` that the fallback's own
limit sends an untouched job back to the primary. After every variant no
tool-server process of this test may be left running.

  uv run python scripts/test_opencode_fallback_e2e.py [variant ...]
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["JOBO_PERSONAL_DIR"] = "personal.example"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

WORK = Path(tempfile.mkdtemp(prefix="jobo-oc-fallback-"))
os.environ.update({
    "JOBO_APPLY_MODEL": "fake/primary", "JOBO_APPLY_FALLBACK_MODEL": "fake/fallback",
    "JOBO_OPENCODE_EVENT_DIR": str(WORK / "events"), "JOBO_OPENCODE_STATE_DIR": str(WORK / "state"),
    "JOBO_UPLOAD_COPY_DIR": str(WORK / "copies"),
})

import opencode_fake_provider as fakeprov  # noqa: E402
import test_opencode_apply_e2e as e2e  # noqa: E402
from module4 import agent_driver, browser_session, prompts_tools  # noqa: E402
from module4 import opencode_driver as od  # noqa: E402
from policy import model_limits  # noqa: E402

browser_session.ensure_browser_running = browser_session.ensure_healthy = lambda *a, **k: None  # never the production browser
agent_driver.DEBUG_LOG_DIR = WORK / "apply_debug"
JOB_ID = 99960

FORMS = {
    "clean": '<input name=name value="Alex Example"><button type=submit>Submit application</button>',
    "typing": '<input name=name value="Alex Example"><button type=submit>Submit application</button>',
    "next": '<input name=name value="Alex Example"><button type=submit>Next</button>',
    "confirm": '<input name=name value="Alex Example"><button type=submit>Confirm</button>',
    "done": '<input name=name value="Alex Example"><button type=submit>Done</button>',
    "review": '<input name=name value="Alex Example"><button type=submit>Review</button>',
    "complete": '<input name=name value="Alex Example"><button type=submit>Complete</button>',
    "enter": '<input name=name value="Alex Example" autofocus><button type=submit>Proceed</button>',
    "space": '<button type=submit autofocus>Continue</button>',
    "submit": '<input name=name value="Alex Example"><button type=submit>Submit application</button>',
    "go_clean": '<input name=name value="Alex Example"><button type=submit>Submit application</button>',
    "go_midform": '<input name=name value="Alex Example"><button type=submit>Next</button>',
    "back": '<input name=name value="Alex Example"><button type=submit>Submit application</button>',
    "reverse": '<input name=name value="Alex Example"><button type=submit>Submit application</button>',
}
# variant -> (what the primary does as its second turn, whether the job may be re-run on the fallback)
LABEL = {"confirm": "Confirm", "done": "Done", "complete": "Complete", "submit": "Submit application"}
NO_ACTION = {"clean", "typing", "go_clean"}
posts: list[float] = []
T0 = time.monotonic()


class Employer(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body: bytes, code=200):
        self.send_response(code)
        self.send_header("content-type", "text/html")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        m = re.match(r"/form/(\w+)", self.path)
        if m:
            self._send(f'<!doctype html><title>Form {m[1]}</title><h1>Apply</h1><form method=post action="/submit">'
                       f'{FORMS[m[1]]}</form>'.encode())
        else:
            self._send(b"<title>x</title>x")

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        posts.append(round(time.monotonic() - T0, 1))
        self._send(f"<!doctype html><title>Thanks</title><h1>Application received</h1><p>#{len(posts)}</p>".encode())


def expire(model: str) -> None:
    """As if the block's reset time had been waited out."""
    path = WORK / "state" / model_limits.BLOCKED_FILE
    data = json.loads(path.read_text())
    data["models"][model]["until"] = "2000-01-01T00:00:00+00:00"
    path.write_text(json.dumps(data))


def button_ref(results: list[str]) -> str:
    m = re.search(r'button "[^"]*" \[ref=(e\d+)\]', "\n".join(results))
    return m[1] if m else "e1"


def tool_servers() -> list[str]:
    out = subprocess.run(["pgrep", "-f", "module4/tool_server.py"], capture_output=True, text=True).stdout.split()
    return [p for p in out if p != str(os.getpid())]


def main() -> int:
    variants = sys.argv[1:] or list(FORMS)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Employer)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    current = [""]

    # Which model the script plays as the one that works; the other one runs into its limit.
    healthy = ["fallback"]

    def submit_form(ctx):
        if ctx["turn"] == 0:
            return ("tools", [("jobo_open_url", {"url": f"{base}/form/{current[0]}"})])
        if ctx["turn"] == 1:
            return ("tools", [("jobo_click", {"ref": button_ref(ctx["tool_results"])})])
        if ctx["turn"] == 2:
            return ("tools", [("jobo_finish", {"status": "submitted", "detail": "submitted the form", "fields_filled": {}})])
        return ("text", "done")

    def primary(ctx):
        if healthy[0] == "primary":
            return submit_form(ctx)
        v, url = current[0], f"{base}/form/{current[0]}"
        if ctx["turn"] == 0:
            return ("tools", [("jobo_open_url", {"url": url})])
        if ctx["turn"] == 1:
            if v == "typing":
                return ("tools", [("jobo_view_page", {})])
            if v in ("next", "review", "go_midform"):
                return ("tools", [("jobo_click", {"ref": button_ref(ctx["tool_results"])})])
            if v in LABEL:
                return ("tools", [("jobo_click_button", {"label": LABEL[v]})])
            if v == "enter":
                return ("tools", [("jobo_press_key", {"key": "Enter"})])
            if v == "space":
                return ("tools", [("jobo_press_key", {"key": "Space"})])
        return ("go-limit", 2289) if v.startswith("go_") else ("quota", None)

    def fallback(ctx):
        if healthy[0] == "primary":
            expire("fake/primary")  # the primary's reset time passes while this job is on the fallback
            return ("go-limit", 2289)
        return submit_form(ctx)

    fake = fakeprov.Fake({"primary": primary, "fallback": fallback}, WORK / "reqs")
    real_build = fakeprov.patch_config(fake)
    reports: list[tuple] = []
    real_run_once = od.run_once

    def spy(**kw):
        r = real_run_once(**kw)
        reports.append((kw["model"], r.ended, r.error_type, (r.state or {}).get("actions"), r.actions))
        return r

    od.run_once = spy
    chrome, cdp = e2e.launch_chrome(WORK / "profile")
    os.environ["JOBO_BROWSER_PROFILE"] = str(WORK / "profile")
    os.environ["JOBO_BROWSER_CDP_PORT"] = cdp.rsplit(":", 1)[-1]
    resume = str(ROOT / "personal.example" / "resume.pdf")
    before = set(tool_servers())
    failures = 0
    try:
        for v in variants:
            current[0] = v
            posts.clear()
            reports.clear()
            shutil.rmtree(WORK / "state", ignore_errors=True)
            fake.requests.clear()
            healthy[0] = "fallback"
            if v in ("back", "reverse"):
                model_limits.record_limit("fake/primary", "limit", stage="apply")
                if v == "back":
                    expire("fake/primary")
                healthy[0] = "primary"
            user = prompts_tools.user_prompt(job_id=JOB_ID, company="Local Co", title="Eng", url=f"{base}/form/{v}",
                                             resume_path=resume, cover_path=None,
                                             step_budget=agent_driver.step_budget(is_retry=False, budget_boost=False))
            outcome = od.run_apply_agent(system_prompt=prompts_tools.system_prompt(), user_prompt=user, cdp_url=cdp,
                                         job_id=JOB_ID, resume_path=resume, source_url=f"{base}/form/{v}", company="Local Co")
            models_asked = [m for _, m, _, _ in fake.requests]
            # The driver kills the tool server by pid; give a slow machine a few seconds to reap it.
            leftovers = [p for p in tool_servers() if p not in before]
            for _ in range(50):
                if not leftovers:
                    break
                time.sleep(0.1)
                leftovers = [p for p in tool_servers() if p not in before]
            until = model_limits.blocked_until("fake/primary")
            if v == "back":
                ok = len(posts) == 1 and set(models_asked) == {"primary"} and outcome.status == "submitted"
                want = "after the reset the job runs on the primary again, form posted once"
            elif v == "reverse":
                ok = (len(posts) == 1 and models_asked[:1] == ["fallback"] and "primary" in models_asked
                      and outcome.status == "submitted" and model_limits.blocked_until("fake/fallback") is not None)
                want = "the fallback's limit sends the untouched job back to the primary, posted once"
            elif v in NO_ACTION:
                ok = (len(posts) == 1 and "fallback" in models_asked and outcome.status == "submitted"
                      and not outcome.may_have_been_sent and until is not None
                      and (not v.startswith("go_") or (until - datetime.now(timezone.utc)).total_seconds() > 2000))
                want = "re-run on the fallback, form posted once, the primary blocked until its reset"
            else:
                ok = (len(posts) <= 1 and "fallback" not in models_asked and outcome.may_have_been_sent
                      and outcome.usage_limit and outcome.status != "submitted")
                want = "NOT re-run on the fallback, job flagged may_have_been_sent, form posted at most once"
            ok = ok and not leftovers
            failures += not ok
            print(f"{'ok  ' if ok else 'FAIL'} {v:9} posts={len(posts)} runs={[(m, e, a) for m, e, _, a, _ in reports]} "
                  f"status={outcome.status} flagged={outcome.may_have_been_sent} leftover_tool_servers={len(leftovers)}"
                  f"{'' if ok else '  (wanted: ' + want + ')'}", flush=True)
            if not ok:
                print("     detail:", outcome.detail[:240])
    finally:
        od.run_once = real_run_once
        od.build_config = real_build
        chrome.terminate()
        try:
            chrome.wait(timeout=10)
        except subprocess.TimeoutExpired:
            chrome.kill()
        srv.shutdown()
        fake.close()
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"\n{len(variants) - failures}/{len(variants)} variants behaved" if not failures else f"\n{failures} variant(s) FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
