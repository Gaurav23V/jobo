#!/usr/bin/env python3
"""Offline tests for module4/opencode_driver.py (JOBO_APPLY_RUNNER=opencode).

No model, no real browser, no opencode process: the process seam
(opencode_driver.spawn) is replaced by an object that replays recorded
`opencode run --format json` event streams (scripts/fixtures/opencode_events/) and
writes the tool server's result/state files at the right moment, the way the real
tool server does. The two error streams (provider.quota, provider.rate-limit) were
recorded from the real opencode against a fake OpenAI-compatible provider.

Covers: the per-job config (permission '*' denied, codemode false, isolation
variables, nothing secret in it), the command line, normal / quota / rate-limit /
no-finish / step-budget / captcha streams, the quota -> fallback decision, the
runner switch, and (when opencode is installed) the real event shapes of a fake
provider's quota and rate-limit errors.

Run: uv run python scripts/test_opencode_driver.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
os.environ["JOBO_PERSONAL_DIR"] = "personal.example"
sys.path.insert(0, str(REPO))

TMP = Path(tempfile.mkdtemp(prefix="jobo_oc_driver_"))
os.environ["JOBO_UPLOAD_COPY_DIR"] = str(TMP / "copies")
os.environ["JOBO_OPENCODE_STATE_DIR"] = str(TMP / "state")
os.environ["JOBO_OPENCODE_EVENT_DIR"] = str(TMP / "events")
for _var in ("JOBO_APPLY_MODEL", "JOBO_APPLY_FALLBACK_MODEL", "JOBO_APPLY_RUNNER", "JOBO_APPLY_MAX_TURNS"):
    os.environ.pop(_var, None)

from module4 import agent_driver, browser_session, opencode_driver as od, prompts_tools, runner  # noqa: E402
from policy import personal  # noqa: E402

def _never_launch_a_browser(*args, **kwargs):
    raise AssertionError("tests must never launch or recover the production browser (port 9333)")


# form_filler._ensure_browser would otherwise "recover" an unreachable CDP URL by starting Chrome on
# the production port with the default profile ($HOME/jobo-linkedin-profile).
browser_session.ensure_browser_running = browser_session.ensure_healthy = _never_launch_a_browser

FIXTURES = REPO / "scripts" / "fixtures" / "opencode_events"
PRIMARY, FALLBACK = od.DEFAULT_MODEL, od.DEFAULT_FALLBACK_MODEL
PASSWORDS = [pw for pw in (personal.account_password(), agent_driver.submission_audit._known_passwords()[0]
                           if agent_driver.submission_audit._known_passwords() else "") if pw]
PASS = FAIL = SKIP = 0


def check(label: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


def fixture(name: str) -> list[str]:
    return [l for l in (FIXTURES / f"{name}.jsonl").read_text().splitlines() if l.strip()]


# --- the replaying process ---------------------------------------------------------------


class FakeProcess:
    """Stands in for OpenCodeProcess: replays stdout lines, writes the tool server's files."""

    def __init__(self, lines, env, *, result=None, state=None, result_at=None, hang=False):
        self.lines, self.i, self.hang = list(lines), 0, hang
        self.killed = False
        cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        tool_env = cfg["mcp"]["jobo"]["environment"]
        self.result_path, self.state_path = Path(tool_env["JOBO_TOOL_RESULT"]), Path(tool_env["JOBO_TOOL_STATE"])
        self.result, self.state = result, state or {}
        # write the verdict right after this many lines were read (default: at the last line)
        self.result_at = len(self.lines) if result_at is None else result_at
        if state:
            self.state_path.write_text(json.dumps(state))

    def next_line(self, timeout):
        if self.i < len(self.lines):
            line = self.lines[self.i]
            self.i += 1
            if self.result is not None and self.i == self.result_at:
                self.result_path.write_text(json.dumps(self.result))
            return line + "\n"
        if self.hang:
            time.sleep(min(max(timeout, 0), 0.05))
            return None
        return od._EOF

    def kill_group(self):
        self.killed = True

    def close(self):
        # the driver writes the stop file BEFORE it kills or closes anything
        self.stop_file_at_close = self.result_path.with_name(self.result_path.name.replace(".result.json", ".stop")).exists()


class Spawner:
    """Replaces opencode_driver.spawn; each call pops the next scripted run."""

    def __init__(self, *runs):
        self.runs, self.calls, self.procs = list(runs), [], []

    def __call__(self, cmd, env, cwd, stderr_path):
        cfg_dir = Path(env["OPENCODE_CONFIG_DIR"])
        self.calls.append({"cmd": cmd, "env": env, "cwd": cwd,
                           "config_dir_empty": cfg_dir.is_dir() and not any(cfg_dir.iterdir()),
                           "cwd_empty": Path(cwd).is_dir() and not any(Path(cwd).iterdir())})
        script = self.runs.pop(0)
        proc = FakeProcess(env=env, **script)
        self.procs.append(proc)
        return proc

    @property
    def models(self):
        return [c["cmd"][c["cmd"].index("-m") + 1] for c in self.calls]


FINISH_OK = {"status": "submitted", "detail": "Submitted; the page said Application submitted.",
             "fields_filled": {"Full name": "Alex Example"}, "mailto": ""}
STATE_OK = {"submit_like_clicks": 1, "actions": {"click_button": 1}, "action_total": 1,
            "captcha": {"active": False}, "extra_steps": 0, "extra_sec": 0,
            "resume": {"upload_name": "x.pdf", "uploads_ok": 1}}
NO_ACTIONS = {"submit_like_clicks": 0, "actions": {}, "action_total": 0, "captcha": {"active": False},
              "extra_steps": 0, "extra_sec": 0}


def acted(**counts):
    """A tool-server state file after the model did these things."""
    return dict(NO_ACTIONS, actions=dict(counts), action_total=sum(counts.values()))


def finish_index(lines) -> int:
    return next(i for i, l in enumerate(lines) if '"jobo_finish"' in l) + 1


