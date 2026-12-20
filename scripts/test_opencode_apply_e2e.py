#!/usr/bin/env python3
"""Opt-in live end-to-end test of the OpenCode apply runner on LOCAL pages only.

Runs the real model (claude-agent/sonnet or opencode-go/deepseek-v4.1-flash) through
`opencode run --standalone` with jobo's tool server against a local listing page
that opens the application form in a NEW TAB: resume upload, a custom radio that
only trusts real clicks, a combobox, a calendar-only year box, a stale "autofilled"
employer box, a postal code the candidate facts do not give, a consent checkbox and
one submit. The local server accepts the application only when every committed value
is right, the resume bytes and file name are this job's own, and it arrives once.

Never touches a real site, Gmail, jobs.db, or the production CDP port 9333, and ALWAYS
runs on personal.example (fake candidate, fake password), whatever the environment
says: the existing e2e scripts do not pin that and would send real personal data.

  uv run python scripts/test_opencode_apply_e2e.py                       # claude-agent/sonnet
  uv run python scripts/test_opencode_apply_e2e.py --model opencode-go/deepseek-v4.1-flash
  uv run python scripts/test_opencode_apply_e2e.py --model opencode-go/deepseek-v4.1-flash --concurrent 6

--concurrent N starts N child processes (like the parallel apply workers), each with its
own headless Chrome, local server and job id, and checks every one was accepted once.
Set JOBO_CHROME_BIN to pick the browser (the macOS Google Chrome app is found by default).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Pinned BEFORE any jobo module is imported: policy.personal reads it lazily, but
# never rely on that. This test must never see the real personal/ directory.
os.environ["JOBO_PERSONAL_DIR"] = "personal.example"
sys.path.insert(0, str(ROOT))

MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
RESULT_MARK = "E2E_RESULT "
BASE_JOB_ID = 99900


def chrome_binary() -> str:
    explicit = os.environ.get("JOBO_CHROME_BIN", "").strip()
    if explicit and Path(explicit).exists():
        return explicit
    if Path(MAC_CHROME).exists():
        return MAC_CHROME
    import shutil
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    raise SystemExit("no Chrome/Chromium found: set JOBO_CHROME_BIN")


def launch_chrome(profile: Path) -> tuple[subprocess.Popen, str]:
    proc = subprocess.Popen(
        [chrome_binary(), "--headless=new", "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
         f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
         "--window-size=1000,720", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    port_file = profile / "DevToolsActivePort"
    for _ in range(100):
        if port_file.exists() and port_file.read_text().strip():
            port = int(port_file.read_text().splitlines()[0])
            assert port != 9333, "refusing the production CDP port"
            return proc, f"http://127.0.0.1:{port}"
        time.sleep(0.2)
    proc.kill()
    raise SystemExit("Chrome did not start")


class LocalSite:
    """Listing + application form + a server that judges the submission."""

    def __init__(self, job_id: int, resume: Path):
        from module4 import upload_names
        self.expected_hash = hashlib.sha256(resume.read_bytes()).hexdigest()
        self.expected_name = upload_names.upload_name(job_id, resume)
        self.form_html = (Path(__file__).with_name("opencode_apply_probe.html")).read_bytes()
        self.receipts: list[dict] = []
        self.lock = threading.Lock()
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body: bytes, ctype="text/html; charset=utf-8"):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/state":
                    with site.lock:
                        self._send(200, json.dumps(site.receipts).encode(), "application/json")
                elif self.path.startswith("/apply"):
                    self._send(200, site.form_html)
                else:
                    self._send(200, b'<!doctype html><title>Job listing</title><h1>Backend Engineer, Local Test Company</h1>'
                                    b'<p>Remote. Python, PostgreSQL.</p>'
                                    b'<a href="/apply" target="_blank">Apply on company website</a>')

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                if self.path != "/submit" or not 0 < length < 2_000_000:
                    self.send_error(400)
                    return
                data = json.loads(self.rfile.read(length))
                f = data.get("fields", {})
                digest = hashlib.sha256(base64.b64decode(data.get("file", ""), validate=True)).hexdigest()
                wrong = []
                want = {"degree": "Bachelors", "year": "2019", "previous": "No",
                        "currentCompany": "Example Corp", "consent": True, "postal": ""}
                for key, value in want.items():
                    if f.get(key) != value:
                        wrong.append(f"{key}={f.get(key)!r} (want {value!r})")
                if str(f.get("fullName", "")).strip().lower() != "alex example":
                    wrong.append(f"fullName={f.get('fullName')!r}")
                if str(f.get("email", "")).strip().lower() != "alex.example@example.com":
                    wrong.append(f"email={f.get('email')!r}")
                if digest != site.expected_hash or data.get("filename") != site.expected_name:
                    wrong.append(f"resume {data.get('filename')!r} sha256 {digest[:8]}")
                if f.get("submits") != 1:
                    wrong.append("duplicate submission")
                with site.lock:
                    site.receipts.append({"accepted": not wrong, "wrong": wrong, "fields": f,
                                          "filename": data.get("filename"), "sha256": digest})
                time.sleep(0.3)
                self._send(200 if not wrong else 422, json.dumps(
                    {"message": "Application submitted" if not wrong else "Rejected: " + "; ".join(wrong)}).encode(),
                    "application/json")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def event_stats(event_dir: Path, job_id: int) -> dict:
    steps = tools = 0
    names: dict[str, int] = {}
    for path in sorted(event_dir.glob(f"job{job_id}_*.events.jsonl")):
        for line in path.read_text().splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("type") == "step_finish":
                steps += 1
            elif e.get("type") == "tool_use":
                tools += 1
                name = str((e.get("part") or {}).get("tool") or "?")
                names[name] = names.get(name, 0) + 1
    return {"steps": steps, "tool_calls": tools, "tools": names}


def run_single(args) -> int:
    from module4 import agent_driver, opencode_driver, prompts_tools
    from policy import personal

    assert personal.is_example(), "e2e must run on personal.example"
    job_id = args.job_id
    resume = ROOT / "personal.example" / "resume.pdf"
    work = Path(tempfile.mkdtemp(prefix=f"jobo-oc-e2e-{job_id}-"))
    os.environ.update({
        "JOBO_APPLY_RUNNER": "opencode", "JOBO_APPLY_MODEL": args.model,
        "JOBO_APPLY_FALLBACK_MODEL": args.fallback or args.model,
        "JOBO_OPENCODE_EVENT_DIR": str(work / "events"), "JOBO_OPENCODE_STATE_DIR": str(work / "state"),
        "JOBO_UPLOAD_COPY_DIR": str(work / "copies"),
    })
    site = LocalSite(job_id, resume)
    chrome, cdp = launch_chrome(work / "profile")
    # If this Chrome ever died mid-job, form_filler/browser_session would "recover" it: make that
    # mean THIS profile and port, never the production profile on 9333.
    os.environ["JOBO_BROWSER_PROFILE"] = str(work / "profile")
    os.environ["JOBO_BROWSER_CDP_PORT"] = cdp.rsplit(":", 1)[-1]
    started = time.monotonic()
    try:
        user_prompt = prompts_tools.user_prompt(
            job_id=job_id, company="Local Test Company", title="Backend Engineer",
            url=site.url + "/start", resume_path=str(resume), cover_path=None,
            step_budget=agent_driver.step_budget(is_retry=False, budget_boost=False))
        user_prompt += ("\n\nThis is an authorized local test against a fake company. The listing links to the "
                        "application form (it opens in a new tab). Stay on this local site.")
        outcome = opencode_driver.run_apply_agent(
            system_prompt=prompts_tools.system_prompt(), user_prompt=user_prompt, cdp_url=cdp,
            job_id=job_id, resume_path=str(resume), source_url=site.url + "/start", company="Local Test Company")
        secs = round(time.monotonic() - started, 1)
        with site.lock:
            receipts = list(site.receipts)
        stats = event_stats(work / "events", job_id)
        ok = (outcome.status == "submitted" and len(receipts) == 1 and receipts[0]["accepted"]
              and not outcome.resume_rule_violation)
        report = {"job_id": job_id, "ok": ok, "model": args.model, "status": outcome.status,
                  "detail": outcome.detail[:300], "seconds": secs, **stats,
                  "receipts": [{k: r[k] for k in ("accepted", "wrong", "filename")} for r in receipts],
                  "resume_uploads_ok": outcome.resume_uploads_ok, "resume_rule_violation": outcome.resume_rule_violation}
        print(RESULT_MARK + json.dumps(report), flush=True)
        return 0 if ok else 1
    finally:
        chrome.terminate()
        try:
            chrome.wait(timeout=10)
        except subprocess.TimeoutExpired:
            chrome.kill()
        site.close()
        if args.keep:
            print(f"kept {work} (event logs under {work / 'events'})", flush=True)
        else:  # a run leaves ~100 MB of Chrome profile behind otherwise
            shutil.rmtree(work, ignore_errors=True)


def run_concurrent(args) -> int:
    procs = []
    for i in range(args.concurrent):
        cmd = [sys.executable, str(Path(__file__).resolve()), "--model", args.model, "--job-id", str(BASE_JOB_ID + 10 + i)]
        if args.fallback:
            cmd += ["--fallback", args.fallback]
        if args.keep:
            cmd.append("--keep")
        procs.append(subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=ROOT))
    started = time.monotonic()
    reports, failed_logs = [], []
    for p in procs:
        out, _ = p.communicate()
        line = next((l for l in out.splitlines() if l.startswith(RESULT_MARK)), None)
        if line:
            reports.append(json.loads(line[len(RESULT_MARK):]))
        else:
            failed_logs.append(out[-1500:])
    wall = round(time.monotonic() - started, 1)
    for r in reports:
        print(f"job {r['job_id']}: ok={r['ok']} status={r['status']} steps={r['steps']} tools={r['tool_calls']} "
              f"{r['seconds']}s receipts={r['receipts']}")
    for log in failed_logs:
        print("CHILD PRODUCED NO RESULT:\n" + log)
    good = sum(1 for r in reports if r["ok"])
    print(f"CONCURRENT {args.concurrent}: {good}/{args.concurrent} accepted exactly once, wall {wall}s")
    return 0 if good == args.concurrent and not failed_logs else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="claude-agent/sonnet")
    ap.add_argument("--fallback", default="")
    ap.add_argument("--concurrent", type=int, default=0)
    ap.add_argument("--job-id", type=int, default=BASE_JOB_ID + 1)
    ap.add_argument("--keep", action="store_true", help="keep the temp dir (event logs, Chrome profile)")
    args = ap.parse_args()
    return run_concurrent(args) if args.concurrent else run_single(args)


if __name__ == "__main__":
    raise SystemExit(main())