def run_job(spawner: Spawner, *, job_id=88001, is_retry=False, budget_boost=False, **env):
    """One run_apply_agent call with the process replaced; returns (outcome, spawner)."""
    resume = TMP / "resume.pdf"
    resume.write_bytes(b"%PDF-fake resume")
    with ExitStack() as st:
        st.enter_context(patch.dict(os.environ, {"JOBO_OPENCODE_BIN": sys.executable, **env}))
        st.enter_context(patch.object(od, "spawn", spawner))
        st.enter_context(patch.object(agent_driver, "_dump_debug_transcript"))
        outcome = od.run_apply_agent(
            system_prompt="SYSTEM", user_prompt="USER", cdp_url="http://127.0.0.1:1", job_id=job_id,
            is_retry=is_retry, resume_path=str(resume), budget_boost=budget_boost,
            source_url="http://127.0.0.1:1/start", company="Acme")
    return outcome


def unblock():
    (Path(os.environ["JOBO_OPENCODE_STATE_DIR"]) / od.BLOCKED_FILE).unlink(missing_ok=True)


# --- [1] config and command ------------------------------------------------------------------


def test_config():
    print("\n[1] the per-job opencode config and command")
    tool_env = od.tool_environment(
        cdp_url="http://127.0.0.1:9344", job_id=77, resume_path="/tmp/r.pdf", cover_path="/tmp/c.pdf",
        result_path=Path("/tmp/res.json"), state_path=Path("/tmp/st.json"), log_path=Path("/tmp/l.log"),
        guard_file="/tmp/g.json", source_url="http://x/start", company="Acme")
    cfg = od.build_config(tool_env=tool_env)
    mcp = cfg["mcp"]["jobo"]
    check("every built-in tool is denied, only jobo_* allowed", cfg["permission"] == {"*": "deny", "jobo_*": "allow"})
    check("codemode is false (direct tool calls, images reach the model)", mcp["codemode"] is False)
    check("an explicit MCP timeout of 600000 ms", mcp["timeout"] == 600000)
    check("the MCP server is jobo's tool server run by this interpreter",
          mcp["command"][0] == sys.executable and mcp["command"][1].endswith("module4/tool_server.py"))
    check("the server gets the CDP port, job id, resume, cover and result path",
          mcp["environment"]["JOBO_TOOL_CDP_URL"].endswith(":9344") and mcp["environment"]["JOBO_TOOL_JOB_ID"] == "77"
          and mcp["environment"]["JOBO_TOOL_RESULT"] == "/tmp/res.json" and mcp["environment"]["JOBO_TOOL_COVER"] == "/tmp/c.pdf")
    blob = json.dumps(cfg)
    check("no account password anywhere in the config", not any(pw in blob for pw in PASSWORDS), blob[:200])
    check("the config names no secret-looking keys", not any(k in blob.lower() for k in ("secrets.json", "api_key", "apikey", "token")))

    env = od.process_environment(cfg, Path("/tmp/emptycfg"))
    with patch.dict(os.environ, {"OPENCODE_CONFIG": "/home/me/opencode.json", "OPENCODE_CONFIG_CONTENT": "{stale}"}):
        env = od.process_environment(cfg, Path("/tmp/emptycfg"))
    check("OPENCODE_CONFIG_CONTENT is the per-job config", json.loads(env["OPENCODE_CONFIG_CONTENT"]) == cfg)
    check("a user's OPENCODE_CONFIG is dropped", "OPENCODE_CONFIG" not in env)
    check("isolation: empty config dir, Claude Code and project config disabled",
          env["OPENCODE_CONFIG_DIR"] == "/tmp/emptycfg" and env["OPENCODE_DISABLE_CLAUDE_CODE"] == "1"
          and env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1")
    cmd = od.build_command("/bin/opencode", "claude-agent/sonnet", "PROMPT")
    check("the command is `run --standalone --auto --archived --format json -m <model> <prompt>`",
          cmd == ["/bin/opencode", "run", "--standalone", "--auto", "--archived", "--format", "json",
                  "-m", "claude-agent/sonnet", "PROMPT"], str(cmd))

    spawner = Spawner({"lines": fixture("normal"), "result": FINISH_OK, "state": STATE_OK,
                       "result_at": finish_index(fixture("normal"))})
    run_job(spawner)
    call = spawner.calls[0]
    check("the process starts in an empty working directory", call["cwd_empty"])
    check("OPENCODE_CONFIG_DIR is an empty directory (the user's ~/.config/opencode is not read)", call["config_dir_empty"])
    check("the prompt carries the system prompt and the task", "SYSTEM" in call["cmd"][-1] and "USER" in call["cmd"][-1])
    check("no password in the whole process environment block we build",
          not any(pw in call["env"]["OPENCODE_CONFIG_CONTENT"] for pw in PASSWORDS))


def test_real_prompts_have_no_password():
    print("\n[2] the real prompts and the config carry no password")
    sys_prompt, user = prompts_tools.system_prompt(), prompts_tools.user_prompt(
        job_id=5, company="Acme", title="Engineer", url="https://x.example/job", resume_path="/tmp/Alex_Example_Resume_5_abc123.pdf",
        cover_path=None, step_budget=80)
    check("no password in the system prompt or the task", not any(pw in sys_prompt + user for pw in PASSWORDS))
    check("no NEED_* markers or Hermes tool names in the tool prompt",
          not any(m in sys_prompt + user for m in ("NEED_", "browser_snapshot", "STATUS:")))


# --- [3] replayed streams -----------------------------------------------------------------------


def test_normal_stream():
    print("\n[3] a normal run: events counted, verdict from finish, model recorded")
    lines = fixture("normal")
    unblock()
    spawner = Spawner({"lines": lines, "result": FINISH_OK, "state": STATE_OK, "result_at": finish_index(lines)})
    out = run_job(spawner)
    check("one run, on the primary model", spawner.models == [PRIMARY], str(spawner.models))
    check("verdict comes from the finish tool", out.status == "submitted" and "Application submitted" in out.detail, out.detail)
    check("the model is recorded on the outcome and in the detail", out.model == PRIMARY and f"[model: {PRIMARY}]" in out.detail)
    check("fields_filled comes from finish", out.fields_filled == {"Full name": "Alex Example"})
    check("resume evidence comes from the tool server's state", out.resume_uploads_ok == 1 and not out.resume_rule_violation)
    check("the upload name is the job's own copy", out.resume_upload_name.startswith("Alex_Example_Resume_88001_"), out.resume_upload_name)
    check("the event stream was kept", any((TMP / "events").glob("job88001_*.events.jsonl")))

    # a submitted job with NO verified upload breaks the user's resume rule, same check as Hermes
    state = dict(STATE_OK, resume={"upload_name": "x.pdf", "uploads_ok": 0, "seen_on_page": False})
    spawner = Spawner({"lines": lines, "result": FINISH_OK, "state": state, "result_at": finish_index(lines)})
    out = run_job(spawner, job_id=88002)
    check("submitted without any verified upload is flagged (agent_driver._check_resume_rule)",
          "no verified upload" in out.resume_rule_violation or "no upload" in out.resume_rule_violation,
          out.resume_rule_violation)

    # the agent's detail is scrubbed
    leak = dict(FINISH_OK, detail=f"signed in with {PASSWORDS[0]}")
    out = run_job(Spawner({"lines": lines, "result": leak, "state": STATE_OK, "result_at": finish_index(lines)}), job_id=88003)
    check("a password in the agent's detail is scrubbed", not any(pw in out.detail for pw in PASSWORDS), out.detail)

    # parse_verdict's rules apply: email_apply needs a real mailto
    mail = {"status": "email_apply", "detail": "email only", "fields_filled": {}, "mailto": "mailto:jobs@example.org"}
    out = run_job(Spawner({"lines": lines, "result": mail, "state": STATE_OK, "result_at": finish_index(lines)}), job_id=88004)
    check("email_apply keeps its mailto", out.status == "email_apply" and out.email_mailto == "mailto:jobs@example.org", str(out))
    bad = dict(mail, mailto="")
    out = run_job(Spawner({"lines": lines, "result": bad, "state": STATE_OK, "result_at": finish_index(lines)}), job_id=88005)
    check("email_apply without an address becomes stuck", out.status == "stuck", str(out))


def test_no_finish_and_budget():
    print("\n[4] no finish, step budget, deadline")
    lines = fixture("normal")
    cut = [l for l in lines[: finish_index(lines) - 1]]  # the stream stops before finish
    out = run_job(Spawner({"lines": cut}), job_id=88010)
    check("a stream that ends without finish is 'agent produced no verdict' (infra, not charged)",
          out.status == "stuck" and out.detail.startswith("agent produced no verdict")
          and runner._is_infra_failure(out.detail), out.detail)
    check("... and not a usage-limit stop", not runner._is_usage_limit(out.detail))

    out = run_job(Spawner({"lines": lines[: lines.index(next(l for l in lines if '"step_finish"' in l)) + 1] * 5, "hang": True}),
                  job_id=88011, JOBO_APPLY_MAX_TURNS="3")
    check("step_finish events past the budget stop the run", "ran out of step budget (3 model steps)" in out.detail
          and out.status == "stuck", out.detail)
    check("... charged like the Hermes budget failure (not infra)", not runner._is_infra_failure(out.detail), out.detail)

    proc_holder = Spawner({"lines": lines[:6] * 3, "state": dict(STATE_OK, extra_steps=50), "hang": True})
    with patch.object(agent_driver, "AGENT_TIMEOUT_FIRST_SEC", 1):
        out = run_job(proc_holder, job_id=88012, JOBO_APPLY_MAX_TURNS="2")
    check("extra steps the tool server grants (account setup, long form) extend the budget",
          "step budget" not in out.detail and out.detail.startswith("agent timed out"), out.detail)
    check("a run past the deadline is killed", proc_holder.procs[0].killed)

    long_run = Spawner({"lines": [lines[0]], "hang": True})
    with patch.object(agent_driver, "AGENT_TIMEOUT_FIRST_SEC", 1):
        out = run_job(long_run, job_id=88013)
    check("a hung run times out as stuck (charged, like Hermes)", out.detail.startswith("agent timed out after 1s"), out.detail)
    check("the process group was killed", long_run.procs[0].killed)

    done = Spawner({"lines": lines[: finish_index(lines)], "result": FINISH_OK, "state": STATE_OK,
                    "result_at": finish_index(lines), "hang": True})
    with patch.object(od, "FINISH_GRACE_SEC", 0.2):
        out = run_job(done, job_id=88014)
    check("after finish a process that lingers is killed", out.status == "submitted" and done.procs[0].killed, str(out))


def test_rate_limit_and_errors():
    print("\n[5] provider.rate-limit and other provider errors")
    rl = fixture("ratelimit")
    check("the recorded rate-limit stream has retry events", sum('"retry"' in l for l in rl) >= 2)
    spawner = Spawner({"lines": rl, "hang": True})
    with patch.object(agent_driver, "AGENT_TIMEOUT_FIRST_SEC", 1):
        out = run_job(spawner, job_id=88020)
    check("rate-limit retries run to the deadline, then it is killed", spawner.procs[0].killed)
    check("... outcome is an infrastructure failure, not charged and not a stage stop",
          runner._is_infra_failure(out.detail) and not runner._is_usage_limit(out.detail)
          and "provider.rate-limit" in out.detail, out.detail)
    err = [json.dumps({"type": "error", "error": {"type": "provider.auth", "message": "bad key"}})]
    out = run_job(Spawner({"lines": err}), job_id=88021)
    check("an auth error is infra: 'agent produced no verdict ... provider.auth'",
          runner._is_infra_failure(out.detail) and "provider.auth" in out.detail, out.detail)
    with patch.dict(os.environ, {"JOBO_OPENCODE_BIN": "/nonexistent/opencode"}):
        report = od.run_once(model=PRIMARY, prompt="x", cdp_url="http://127.0.0.1:1", job_id=1, resume_path="", cover_path=None,
                             guard_file="", source_url="", company="", work_dir=TMP / "w", step_limit=5,
                             deadline=time.monotonic() + 5, tag="t")
    check("a missing opencode binary is reported, not raised", report.error_type == "opencode.missing")


def test_quota_and_fallback():
    print("\n[6] provider.quota: uncharged, blocked file, fallback decision")
    quota = fixture("quota")
    normal = fixture("normal")
    ok_run = {"lines": normal, "result": FINISH_OK, "state": STATE_OK, "result_at": finish_index(normal)}

    unblock()
    spawner = Spawner({"lines": quota, "state": NO_ACTIONS}, ok_run)
    out = run_job(spawner, job_id=88030)
    check("quota on the primary re-runs the same job on the fallback", spawner.models == [PRIMARY, FALLBACK], str(spawner.models))
    check("the fallback's verdict is the job's outcome", out.status == "submitted" and out.model == FALLBACK, str(out))
    check("the detail says which model ran and why", f"[model: {FALLBACK}; {PRIMARY} was out of quota" in out.detail, out.detail)
    check("a clean re-run is not parked", not out.may_have_been_sent)
    blocked = od.blocked_until()
    check("claude_blocked_until was written, in the future", blocked is not None and blocked > datetime.now(timezone.utc))
    data = json.loads((Path(os.environ["JOBO_OPENCODE_STATE_DIR"]) / od.BLOCKED_FILE).read_text())
    entry = data["models"][PRIMARY]
    check("... keyed by model, with the reason", "quota" in entry["reason"].lower(), str(data))
    check("... and the fallback is not blocked", od.blocked_until(FALLBACK) is None)

    spawner = Spawner(ok_run)
    out = run_job(spawner, job_id=88031)
    check("while blocked, the next job starts directly on the fallback", spawner.models == [FALLBACK], str(spawner.models))
    check("... and says so", out.model == FALLBACK and PRIMARY in out.detail, out.detail)

    # B1: anything the model did that could have sent the application forbids the re-run.
    cases = {
        "click on Next/Confirm/Done/Review/Complete": acted(click=1),
        "click_button (Confirm / Done / Complete)": acted(click_button=1),
        "click_button 'Submit application'": dict(acted(click_button=1), submit_like_clicks=1),
        "Enter pressed before anything was typed": acted(press_key=1),
        "Space pressed on a focused submit button": acted(press_key=1),
        "slider solved": acted(solve_slider=1),
        "file uploaded": acted(upload_file=1),
        "a key sent by set_field's widget driver": acted(helper_key=2),
        "a mouse press sent by set_field's widget driver": acted(helper_mouse=1),
    }
    for n, (what, state) in enumerate(cases.items()):
        unblock()
        spawner = Spawner({"lines": quota, "state": state}, ok_run)
        out = run_job(spawner, job_id=88040 + n)
        check(f"quota after {what}: NOT re-run on the fallback", spawner.models == [PRIMARY], str(spawner.models))
        check("... flagged may_have_been_sent, uncharged infra outcome, not a stage stop",
              out.may_have_been_sent and runner._is_infra_failure(out.detail) and not runner._is_usage_limit(out.detail)
              and "may already have been sent" in out.detail, out.detail)
        check("... and the primary is still blocked for later jobs", od.blocked_until() is not None)
    unblock()
    spawner = Spawner({"lines": quota, "state": acted(type_text=0)}, ok_run)
    run_job(spawner, job_id=88060)
    check("plain typing alone does not forbid the re-run (zero actions)", spawner.models == [PRIMARY, FALLBACK], str(spawner.models))

    # S1: the fallback acted and then ran out too: stop the stage, but park this job first.
    unblock()
    spawner = Spawner({"lines": quota, "state": NO_ACTIONS}, {"lines": quota, "state": acted(click_button=1)})
    out = run_job(spawner, job_id=88061)
    check("quota on the fallback too: both were tried", spawner.models == [PRIMARY, FALLBACK], str(spawner.models))
    check("... the outcome stops the stage through the existing usage-limit path",
          runner._is_usage_limit(out.detail) and runner._is_infra_failure(out.detail), out.detail)
    check("... and the fallback had acted, so the job is flagged for parking", out.may_have_been_sent, out.detail)
    check("... the fallback's block is recorded too", od.blocked_until(FALLBACK) is not None)

    unblock()
    spawner = Spawner({"lines": quota, "state": NO_ACTIONS}, {"lines": quota, "state": NO_ACTIONS})
    out = run_job(spawner, job_id=88062)
    check("both out of quota with nothing done: stop the stage, nothing to park",
          runner._is_usage_limit(out.detail) and not out.may_have_been_sent, out.detail)

    unblock()
    spawner = Spawner({"lines": quota, "state": acted(click=1)})
    out = run_job(spawner, job_id=88063, JOBO_APPLY_MODEL=FALLBACK)
    check("with the fallback as the only model there is no second run, and it is parked after acting",
          spawner.models == [FALLBACK] and runner._is_usage_limit(out.detail) and out.may_have_been_sent, out.detail)
    unblock()


def test_fallback_decision():
    print("\n[7] should_rerun_on_fallback, choose_model, block file")
    f = od.should_rerun_on_fallback
    base = dict(model=PRIMARY, quota_hit=True, actions=0, time_left=300, steps_left=50)
    check("primary + quota + no action -> re-run", f(**base))
    check("any counted action forbids the re-run", not f(**{**base, "actions": 1}))
    check("no quota error -> no re-run", not f(**{**base, "quota_hit": False}))
    check("the fallback model itself is never re-run", not f(**{**base, "model": FALLBACK}))
    check("no time left -> no re-run", not f(**{**base, "time_left": 5}))
    check("no steps left -> no re-run", not f(**{**base, "steps_left": 0}))
    with patch.dict(os.environ, {"JOBO_APPLY_FALLBACK_MODEL": PRIMARY}):
        check("primary == fallback -> no re-run", not f(**base))
    unblock()
    check("choose_model: primary when nothing is blocked", od.choose_model() == PRIMARY)
    od.block_model(PRIMARY, "test", seconds=600)
    check("choose_model: fallback while the primary is blocked", od.choose_model() == FALLBACK)
    check("choose_model: primary again once the block passed",
          od.choose_model(datetime.now(timezone.utc) + timedelta(hours=2)) == PRIMARY)
    od.block_model(FALLBACK, "test", seconds=3600)
    check("choose_model: both blocked -> the one that comes back first", od.choose_model() == PRIMARY)
    check("blocking a second model keeps the first", od.blocked_until(PRIMARY) is not None and od.blocked_until(FALLBACK) is not None)
    with patch.dict(os.environ, {"JOBO_APPLY_MODEL": "claude-agent/opus"}):
        check("JOBO_APPLY_MODEL picks the primary", od.primary_model() == "claude-agent/opus")
    unblock()

    # N2: a bad JOBO_CLAUDE_BLOCK_SEC never crashes the job that hit the quota error
    for bad in ("soon", "-5", "0", "1e999999", "nan"):
        with patch.dict(os.environ, {"JOBO_CLAUDE_BLOCK_SEC": bad}):
            check(f"JOBO_CLAUDE_BLOCK_SEC={bad!r} falls back to the default", od.block_seconds() == od.DEFAULT_BLOCK_SEC)
    with patch.dict(os.environ, {"JOBO_CLAUDE_BLOCK_SEC": "120"}):
        check("a good JOBO_CLAUDE_BLOCK_SEC is used", od.block_seconds() == 120)
    with patch.dict(os.environ, {"JOBO_CLAUDE_BLOCK_SEC": "soon"}):
        out = run_job(Spawner({"lines": fixture("quota"), "state": NO_ACTIONS},
                              {"lines": fixture("normal"), "result": FINISH_OK, "state": STATE_OK,
                               "result_at": finish_index(fixture("normal"))}), job_id=88070)
        check("a bad value does not crash or charge a quota-hit job", out.status == "submitted")
    unblock()


def test_captcha_verdict():
    print("\n[8] a flagged captcha wall decides the verdict (captcha_wall vs captcha_failed rule)")
    lines = fixture("normal")
    at = finish_index(lines)

    def run_with(status, detail, cap, jid):
        state = dict(STATE_OK, captcha=cap)
        res = dict(FINISH_OK, status=status, detail=detail)
        return run_job(Spawner({"lines": lines, "result": res, "state": state, "result_at": at}), job_id=jid)

    out = run_with("stuck", "could not continue", {"active": True, "kind": "datadome", "host": "x.example"}, 88040)
    check("a DataDome wall under 'stuck' becomes captcha_failed", out.status == "captcha_failed", str(out))
    out = run_with("stuck", "no form", {"active": True, "kind": "hcaptcha", "host": "jobs.lever.co"}, 88041)
    check("an hCaptcha wall on a gate host becomes captcha_wall (parked)", out.status == "captcha_wall", str(out))
    out = run_with("stuck", "no form", {"active": True, "kind": "hcaptcha", "host": "careers.random-site.example"}, 88042)
    check("... off a gate host the same rule downgrades it to captcha_failed", out.status == "captcha_failed", str(out))
    out = run_with("closed", "posting closed", {"active": True, "kind": "hcaptcha_site", "host": "jobs.lever.co"}, 88043)
    check("an honest 'closed' is kept", out.status == "closed", str(out))
    out = run_with("stuck", "no form", {"active": False, "kind": "datadome", "host": "x"}, 88044)
    check("a wall no longer on the page changes nothing", out.status == "stuck", str(out))


# --- [9] the runner switch -----------------------------------------------------------------


def test_runner_switch():
    print("\n[9] JOBO_APPLY_RUNNER switch in module4/runner.py")
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from db.models import Base, JobModel
    from module4 import budget_guard, preflight
    from module4.outcome_taxonomy import classify_outcome

    check("default runner is hermes", not od.enabled())
    with patch.dict(os.environ, {"JOBO_APPLY_RUNNER": "OpenCode"}):
        check("JOBO_APPLY_RUNNER=opencode (any case) selects it", od.enabled())
    with patch.dict(os.environ, {"JOBO_APPLY_RUNNER": "hermes"}):
        check("hermes stays hermes", not od.enabled())

    pdf = TMP / "r2.pdf"
    pdf.write_bytes(b"%PDF-fake")
    engine = create_engine(f"sqlite:///{TMP / 'jobs.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    session.add(JobModel(
        id=501, company_name="Acme", job_title="SWE", job_url="https://www.linkedin.com/jobs/view/501/",
        applied=False, referred_json="[]", metadata_json="{}", module2_attempted=True,
        module2_enriched_at=datetime.now(), should_apply=True, module3_fit_score=4,
        module3_resume_pdf_path=str(pdf), module3_cover_pdf_path=str(pdf), module4_attempts=0,
        module4_last_status=None, module4_outcome=classify_outcome(applied=False, last_status=None)))
    session.commit()

    def go(runner_name, hermes_ok=False):
        seen = {"oc": [], "hermes": 0}

        def fake_oc(**kw):
            seen["oc"].append(kw)
            return agent_driver.ApplyOutcome("closed", "posting closed", model="m")

        def fake_hermes(**kw):
            seen["hermes"] += 1
            seen["hermes_kw"] = kw
            return agent_driver.ApplyOutcome("closed", "posting closed")

        with ExitStack() as st:
            st.enter_context(patch.dict(os.environ, {"JOBO_APPLY_RUNNER": runner_name, "JOBO_OPENCODE_BIN": sys.executable,
                                                     "JOBO_ATTACH_CANARY": "1"}))
            st.enter_context(patch.object(runner.browser_session, "ensure_browser_running", return_value="http://cdp"))
            st.enter_context(patch.object(runner.browser_session, "ensure_healthy", return_value="http://cdp"))
            st.enter_context(patch.object(runner.browser_session, "close_extra_tabs"))
            st.enter_context(patch.object(runner.linkedin_session, "check_session",
                                          return_value=runner.linkedin_session.SessionState("signed_in", "ok")))
            st.enter_context(patch.object(runner.google_forms, "page_urls", return_value=[]))
            st.enter_context(patch.object(runner.preflight, "check_job_open",
                                          return_value=preflight.PreflightResult(closed=False, reason="open", checked=True)))
            st.enter_context(patch.object(runner.circuit_breaker, "is_tripped", return_value=None))
            st.enter_context(patch.object(runner.circuit_breaker, "record_failure"))
            audits = st.enter_context(patch.object(runner.submission_audit, "write_audit_record"))
            st.enter_context(patch.object(runner.constants, "apply_delay_seconds", return_value=0))
            st.enter_context(patch.object(runner.constants, "delay_jitter_seconds", return_value=0))
            st.enter_context(patch.object(runner.constants, "max_jobs_per_run", return_value=0))
            st.enter_context(patch.object(od, "run_apply_agent", side_effect=fake_oc))
            st.enter_context(patch.object(agent_driver, "run_apply_agent", side_effect=fake_hermes))
            canary = st.enter_context(patch.object(agent_driver, "attach_canary",
                                                   return_value=agent_driver.AttachCheck(True, "ok")))
            if hermes_ok:
                st.enter_context(patch.object(agent_driver, "_hermes_bin", return_value="/bin/true"))
                st.enter_context(patch.object(agent_driver, "hermes_gateway_only", return_value=False))
            else:
                st.enter_context(patch.object(agent_driver, "_hermes_bin", side_effect=RuntimeError("no hermes here")))
            result = runner.run_module4(session, budget_check=lambda: budget_guard.decide(None, 1.0))
        return seen, result, canary, audits

    seen, result, canary, audits = go("opencode")
    check("opencode: the opencode driver ran the job, Hermes did not", len(seen["oc"]) == 1 and seen["hermes"] == 0, str(seen))
    check("opencode: the Hermes gateway check did not abort the stage (no Hermes installed)",
          not result.hermes_unusable and result.attempted == 1, str(result.details))
    check("opencode: the Hermes attach canary was skipped", not canary.called)
    kw = seen["oc"][0]
    check("opencode: the tool-based prompt reaches the driver",
          "finish(" in kw["system_prompt"] and "NEED_" not in kw["system_prompt"] and "finish(" in kw["user_prompt"])
    check("opencode: the model is recorded in the audit record", audits.call_args.kwargs.get("agent_model") == "m")

    session.query(JobModel).delete()
    session.commit()
    session.add(JobModel(
        id=502, company_name="Acme", job_title="SWE", job_url="https://www.linkedin.com/jobs/view/502/",
        applied=False, referred_json="[]", metadata_json="{}", module2_attempted=True,
        module2_enriched_at=datetime.now(), should_apply=True, module3_fit_score=4,
        module3_resume_pdf_path=str(pdf), module3_cover_pdf_path=str(pdf), module4_attempts=0,
        module4_last_status=None, module4_outcome=classify_outcome(applied=False, last_status=None)))
    session.commit()
    seen, result, canary, _ = go("hermes")
    check("hermes: the gateway preflight still runs (no Hermes -> stage aborted, nothing charged)",
          bool(result.hermes_unusable) and result.attempted == 0 and not seen["oc"] and not seen["hermes"], str(result.details))
    seen, result, canary, _ = go("hermes", hermes_ok=True)
    check("hermes (default path): the Hermes driver ran, the opencode one did not",
          seen["hermes"] == 1 and not seen["oc"], str(seen))
    check("hermes: the attach canary still runs", canary.called)
    check("hermes: the unchanged Hermes prompt is the one passed", "NEED_UPLOAD" in seen["hermes_kw"]["system_prompt"])

    with patch.dict(os.environ, {"JOBO_APPLY_RUNNER": "opencode", "JOBO_OPENCODE_BIN": "/nonexistent/opencode"}):
        res = runner.Module4Result()
        check("opencode without the binary: preflight refuses to start", runner.hermes_preflight(res) is False
              and "opencode binary was not found" in res.hermes_unusable, res.hermes_unusable)
    session.close()


# --- [10] parking a job that may have been sent ----------------------------------------------


def test_sent_park():
    print("\n[10] a job cut off after the agent acted is parked: uncharged, skipped by the queue")
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from db.models import Base, JobModel
    from module4 import budget_guard, preflight, query, sent_park
    from module4.outcome_taxonomy import classify_outcome

    pdf = TMP / "r3.pdf"
    pdf.write_bytes(b"%PDF-fake")
    engine = create_engine(f"sqlite:///{TMP / 'jobs_park.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()

    def add(jid, score):
        session.add(JobModel(
            id=jid, company_name=f"Co{jid}", job_title="SWE", job_url=f"https://www.linkedin.com/jobs/view/{jid}/",
            applied=False, referred_json="[]", metadata_json="{}", module2_attempted=True,
            module2_enriched_at=datetime.now(), should_apply=True, module3_fit_score=score,
            module3_resume_pdf_path=str(pdf), module3_cover_pdf_path=str(pdf), module4_attempts=0,
            module4_last_status=None, module4_outcome=classify_outcome(applied=False, last_status=None)))
        session.commit()

    def stage(outcomes: dict):
        asked = []

        def fake_oc(**kw):
            jid = kw["job_id"]
            asked.append(jid)
            return outcomes[jid]

        with ExitStack() as st:
            st.enter_context(patch.dict(os.environ, {"JOBO_APPLY_RUNNER": "opencode", "JOBO_OPENCODE_BIN": sys.executable}))
            st.enter_context(patch.object(runner.browser_session, "ensure_browser_running", return_value="http://cdp"))
            st.enter_context(patch.object(runner.browser_session, "ensure_healthy", return_value="http://cdp"))
            st.enter_context(patch.object(runner.browser_session, "close_extra_tabs"))
            st.enter_context(patch.object(runner.linkedin_session, "check_session",
                                          return_value=runner.linkedin_session.SessionState("signed_in", "ok")))
            st.enter_context(patch.object(runner.google_forms, "page_urls", return_value=[]))
            st.enter_context(patch.object(runner.preflight, "check_job_open",
                                          return_value=preflight.PreflightResult(closed=False, reason="open", checked=True)))
            st.enter_context(patch.object(runner.circuit_breaker, "is_tripped", return_value=None))
            st.enter_context(patch.object(runner.circuit_breaker, "record_failure"))
            st.enter_context(patch.object(runner.submission_audit, "write_audit_record"))
            st.enter_context(patch.object(runner.constants, "apply_delay_seconds", return_value=0))
            st.enter_context(patch.object(runner.constants, "delay_jitter_seconds", return_value=0))
            st.enter_context(patch.object(runner.constants, "max_jobs_per_run", return_value=0))
            st.enter_context(patch.object(od, "run_apply_agent", side_effect=fake_oc))
            result = runner.run_module4(session, budget_check=lambda: budget_guard.decide(None, 1.0))
        return result, asked

    quota_detail = ("agent produced no verdict; model provider quota reached on claude-agent/sonnet after the agent "
                    "had acted on the page (click_button x1), so the job was not re-run on the fallback model "
                    "(it may already have been sent) [model: claude-agent/sonnet]")
    both_out = ("agent produced no verdict; the model provider says the account is out of quota (hit your usage "
                "limit) on opencode-go/deepseek-v4.1-flash: usage limit reached [model: opencode-go/deepseek-v4.1-flash]")

    # (a) primary out of quota after acting: parked, the next job still runs
    add(601, 5)
    add(602, 4)
    parked = agent_driver.ApplyOutcome("stuck", quota_detail, model=PRIMARY, may_have_been_sent=True)
    done = agent_driver.ApplyOutcome("closed", "posting closed", model=FALLBACK)
    result, asked = stage({601: parked, 602: done})
    job = session.get(JobModel, 601)
    check("(a) the job that may have been sent is parked", sent_park.is_parked(job.module4_last_status), str(job.module4_last_status))
    check("(a) ... the park status carries the detail", "may already have been sent" in (job.module4_last_status or ""))
    check("(a) ... no attempt was charged", (job.module4_attempts or 0) == 0 and not job.applied)
    check("(a) ... counted and listed in the run details", result.sent_parked == 1 and any("PARKED" in d and "601" in d for d in result.details))
    check("(a) ... the stage went on to the next job (primary-only quota is not a stage stop)", asked == [601, 602], str(asked))
    check("(a) ... it is an 'uncharged' outcome bucket: stuck, never submitted", job.module4_outcome == "stuck" and result.submitted == 0)

    # (b) skipped by the queue; --job-id and --force still reach it
    ids = lambda **kw: [j.id for j in query.list_jobs_to_apply(session, **kw)]  # noqa: E731
    session.get(JobModel, 602).should_apply = False  # only 601 is in play
    session.commit()
    check("(b) list_jobs_to_apply skips a parked job", 601 not in ids(), str(ids()))
    check("(b) --job-id reaches it", ids(job_id=601) == [601])
    check("(b) --force reaches it", 601 in ids(force=True))
    from module4 import plan
    check("(b) `jobo plan` says why it is not queued", "may already have been sent" in plan._filtered_reason(job))

    # (c) the fallback acted and ran out too: the stage stops, the job is parked first
    session.query(JobModel).delete()
    session.commit()
    add(611, 5)
    add(612, 4)
    both = agent_driver.ApplyOutcome("stuck", both_out, model=FALLBACK, may_have_been_sent=True)
    result, asked = stage({611: both, 612: done})
    job = session.get(JobModel, 611)
    check("(c) both models out: the stage stopped before the next job", asked == [611] and any("model usage limit" in d for d in result.details),
          f"{asked} {result.details}")
    check("(c) ... but the job was parked first", sent_park.is_parked(job.module4_last_status) and (job.module4_attempts or 0) == 0,
          str(job.module4_last_status))
    check("(c) ... and the untouched job kept its attempts", (session.get(JobModel, 612).module4_attempts or 0) == 0)

    # (d) both out with nothing done: stop, nothing parked
    session.query(JobModel).delete()
    session.commit()
    add(621, 5)
    clean = agent_driver.ApplyOutcome("stuck", both_out, model=FALLBACK)
    result, asked = stage({621: clean})
    job = session.get(JobModel, 621)
    check("(d) both out, nothing done: stage stops and the job is not parked",
          not sent_park.is_parked(job.module4_last_status) and result.sent_parked == 0 and asked == [621], str(job.module4_last_status))
    session.close()


# --- [11] hardening: the tool server's process, logs and scrubbing -----------------------------


def test_driver_hardening():
    print("\n[11] stop file, tool server kill, scrubbed event log")
    import subprocess

    # scripts/run_isolated_regressions.py refuses subprocesses it does not know (and sets JOBO_HOST_HOME):
    # the checks that start a real process are skipped there, the rest still run.
    real_processes = not os.environ.get("JOBO_HOST_HOME")
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    victim = None
    if real_processes:
        # S5: kill_tool_server touches only jobo's tool server, by its pid
        server = subprocess.Popen(sleeper + ["module4/tool_server.py"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        stranger = subprocess.Popen(sleeper, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(0.3)
            check("kill_tool_server stops a process running tool_server.py", od.kill_tool_server(server.pid) is True)
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            check("... it is gone", server.poll() is not None)
            check("a pid that is not jobo's tool server is left alone", od.kill_tool_server(stranger.pid) is False and stranger.poll() is None)
            check("no pid, pid 1 or a dead pid are no-ops",
                  od.kill_tool_server(None) is False and od.kill_tool_server(1) is False and od.kill_tool_server(server.pid) is False)
        finally:
            for proc in (server, stranger):
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
        victim = subprocess.Popen(sleeper + ["tool_server.py"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.3)
    else:
        print("  SKIPPED: kill_tool_server on real processes (isolated regression harness)")

    # the run kills the server named in the state file and writes the stop file first
    try:
        lines = fixture("normal")
        state = dict(STATE_OK, pid=victim.pid) if victim else STATE_OK
        spawner = Spawner({"lines": lines, "result": FINISH_OK, "state": state,
                           "result_at": finish_index(lines), "hang": True})
        with patch.object(od, "FINISH_GRACE_SEC", 0.2):
            run_job(spawner, job_id=88080)
        if victim:
            try:
                victim.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            check("the run ended: the tool server from the state file was killed", victim.poll() is not None)
        check("the stop file existed before the process group was closed", spawner.procs[0].stop_file_at_close)
    finally:
        if victim and victim.poll() is None:
            victim.kill()
        if victim:
            victim.wait()

    # N1: the event log is scrubbed after parsing (a quote or backslash in the password is escaped in raw JSON)
    pw = 'Zq"9\\x!Pw'
    ev = [json.dumps({"type": "tool_use", "part": {"tool": "jobo_type_text", "state": {"input": {"ref": "e1", "text": pw}}}}),
          json.dumps({"type": "step_finish", "part": {"type": "step-finish"}}), "not json " + pw]
    with patch.object(od.submission_audit, "_known_passwords", return_value=[pw]):
        run_job(Spawner({"lines": ev}), job_id=88081)
    log = next((TMP / "events").glob("job88081_*.events.jsonl")).read_text()
    check("a password in a model's tool arguments never reaches events.jsonl",
          pw not in log and json.dumps(pw)[1:-1] not in log and "[redacted]" in log, log[:300])
    check("... a non-JSON line is scrubbed too", "not json [redacted]" in log, log)


def test_doctor():
    print("\n[12] jobo doctor checks for opencode only when the runner is opencode")
    from jobo_setup import doctor

    root = TMP / "doctor_root"
    root.mkdir()
    home = TMP / "doctor_home"
    home.mkdir()
    probe = doctor.Probe(which=lambda n: None, crontab=lambda: "", ollama_tags=lambda host: [], home=lambda: home)

    def names(**env):
        with patch.dict(os.environ, {"JOBO_APPLY_RUNNER": "", "JOBO_OPENCODE_BIN": "", **env}):
            return {c.name: c for c in doctor.run_checks(root, offline=True, probe=probe)}

    check("default runner: no opencode check", "opencode (apply agent)" not in names())
    got = names(JOBO_APPLY_RUNNER="opencode")
    check("runner=opencode and no binary: MISSING with a fix",
          got["opencode (apply agent)"].status == doctor.MISSING and got["opencode (apply agent)"].hint)
    got = names(JOBO_APPLY_RUNNER="opencode", JOBO_OPENCODE_BIN=sys.executable)
    check("runner=opencode with JOBO_OPENCODE_BIN: OK", got["opencode (apply agent)"].status == doctor.OK)
    guess = home / ".opencode" / "bin"
    guess.mkdir(parents=True)
    (guess / "opencode").write_text("#!/bin/sh\n")
    check("runner=opencode with ~/.opencode/bin/opencode: OK",
          names(JOBO_APPLY_RUNNER="opencode")["opencode (apply agent)"].status == doctor.OK)


# --- [13] real opencode against a fake provider (skipped without opencode) ------------------------


def test_fake_provider_events():
    print("\n[13] real opencode + a fake provider: the error events the driver relies on")
    global SKIP
    binary = od.opencode_binary()
    if not binary:
        SKIP += 1
        print("  SKIPPED: opencode is not installed")
        return
    if os.environ.get("JOBO_HOST_HOME"):  # scripts/run_isolated_regressions.py refuses agent subprocesses
        SKIP += 1
        print("  SKIPPED: running under the isolated regression harness (no agent subprocesses)")
        return
    import subprocess

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": [{"id": "quota"}, {"id": "ratelimit"}]}).encode())

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
            if body.get("model") == "quota":
                code, err = 429, {"error": {"message": "You exceeded your current quota: usage limit reached",
                                            "type": "insufficient_quota", "code": "insufficient_quota"}}
            else:
                code, err = 429, {"error": {"message": "Rate limit reached, slow down", "type": "rate_limit_error"}}
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("retry-after", "2")
            self.end_headers()
            self.wfile.write(json.dumps(err).encode())

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    cfg_dir, cwd = TMP / "fake_cfg", TMP / "fake_cwd"
    cfg_dir.mkdir()
    cwd.mkdir()
    cfg = {"$schema": "https://opencode.ai/config.json",
           "provider": {"fake": {"npm": "@ai-sdk/openai-compatible", "name": "Fake",
                                 "options": {"baseURL": f"http://127.0.0.1:{srv.server_port}/v1", "apiKey": "x"},
                                 "models": {"quota": {"name": "quota"}, "ratelimit": {"name": "ratelimit"}}}},
           "permission": {"*": "deny"}}
    env = od.process_environment(cfg, cfg_dir)
    try:
        for model, want_quota, wait in (("fake/quota", True, 40), ("fake/ratelimit", False, 10)):
            report = od.RunReport(model=model)
            try:
                p = subprocess.run(od.build_command(binary, model, "hi"), cwd=cwd, env=env, capture_output=True,
                                   text=True, timeout=wait)
                out = p.stdout
            except subprocess.TimeoutExpired as e:  # rate limits retry forever: the driver's deadline ends them
                out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            for line in out.splitlines():
                if line.strip().startswith("{"):
                    od.apply_event(report, json.loads(line))
            if want_quota:
                check("real opencode: a quota error arrives as provider.quota", report.quota_hit, f"{report.error_type!r}")
            else:
                check("real opencode: a rate limit arrives as provider.rate-limit retries",
                      report.rate_limit_retries >= 1 and not report.quota_hit, f"{report.rate_limit_retries}")
    finally:
        srv.shutdown()


def main() -> int:
    try:
        for fn in (test_config, test_real_prompts_have_no_password, test_normal_stream, test_no_finish_and_budget,
                   test_rate_limit_and_errors, test_quota_and_fallback, test_fallback_decision, test_captcha_verdict,
                   test_runner_switch, test_sent_park, test_driver_hardening, test_doctor, test_fake_provider_events):
            fn()
    finally:
        agent_driver._JOB = agent_driver._JobContext()
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{PASS} passed, {FAIL} failed" + (f", {SKIP} skipped" if SKIP else ""))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
