#!/usr/bin/env python3
"""Offline tests for module4/opencode_driver.py, the only apply runner.

No model, no real browser, no opencode process: the process seam
(opencode_driver.spawn) is replaced by an object that replays recorded
`opencode run --format json` event streams (scripts/fixtures/opencode_events/) and
writes the tool server's result/state files at the right moment, the way the real
tool server does. The two error streams (provider.quota, provider.rate-limit) were
recorded from the real opencode against a fake OpenAI-compatible provider.

Covers: the per-job config (permission '*' denied, codemode false, isolation
variables, nothing secret in it), the command line, normal / quota / rate-limit /
no-finish / step-budget / captcha streams, the quota -> fallback decision, the
runner setting and the apply preflight (against a stub opencode CLI), and (when opencode is installed) the real event shapes of a fake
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
os.environ["JOBO_OPENKODO_ENV_FILE"] = str(TMP / "hermes.env")
(TMP / "hermes.env").write_text("OPENKODO_API_KEY=ok-driver-SENTINEL\n")
os.environ["JOBO_OPENCODE_DB_PATH"] = str(TMP / "opencode.db")
import sqlite3  # noqa: E402

_con = sqlite3.connect(TMP / "opencode.db")
_con.execute("CREATE TABLE credential (id text PRIMARY KEY, integration_id text, label text NOT NULL, "
             "value text NOT NULL, connector_id text, method_id text, active integer, "
             "time_created integer NOT NULL, time_updated integer NOT NULL)")
_con.commit()
_con.close()
for _var in ("JOBO_APPLY_MODEL", "JOBO_APPLY_FALLBACK_MODEL", "JOBO_APPLY_RUNNER", "JOBO_APPLY_MAX_TURNS"):
    os.environ.pop(_var, None)

import bw_test_support  # noqa: E402  (stub bw only; clears BW_SESSION; no real session file is read)
from module4 import agent_driver, bitwarden, browser_session, needs_you, opencode_driver as od, prompts_tools, runner  # noqa: E402
from policy import model_limits, openkodo, personal  # noqa: E402

openkodo.reset_cache()

bw_test_support.guard_environment()

def _never_launch_a_browser(*args, **kwargs):
    raise AssertionError("tests must never launch or recover the production browser (port 9333)")


# form_filler._ensure_browser would otherwise "recover" an unreachable CDP URL by starting Chrome on
# the production port with the default profile ($HOME/jobo-linkedin-profile).
browser_session.ensure_browser_running = browser_session.ensure_healthy = _never_launch_a_browser

FIXTURES = REPO / "scripts" / "fixtures" / "opencode_events"
PRIMARY, FALLBACK = model_limits.primary_model(), model_limits.fallback_model("apply")
PBASE, FBASE = model_limits.block_key(PRIMARY), model_limits.block_key(FALLBACK)
# A sentinel stands in for a password the tool server fetched: it is in the scrub set (as
# fill_password puts every fetched password there), so it must never appear anywhere we write.
SENTINEL_PASSWORD = "Sntl-9fK2!pWq-driver-sentinel"
PASSWORDS = [SENTINEL_PASSWORD]
agent_driver.submission_audit.register_secret(SENTINEL_PASSWORD)
PASS = FAIL = SKIP = 0


def summary_line() -> str:
    """The last line of a run. `N/M passed` is the form scripts/run_isolated_regressions.py counts."""
    return f"{PASS}/{PASS + FAIL} passed" + (f", {FAIL} FAILED" if FAIL else "") + (f", {SKIP} skipped" if SKIP else "")


def check(label: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}".encode("utf-8", "replace").decode("utf-8"))


def fixture(name: str) -> list[str]:
    return [l for l in (FIXTURES / f"{name}.jsonl").read_text().splitlines() if l.strip()]


# --- the replaying process ---------------------------------------------------------------


class FakeProcess:
    """Stands in for OpenCodeProcess: replays stdout lines, writes the tool server's files."""

    def __init__(self, lines, env, *, result=None, state=None, result_at=None, hang=False, server=None):
        self.lines, self.i, self.hang = list(lines), 0, hang
        self.killed = False
        cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        tool_env = cfg["mcp"]["jobo"]["environment"]
        self.result_path, self.state_path = Path(tool_env["JOBO_TOOL_RESULT"]), Path(tool_env["JOBO_TOOL_STATE"])
        self.result, self.state = result, state or {}
        # write the verdict right after this many lines were read (default: at the last line)
        self.result_at = len(self.lines) if result_at is None else result_at
        self.server = None
        if server:
            # a sleeping stand-in for the tool server whose command line is built the way the real
            # config builds it ("server" = "own": this job's state path; "other": someone else's)
            import subprocess
            marker = str(self.state_path) if server == "own" else "/somewhere/else/other.state.json"
            self.server = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                                            "module4/tool_server.py", "--job-state", marker],
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.3)
            state = dict(state or {}, pid=self.server.pid)
            self.state = state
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
        proc = self.make(env, script)
        self.procs.append(proc)
        return proc

    def make(self, env, script):
        return FakeProcess(env=env, **script)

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
    check("its command line carries this job's own state-file path (kill_tool_server checks it)",
          mcp["command"][-2:] == ["--job-state", "/tmp/st.json"], str(mcp["command"]))
    check("the server gets the CDP port, job id, resume, cover and result path",
          mcp["environment"]["JOBO_TOOL_CDP_URL"].endswith(":9344") and mcp["environment"]["JOBO_TOOL_JOB_ID"] == "77"
          and mcp["environment"]["JOBO_TOOL_RESULT"] == "/tmp/res.json" and mcp["environment"]["JOBO_TOOL_COVER"] == "/tmp/c.pdf")
    blob = json.dumps(cfg)
    check("no account password anywhere in the config", not any(pw in blob for pw in PASSWORDS), blob[:200])
    check("the config names no secret-looking keys", not any(k in blob.lower() for k in ("secrets.json", "api_key", "apikey", "token")))
    prov = cfg.get("providers", {}).get("openkodo", {})
    check("the config has the v2 providers block with OpenKodo's model and high/max variants (no key)",
          prov.get("settings", {}).get("baseURL") == "https://api.openkodo.ai/v1"
          and [v.get("id") for v in prov.get("models", {}).get("deepseek-v4.1-flash-1214", {}).get("variants", [])] == ["high", "max"]
          and "OPENKODO_API_KEY" not in blob)

    env = od.process_environment(cfg, Path("/tmp/emptycfg"))
    with patch.dict(os.environ, {"OPENCODE_CONFIG": "/home/me/opencode.json", "OPENCODE_CONFIG_CONTENT": "{stale}",
                                 "OPENKODO_API_KEY": "ok-key-must-be-stripped"}):
        env = od.process_environment(cfg, Path("/tmp/emptycfg"))
    check("OPENCODE_CONFIG_CONTENT is the per-job config", json.loads(env["OPENCODE_CONFIG_CONTENT"]) == cfg)
    check("OPENKODO_API_KEY is stripped from the opencode process environment",
          "OPENKODO_API_KEY" not in env and "ok-key-must-be-stripped" not in json.dumps(env))
    check("a user's OPENCODE_CONFIG is dropped", "OPENCODE_CONFIG" not in env)
    check("isolation: empty config dir, compatibility layer and project config disabled",
          env["OPENCODE_CONFIG_DIR"] == "/tmp/emptycfg" and env["OPENCODE_DISABLE_CLAUDE_CODE"] == "1"
          and env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1")
    cmd = od.build_command("/bin/opencode", PRIMARY, "PROMPT")
    check("the command is `run --standalone --auto --archived --format json -m <model> <prompt>`",
          cmd == ["/bin/opencode", "run", "--standalone", "--auto", "--archived", "--format", "json",
                  "-m", PRIMARY, "PROMPT"], str(cmd))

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
    check("no NEED_* markers or browser_* tool names in the tool prompt",
          not any(m in sys_prompt + user for m in ("NEED_", "browser_snapshot", "STATUS:")))
    flat = " ".join(sys_prompt.split())
    check("the agent is told to use fill_password for every password field, with all three purposes",
          "fill_password(ref, purpose)" in flat and all(f"`{p}`" in flat for p in ("sign_in", "create_account", "reset")))
    check("it may never ask for, guess, type or reveal a password", "never know, choose, type or reveal one" in flat
          and "Never ask for a password, guess one" in flat)
    check("a refusal for a password-manager reason is final: stuck with the fixed wording",
          "finish(status='stuck', detail='needs an account password: <site> (<reason>)')" in flat
          and "do not retry" in flat)
    check("'not a password field' sends the agent to type_text", "not a password field" in flat and "use type_text" in flat)
    check("the old no-password / no-reset-tool wording is gone",
          not any(t in flat for t in ("You have NO password", "No password is available", "there is no reset tool",
                                      "no way to read reset mail", "Without a password, finish stuck",
                                      "you have no password for them", "personal.account_password")))
    check("fill_password is in the tool list and sign-in is tried before a reset",
          "solve_slider, fill_password, finish" in flat and "sign in first" in flat)
    with patch.object(prompts_tools, "_mail_tools_enabled", return_value=True):
        on = " ".join(prompts_tools.system_prompt().split())
    with patch.object(prompts_tools, "_mail_tools_enabled", return_value=False):
        off = " ".join(prompts_tools.system_prompt().split())
    check("mail tools on: open_reset_link is a tool and the reset flow names it with fill_password 'reset'",
          "get_email_code, open_reset_link" in on and "open_reset_link(domain)" in on
          and "fill_password(ref, 'reset')" in on and "never the link" in on)
    check("mail tools off: no open_reset_link anywhere, and a rejected sign-in is stuck (no Forgot password)",
          "open_reset_link" not in off and "get_email_code" not in off.split("click_button, solve_slider")[0]
          and "do not click \"Forgot password\"" in off and "(password reset needs the reset mail)" in off)
    check("the prompt carries no secret-looking vault detail (session, item name, bw)",
          not any(t in on + off for t in ("BW_SESSION", "bw unlock", bitwarden.DEFAULT_STANDARD_ITEM)))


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

    # a submitted job with NO verified upload breaks the user's resume rule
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
    check("... charged like any budget failure (not infra)", not runner._is_infra_failure(out.detail), out.detail)

    proc_holder = Spawner({"lines": lines[:6] * 3, "state": dict(STATE_OK, extra_steps=50), "hang": True})
    with patch.object(agent_driver, "AGENT_TIMEOUT_FIRST_SEC", 1):
        out = run_job(proc_holder, job_id=88012, JOBO_APPLY_MAX_TURNS="2")
    check("extra steps the tool server grants (account setup, long form) extend the budget",
          "step budget" not in out.detail and out.detail.startswith("agent timed out"), out.detail)
    check("a run past the deadline is killed", proc_holder.procs[0].killed)

    long_run = Spawner({"lines": [lines[0]], "hang": True})
    with patch.object(agent_driver, "AGENT_TIMEOUT_FIRST_SEC", 1):
        out = run_job(long_run, job_id=88013)
    check("a hung run times out as stuck (charged)", out.detail.startswith("agent timed out after 1s"), out.detail)
    check("the process group was killed", long_run.procs[0].killed)

    done = Spawner({"lines": lines[: finish_index(lines)], "result": FINISH_OK, "state": STATE_OK,
                    "result_at": finish_index(lines), "hang": True})
    with patch.object(od, "FINISH_GRACE_SEC", 0.2):
        out = run_job(done, job_id=88014)
    check("after finish a process that lingers is killed", out.status == "submitted" and done.procs[0].killed, str(out))


def step_events(n: int) -> list[str]:
    """n step_finish events: each one is a model step the driver counts."""
    sf = next(l for l in fixture("normal") if '"step_finish"' in l)
    return [sf] * n


LONG_FORM = dict(extra_steps=agent_driver.LONG_FORM_STEPS, extra_sec=agent_driver.LONG_FORM_SEC, long_form_extra=True)


def budget_ends(n_steps: int, state: dict, *, job_id: int, **kw) -> bool:
    """True when `n_steps` model steps are enough to hit the step budget (and not the end of the stream)."""
    out = run_job(Spawner({"lines": step_events(n_steps), "state": dict(NO_ACTIONS, **state)}), job_id=job_id, **kw)
    return "ran out of step budget" in out.detail


def test_budgets():
    print("\n[4b] step and time budgets: first try, retry, escalated; a run on the other model starts over")
    unblock()
    first, retry, esc = agent_driver.AGENT_STEPS_FIRST, agent_driver.AGENT_STEPS_RETRY, agent_driver.AGENT_STEPS_ESCALATED
    seen: list[dict] = []

    def capture(reports):
        def fake(**kw):
            kw["left"] = kw["deadline"] - time.monotonic()
            seen.append(kw)
            return reports[len(seen) - 1]
        return fake

    def planned(**kw):
        seen.clear()
        with patch.object(od, "run_once", side_effect=capture([od.RunReport(model=PRIMARY, steps=3, ended="eof")])):
            run_job(Spawner(), **kw)
        return seen[0]

    for label, kw, steps, secs, lift in (
            ("first try", {}, first, agent_driver.AGENT_TIMEOUT_FIRST_SEC, (0, 0)),
            ("retry", {"is_retry": True}, retry, agent_driver.AGENT_TIMEOUT_RETRY_SEC,
             (first - retry, agent_driver.AGENT_TIMEOUT_FIRST_SEC - agent_driver.AGENT_TIMEOUT_RETRY_SEC)),
            ("escalated retry", {"is_retry": True, "budget_boost": True}, esc, agent_driver.AGENT_TIMEOUT_ESCALATED_SEC, (0, 0))):
        got = planned(job_id=88100, **kw)
        check(f"{label}: {steps} steps", got["step_limit"] == steps, str(got["step_limit"]))
        check(f"{label}: {secs}s to the deadline", abs(got["left"] - secs) < 10, str(got["left"]))
        check(f"{label}: the long-form lift is {lift}", got["long_form_lift"] == lift, str(got["long_form_lift"]))
    check("the three time limits really differ (retry < first < escalated)",
          agent_driver.AGENT_TIMEOUT_RETRY_SEC < agent_driver.AGENT_TIMEOUT_FIRST_SEC < agent_driver.AGENT_TIMEOUT_ESCALATED_SEC)
    for name, steps, secs in (("first", agent_driver.AGENT_STEPS_FIRST, agent_driver.AGENT_TIMEOUT_FIRST_SEC),
                              ("retry", agent_driver.AGENT_STEPS_RETRY, agent_driver.AGENT_TIMEOUT_RETRY_SEC),
                              ("escalated", agent_driver.AGENT_STEPS_ESCALATED, agent_driver.AGENT_TIMEOUT_ESCALATED_SEC)):
        check(f"{name}: the clock leaves 25 s for every step of the budget", secs >= steps * 25, f"{secs / steps:.0f}s")
    got = planned(job_id=88101, is_retry=True, JOBO_APPLY_MAX_TURNS="7")
    check("JOBO_APPLY_MAX_TURNS pins the budget and switches the retry lift off",
          got["step_limit"] == 7 and got["long_form_lift"] == (0, 0), str(got["long_form_lift"]))

    # A limit is never the job's fault: the run on the other model gets the whole budget and a
    # new deadline, however late the limit struck (it starts the form again from the top).
    limit = dict(error_type=od.QUOTA_ERROR, limit_reason="quota", ended="eof", state=dict(NO_ACTIONS))
    for label, kw, base in (("first try", {}, first), ("retry", {"is_retry": True}, retry)):
        seen.clear()
        reports = [od.RunReport(model=PRIMARY, steps=base, **limit),
                   od.RunReport(model=FALLBACK, steps=5, ended="eof")]
        with patch.object(od, "run_once", side_effect=capture(reports)):
            run_job(Spawner(), job_id=88102, **kw)
        check(f"{label}: the run on the other model happened, even after the limit ate every step",
              [c["model"] for c in seen] == [PRIMARY, FALLBACK], str([c["model"] for c in seen]))
        check(f"{label}: ... with the full {base} steps again",
              [c["step_limit"] for c in seen] == [base, base], str([c["step_limit"] for c in seen]))
        check(f"{label}: ... and a deadline of its own",
              len(seen) == 2 and seen[1]["deadline"] > seen[0]["deadline"])
        unblock()

    # The same limits, seen from the event stream: a long form lifts a RETRY to the first-try budget.
    check("setup: a retry with a long form has retry + LONG_FORM_STEPS + the lift to the first try",
          retry + LONG_FORM["extra_steps"] + (first - retry) == first + LONG_FORM["extra_steps"])
    total = first + LONG_FORM["extra_steps"]
    check("retry + long form: the budget is NOT cut at the retry budget plus the allowance",
          not budget_ends(total - 1, LONG_FORM, job_id=88104, is_retry=True))
    check("... it ends at first-try budget + LONG_FORM_STEPS", budget_ends(total, LONG_FORM, job_id=88105, is_retry=True))
    plain = dict(extra_steps=agent_driver.LONG_FORM_STEPS, extra_sec=agent_driver.LONG_FORM_SEC)  # granted, no long-form flag
    check("a retry whose extra steps are not a long form gets only that allowance (no lift)",
          budget_ends(retry + plain["extra_steps"], plain, job_id=88106, is_retry=True)
          and not budget_ends(retry + plain["extra_steps"] - 1, plain, job_id=88107, is_retry=True))
    check("a first try with a long form gets exactly the allowance (the lift is zero)",
          budget_ends(total, LONG_FORM, job_id=88108) and not budget_ends(total - 1, LONG_FORM, job_id=88109))

    # Extra time: account setup / long form push the deadline back.
    def elapsed(extra_sec: int) -> tuple[float, str]:
        proc = Spawner({"lines": [fixture("normal")[0]], "state": dict(NO_ACTIONS, extra_sec=extra_sec), "hang": True})
        started = time.monotonic()
        with patch.object(agent_driver, "AGENT_TIMEOUT_FIRST_SEC", 1):
            out = run_job(proc, job_id=88110)
        return time.monotonic() - started, out.detail

    took, detail = elapsed(0)
    check("without extra time a hung run stops at its 1 s deadline", detail.startswith("agent timed out after 1s") and took < 2.4, f"{took:.1f}s {detail}")
    took, detail = elapsed(2)
    check("2 extra seconds from the tool server (account setup) push the deadline to 3 s",
          detail.startswith("agent timed out after 1s") and 2.6 <= took < 8, f"{took:.1f}s {detail}")


def test_rate_limit_and_errors():
    print("\n[5] provider.rate-limit, provider.auth and other provider errors")
    rl = fixture("ratelimit")
    check("the recorded rate-limit stream has retry events", sum('"retry"' in l for l in rl) >= 2)
    normal = fixture("normal")
    ok_run = {"lines": normal, "result": FINISH_OK, "state": STATE_OK, "result_at": finish_index(normal)}
    unblock()
    transient = [json.dumps({"type": "retry", "error": {"type": "provider.internal",
                                                       "message": "one blip"}})] + normal
    spawner = Spawner({"lines": transient, "result": FINISH_OK, "state": STATE_OK,
                       "result_at": finish_index(transient)})
    out = run_job(spawner, job_id=88019)
    check("a single transient retry is tolerated: same model finishes, nothing blocked",
          spawner.models == [PRIMARY] and out.status == "submitted" and od.blocked_until(PRIMARY) is None,
          f"{spawner.models} {out.status} {out.detail[:80]}")
    spawner = Spawner({"lines": rl, "hang": True}, ok_run)
    with patch.object(agent_driver, "AGENT_TIMEOUT_FIRST_SEC", 1), \
            patch("module4.opencode_driver.time.sleep"):
        out = run_job(spawner, job_id=88020)
    check("a short 429 retry (retry-after 2 s): the run is stopped and the SAME model is retried, submitted, not blocked",
          spawner.models == [PRIMARY, PRIMARY] and spawner.procs[0].killed and out.status == "submitted"
          and out.model == PRIMARY and od.blocked_until(PRIMARY) is None, f"{spawner.models} {out.detail[:80]}")
    unblock()
    long_rl = [l.replace('"retryAfterMs":2000', '"retryAfterMs":300000') for l in rl]
    spawner = Spawner({"lines": long_rl, "hang": True}, ok_run)
    with patch.object(agent_driver, "AGENT_TIMEOUT_FIRST_SEC", 1):
        out = run_job(spawner, job_id=88023)
    check("a long rate-limit retry (>60 s) is unavailable: killed and the job re-runs on the backup",
          spawner.models == [PRIMARY, FALLBACK] and spawner.procs[0].killed, str(spawner.models))
    check("... the backup's verdict is the job's and the primary is blocked",
          out.status == "submitted" and out.model == FALLBACK and od.blocked_until(PRIMARY) is not None, out.detail)
    unblock()
    err = [json.dumps({"type": "error", "error": {"type": "provider.auth", "message": "bad key"}})]
    spawner = Spawner({"lines": err}, ok_run)
    out = run_job(spawner, job_id=88021)
    check("an auth error is unavailable too: switched to the backup, uncharged",
          spawner.models == [PRIMARY, FALLBACK] and out.status == "submitted" and out.model == FALLBACK
          and od.blocked_until(PRIMARY) is not None, out.detail)
    unblock()
    err = [json.dumps({"type": "error", "error": {"type": "provider.no-route", "message": "no route"}})]
    out = run_job(Spawner({"lines": err}), job_id=88022)
    check("a non-unavailable provider error is infra: 'agent produced no verdict ... provider.no-route'",
          runner._is_infra_failure(out.detail) and "provider.no-route" in out.detail, out.detail)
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
    check("the detail says which model ran and why", f"[model: {FALLBACK}; {PRIMARY} was out of usage" in out.detail, out.detail)
    check("a clean re-run is not parked", not out.may_have_been_sent)
    blocked = od.blocked_until()
    check("model_blocked_until was written, in the future", blocked is not None and blocked > datetime.now(timezone.utc))
    data = json.loads((Path(os.environ["JOBO_OPENCODE_STATE_DIR"]) / od.BLOCKED_FILE).read_text())
    entry = data["models"][PBASE]
    check("... keyed by the base model id (no thinking variant)", list(data["models"]) == [PBASE], str(data))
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
        check("... flagged may_have_been_sent and as a usage limit (the runner charges nothing)",
              out.may_have_been_sent and out.usage_limit and runner._is_infra_failure(out.detail)
              and "may already have been sent" in out.detail, out.detail)
        check("... and the primary is still blocked for later jobs", od.blocked_until() is not None)
    unblock()
    spawner = Spawner({"lines": quota, "state": acted(type_text=0)}, ok_run)
    run_job(spawner, job_id=88060)
    check("plain typing alone does not forbid the re-run (zero actions)", spawner.models == [PRIMARY, FALLBACK], str(spawner.models))

    # S1: the fallback acted and then ran out too: both blocked, and this job is parked.
    unblock()
    spawner = Spawner({"lines": quota, "state": NO_ACTIONS}, {"lines": quota, "state": acted(click_button=1)})
    out = run_job(spawner, job_id=88061)
    check("quota on the fallback too: both were tried", spawner.models == [PRIMARY, FALLBACK], str(spawner.models))
    check("... the fallback had acted, so the job is flagged for parking",
          out.may_have_been_sent and out.usage_limit and "may already have been sent" in out.detail, out.detail)
    check("... both blocks are recorded, so the runner stops the stage",
          od.blocked_until() is not None and od.blocked_until(FALLBACK) is not None)

    unblock()
    spawner = Spawner({"lines": quota, "state": NO_ACTIONS}, {"lines": quota, "state": NO_ACTIONS})
    out = run_job(spawner, job_id=88062)
    check("both out of quota with nothing done: a usage limit, nothing to park",
          out.usage_limit and runner._is_usage_limit(out.detail) and not out.may_have_been_sent, out.detail)

    unblock()
    spawner = Spawner({"lines": quota, "state": acted(click=1)})
    out = run_job(spawner, job_id=88063, JOBO_APPLY_MODEL=FALLBACK)
    check("with the fallback as the only model there is no second run, and it is parked after acting",
          spawner.models == [FALLBACK] and out.usage_limit and out.may_have_been_sent, out.detail)
    unblock()


def test_limit_halt_verdicts():
    print("\n[8b] tool-server halt: truthful not-sent, may_have_been_sent parking, confirmed submit kept")
    lines = fixture("normal")
    at = finish_index(lines)
    halt = "click_button limit (5 clicks)"
    base = dict(NO_ACTIONS, halted=True, halt_reason=halt, submit_maybe=False, submit_confirmed=False)

    def run_with(status, detail, state, jid):
        res = dict(FINISH_OK, status=status, detail=detail)
        return run_job(Spawner({"lines": lines, "result": res, "state": state, "result_at": at}), job_id=jid)

    out = run_with("submitted", "I submitted it", base, 88201)
    check("halted without submit_maybe: finish(submitted) becomes stuck with 'stopped ... before submitting; not sent'",
          out.status == "stuck" and f"stopped at {halt} before submitting; not sent" in out.detail
          and not out.may_have_been_sent, out.detail)

    out = run_with("submitted", "I submitted it", dict(base, submit_maybe=True), 88202)
    check("halted with submit_maybe and no confirmation: stuck, may_have_been_sent, says it may already have been sent",
          out.status == "stuck" and out.may_have_been_sent
          and f"stopped at {halt} after an action that may have submitted; it may already have been sent" in out.detail,
          out.detail)

    out = run_with("stuck", "gave up", dict(base, submit_maybe=True), 88203)
    check("halted with submit_maybe and an honest stuck verdict: still may_have_been_sent with the truthful detail",
          out.status == "stuck" and out.may_have_been_sent and "may already have been sent" in out.detail, out.detail)

    out = run_with("submitted", "Application submitted",
                   dict(base, submit_maybe=True, submit_confirmed=True), 88204)
    check("halted after a confirmed submission: the genuine submitted verdict is kept and not parked",
          out.status == "submitted" and not out.may_have_been_sent, out.detail)

    cut = lines[: finish_index(lines) - 1]
    out = run_job(Spawner({"lines": cut, "state": dict(base, submit_maybe=True)}), job_id=88205)
    check("halted with submit_maybe and no finish at all: stuck, may_have_been_sent, truthful detail",
          out.status == "stuck" and out.may_have_been_sent and "may already have been sent" in out.detail, out.detail)
    out = run_job(Spawner({"lines": cut, "state": base}), job_id=88206)
    check("halted without submit_maybe and no finish: stuck with the not-sent detail, not parked",
          out.status == "stuck" and f"stopped at {halt} before submitting; not sent" in out.detail
          and not out.may_have_been_sent, out.detail)


def test_fallback_decision():
    print("\n[7] model_to_switch_to, choose_model, block file")
    unblock()
    f = od.model_to_switch_to
    base = dict(model=PRIMARY, limit_hit=True, actions=0)
    check("primary + limit + no action -> the fallback", f(**base) == FALLBACK)
    check("fallback + limit + no action -> the primary (the same, in reverse)", f(**{**base, "model": FALLBACK}) == PRIMARY)
    check("any counted action forbids the re-run", f(**{**base, "actions": 1}) is None)
    check("no limit -> no switch", f(**{**base, "limit_hit": False}) is None)
    od.block_model(FALLBACK, "test", seconds=600)
    check("the other model is out too -> nowhere to switch", f(**base) is None)
    with patch.dict(os.environ, {"JOBO_APPLY_FALLBACK_MODEL": PRIMARY}):
        check("primary == fallback -> no switch", f(**base) is None)
    unblock()
    check("choose_model: primary when nothing is blocked", od.choose_model() == PRIMARY)
    od.block_model(PRIMARY, "test", seconds=600)
    check("choose_model: fallback while the primary is blocked", od.choose_model() == FALLBACK)
    check("choose_model: primary again once the block passed",
          od.choose_model(datetime.now(timezone.utc) + timedelta(hours=2)) == PRIMARY)
    od.block_model(FALLBACK, "test", seconds=3600)
    check("choose_model: both blocked -> the one that comes back first", od.choose_model() == PRIMARY)
    check("blocking a second model keeps the first", od.blocked_until(PRIMARY) is not None and od.blocked_until(FALLBACK) is not None)
    with patch.dict(os.environ, {"JOBO_APPLY_MODEL": "openkodo/other"}):
        check("JOBO_APPLY_MODEL picks the primary and gets the default #high thinking",
              od.primary_model() == "openkodo/other#high")
    unblock()

    # N2: a bad JOBO_MODEL_BLOCK_SEC never crashes the job that hit the quota error
    for bad in ("soon", "-5", "0", "1e999999", "nan"):
        with patch.dict(os.environ, {"JOBO_MODEL_BLOCK_SEC": bad}):
            check(f"JOBO_MODEL_BLOCK_SEC={bad!r} falls back to the default", od.block_seconds() == od.DEFAULT_BLOCK_SEC)
    for huge in ("1e12", "1000000000000", "99999999999999999999"):
        with patch.dict(os.environ, {"JOBO_MODEL_BLOCK_SEC": huge}):
            check(f"JOBO_MODEL_BLOCK_SEC={huge} is clamped to a week, not an OverflowError", od.block_seconds() == od.MAX_BLOCK_SEC)
    try:
        until = od.block_model(PRIMARY, "huge", seconds=10**13)
        check("block_model clamps a huge duration instead of overflowing datetime",
              until - datetime.now(timezone.utc) <= timedelta(seconds=od.MAX_BLOCK_SEC + 5))
    except OverflowError:
        check("block_model clamps a huge duration instead of overflowing datetime", False, "OverflowError")
    unblock()
    with patch.dict(os.environ, {"JOBO_MODEL_BLOCK_SEC": "120"}):
        check("a good JOBO_MODEL_BLOCK_SEC is used", od.block_seconds() == 120)
    with patch.dict(os.environ, {"JOBO_MODEL_BLOCK_SEC": "soon"}):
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


# --- [9] the runner setting and the apply preflight ---------------------------------------


def stub_opencode(bin_dir: Path) -> Path:
    """A shell script that answers `opencode auth list --format json` and `opencode models` from the
    environment (STUB_AUTH / STUB_AUTH_RC, STUB_MODELS / STUB_MODELS_RC), like the real CLI does."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "opencode"
    script.write_text(
        "#!/bin/sh\n"
        '[ "$1" = "--standalone" ] && shift\n'
        'case "$1" in\n'
        '  auth) printf "%s" "$STUB_AUTH"; exit "${STUB_AUTH_RC:-0}" ;;\n'
        '  models) printf "%s" "$STUB_MODELS"; exit "${STUB_MODELS_RC:-0}" ;;\n'
        "esac\n"
        "exit 2\n")
    script.chmod(0o755)
    return script


def auth_json(*provider_ids: str) -> str:
    """`opencode auth list --format json` output: one entry per provider with its stored connections."""
    return json.dumps([{"id": pid, "name": pid.title(), "connections": [{"type": "oauth", "label": "stored"}]}
                       for pid in provider_ids])


def test_runner_switch():
    print("\n[9] JOBO_APPLY_RUNNER is gone: opencode is the only runner (module4/runner.py)")
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from db.models import Base, JobModel
    from module4 import preflight
    from module4.outcome_taxonomy import classify_outcome

    def setting(value):
        env = {} if value is None else {"JOBO_APPLY_RUNNER": value}
        with patch.dict(os.environ, env):
            if value is None:
                os.environ.pop("JOBO_APPLY_RUNNER", None)
            return od.runner_setting_error()

    check("JOBO_APPLY_RUNNER unset: no error", setting(None) is None)
    check("blank or whitespace: no error", setting("") is None and setting("   ") is None)
    check("opencode in any case: still accepted, so an existing .env keeps working",
          all(setting(v) is None for v in ("opencode", "OpenCode", " OPENCODE ")))
    for bad in ("hermes", "Hermes", "other-runner"):
        msg = setting(bad)
        check(f"JOBO_APPLY_RUNNER={bad}: an error that names the last Hermes commit and the fix",
              bool(msg) and "df19a5c" in msg and bad in msg and "Unset JOBO_APPLY_RUNNER" in msg, str(msg))
    check("the removed-runner note says Hermes can be recovered from git history",
          "git history" in od.RUNNER_REMOVED_NOTE and "df19a5c" in od.RUNNER_REMOVED_NOTE)

    pdf = TMP / "r2.pdf"
    pdf.write_bytes(b"%PDF-fake")
    engine = create_engine(f"sqlite:///{TMP / 'jobs.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()

    def add_job(jid):
        session.query(JobModel).delete()
        session.add(JobModel(
            id=jid, company_name="Acme", job_title="SWE", job_url=f"https://www.linkedin.com/jobs/view/{jid}/",
            applied=False, referred_json="[]", metadata_json="{}", module2_attempted=True,
            module2_enriched_at=datetime.now(), should_apply=True, module3_fit_score=4,
            module3_cover_pdf_path=str(pdf), module4_attempts=0,
            module4_last_status=None, module4_outcome=classify_outcome(applied=False, last_status=None)))
        session.commit()

    def go(env=None, *, stub_preflight=True):
        seen = []

        def fake_oc(**kw):
            seen.append(kw)
            return agent_driver.ApplyOutcome("closed", "posting closed", model="m")

        with ExitStack() as st:
            st.enter_context(patch.dict(os.environ, {"JOBO_OPENCODE_BIN": sys.executable, **(env or {})}))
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
            if stub_preflight:  # the real one runs the opencode CLI
                st.enter_context(patch.object(od, "preflight_problem", return_value=None))
            result = runner.run_module4(session)
        return seen, result, audits

    add_job(501)
    seen, result, audits = go()
    check("the opencode driver ran the job; the stage was not aborted",
          len(seen) == 1 and not result.apply_unusable and result.attempted == 1, str(result.details))
    kw = seen[0]
    check("the tool-based prompt reaches the driver",
          "finish(" in kw["system_prompt"] and "NEED_" not in kw["system_prompt"] and "finish(" in kw["user_prompt"])
    check("the model is recorded in the audit record", audits.call_args.kwargs.get("agent_model") == "m")

    add_job(502)
    seen, result, _ = go({"JOBO_APPLY_RUNNER": "opencode"})
    check("JOBO_APPLY_RUNNER=opencode (any case) runs the same way", len(seen) == 1 and result.attempted == 1)

    add_job(503)
    seen, result, _ = go({"JOBO_APPLY_RUNNER": "hermes"}, stub_preflight=False)
    check("JOBO_APPLY_RUNNER=hermes: the stage does not start, nothing is charged, no agent runs",
          bool(result.apply_unusable) and result.attempted == 0 and not seen, str(result.details))
    check("... and the reason names the last Hermes commit",
          "df19a5c" in result.apply_unusable and any(d.startswith("ABORTED:") for d in result.details), result.apply_unusable)
    check("... the stage is reported unhealthy", not runner.health_verdict(result).healthy)
    check("... the job keeps its attempts", session.get(JobModel, 503).module4_attempts == 0)

    with patch.dict(os.environ, {"JOBO_OPENCODE_BIN": "/nonexistent/opencode"}):
        res = runner.Module4Result()
        check("opencode without the binary: preflight refuses to start", runner.apply_preflight(res) is False
              and "opencode binary was not found" in res.apply_unusable, res.apply_unusable)
    session.close()


def test_model_in_audit_record():
    print("\n[9c] the model that ran a job is written into its submission audit record (outcome.model -> agent_model)")
    from module4 import submission_audit

    audit_dir = TMP / "audit"
    with patch.object(submission_audit, "AUDIT_DIR", audit_dir):
        path = submission_audit.write_audit_record(
            job_id=88123, company="Acme", title="SWE", url="https://example.com/j/1", status="submitted",
            detail="done", fields_filled={"Name": "Alex"}, resume_path="", cover_path=None, attempt_number=1,
            agent_model=PRIMARY)
        blank = submission_audit.write_audit_record(
            job_id=88124, company="Acme", title="SWE", url="https://example.com/j/2", status="closed",
            detail="gone", fields_filled={}, resume_path="", cover_path=None, attempt_number=1)
    record = json.loads(Path(path).read_text()) if path else {}
    check("write_audit_record stores agent_model", record.get("agent_model") == PRIMARY, str(record)[:200])
    check("a record without a model has no agent_model key", blank is not None and "agent_model" not in json.loads(Path(blank).read_text()))
    # the runner hands outcome.model to it (checked through run_module4 in [9]); here: where outcome.model comes from
    report = od.RunReport(model=FALLBACK)
    report.result = {"status": "submitted", "detail": "sent", "fields_filled": {}}
    out = od.outcome_from_report(report, base_budget=80, timeout_sec=60)
    check("outcome_from_report: outcome.model is the model of the run that produced the verdict",
          out.status == "submitted" and out.model == FALLBACK, str(out))


def test_preflight():
    print("\n[9b] apply preflight: runner setting, binary, sign-in, model (a stub opencode CLI, no network)")
    import logging

    stub = stub_opencode(TMP / "stub_bin")

    def fake_cli(binary, *args):
        """What the stub script would print, without starting a process: scripts/run_isolated_regressions.py
        refuses subprocesses it does not know. One check below runs the real script when that is allowed."""
        if args[:1] == ("--standalone",):
            args = args[1:]
        if args[:2] == ("auth", "list"):
            return int(os.environ.get("STUB_AUTH_RC", "0")), os.environ.get("STUB_AUTH", "")
        if args[:1] == ("models",):
            return int(os.environ.get("STUB_MODELS_RC", "0")), os.environ.get("STUB_MODELS", "")
        return 2, ""

    cli_patch = patch.object(od, "_cli", side_effect=fake_cli)
    cli_patch.start()
    both_models = f"{PBASE}\n{FBASE}\nsomething/else\n"
    good = {"JOBO_OPENCODE_BIN": str(stub), "STUB_AUTH": auth_json("openkodo", "opencode"),
            "STUB_MODELS": both_models, "STUB_AUTH_RC": "0", "STUB_MODELS_RC": "0"}

    def problem(**env):
        merged = {"JOBO_APPLY_RUNNER": "", "JOBO_APPLY_MODEL": "", "JOBO_APPLY_FALLBACK_MODEL": "", **good, **env}
        with patch.dict(os.environ, merged):
            return od.preflight_problem()

    class Capture(logging.Handler):
        def __init__(self):
            super().__init__(logging.WARNING)
            self.lines = []

        def emit(self, record):
            self.lines.append(record.getMessage())

    check("signed in to both providers, both models listed: no problem", problem() is None, str(problem()))
    got = problem(JOBO_OPENCODE_BIN="/nonexistent/opencode")
    check("missing binary: stops, says how to install and where to point JOBO_OPENCODE_BIN",
          bool(got) and "opencode binary was not found" in got and "JOBO_OPENCODE_BIN" in got, str(got))
    got = problem(JOBO_APPLY_RUNNER="hermes")
    check("a removed runner setting is reported before anything else (even with a good opencode)",
          bool(got) and "df19a5c" in got, str(got))
    got = problem(JOBO_APPLY_RUNNER="hermes", JOBO_OPENCODE_BIN="/nonexistent/opencode")
    check("... and ahead of a missing binary", bool(got) and "df19a5c" in got and "not found" not in got, str(got))

    # auth_problem: `opencode auth list --format json` -> [{id, name, connections}]
    with patch.dict(os.environ, {**good, "JOBO_APPLY_MODEL": ""}):
        check("auth_problem: primary provider present -> None", od.auth_problem(str(stub)) is None)
    with patch.dict(os.environ, {**good, "STUB_AUTH": auth_json("opencode")}):
        got = od.auth_problem(str(stub))
        check("auth_problem: primary provider absent -> names the provider and the model, tells you to sign in",
              bool(got) and "'openkodo'" in got and PRIMARY in got and "opencode auth login" in got
              and "signed in: opencode" in got, str(got))
        check("... with a usable fallback the stage still starts on the backup",
              problem(STUB_AUTH=auth_json("opencode")) is None)
    got = problem(STUB_AUTH="[]")
    check("auth_problem: nothing stored at all -> 'signed in: nothing'", bool(got) and "signed in: nothing" in got, str(got))
    got = problem(STUB_AUTH=json.dumps([{"id": "openkodo", "name": "OpenKodo", "connections": []}]))
    check("auth_problem: a provider listed with no connection is not signed in", bool(got) and "'openkodo'" in got, str(got))
    got = problem(STUB_AUTH_RC="1", STUB_AUTH="boom")
    check("auth_problem: `opencode auth list` failing stops the stage with its exit code",
          bool(got) and "`opencode auth list` failed" in got and "exit 1" in got, str(got))
    cap = Capture()
    od.logger.addHandler(cap)
    try:
        got = problem(STUB_AUTH="OpenKodo  stored\n(not json)")
    finally:
        od.logger.removeHandler(cap)
    check("auth_problem: output that is not the JSON shape is a warning, never a stop",
          got is None and any("unexpected" in line for line in cap.lines), f"{got} {cap.lines}")
    with patch.dict(os.environ, {**good, "JOBO_APPLY_MODEL": "opencode-go/deepseek-v4.1-flash"}):
        check("auth_problem: a model of opencode-go is served by the `opencode` login",
              od.auth_problem(str(stub)) is None)
    with patch.dict(os.environ, {**good, "STUB_AUTH": auth_json("openkodo")}):
        check("... and is not signed in without it", "opencode-go" in (od.auth_problem(str(stub), FALLBACK) or ""))

    # model_problem: `opencode models`
    with patch.dict(os.environ, good):
        check("model_problem: primary listed -> None", od.model_problem(str(stub)) is None)
    got = problem(STUB_MODELS="opencode-go/other-model\nsomething/else\n")
    check("model_problem: primary missing from `opencode models` -> stops when the fallback is unusable too",
          bool(got) and PBASE in got and "is not offered" in got and "JOBO_APPLY_MODEL" in got, str(got))
    check("model_problem: a JOBO_APPLY_MODEL that is listed passes",
          problem(JOBO_APPLY_MODEL="something/else", STUB_AUTH=auth_json("something", "opencode")) is None)
    with patch.dict(os.environ, {**good, "JOBO_APPLY_MODEL": "typo/model"}):
        got = od.model_problem(str(stub), "typo/model")
    check("model_problem: an unknown model names the typo in the message", bool(got) and "typo/model" in got, str(got))
    cap = Capture()
    od.logger.addHandler(cap)
    try:
        got = problem(JOBO_APPLY_MODEL="typo/model", STUB_AUTH=auth_json("typo", "opencode"))
    finally:
        od.logger.removeHandler(cap)
    check("preflight with an unusable primary but a usable fallback starts on the backup and warns",
          got is None and any("Primary model" in line and "typo/model" in line for line in cap.lines), f"{got} {cap.lines}")
    check("... and blocks the primary so the stage really starts on the backup",
          model_limits.block_key(model_limits.choose_model()) == FBASE, model_limits.choose_model())
    unblock()
    got = problem(STUB_MODELS_RC="3", STUB_MODELS="")
    check("model_problem: `opencode models` failing stops with its exit code",
          bool(got) and "`opencode models` failed" in got and "exit 3" in got, str(got))
    check("model_problem: an empty listing is not a reason to stop", problem(STUB_MODELS="") is None)

    # the fallback model is optional: a problem with it only warns
    for label, env in (("not signed in", {"STUB_AUTH": auth_json("openkodo")}),
                       ("not listed", {"STUB_MODELS": f"{PBASE}\n"})):
        cap = Capture()
        od.logger.addHandler(cap)
        try:
            got = problem(**env)
        finally:
            od.logger.removeHandler(cap)
        check(f"fallback model {label}: preflight passes and only warns, naming the fallback",
              got is None and any("Fallback model" in line and FBASE in line for line in cap.lines), f"{got} {cap.lines}")

    # through the runner: the stage must not start, and says why
    for label, env, expect in (("no sign-in for the primary or fallback", {"STUB_AUTH": auth_json("none")}, "not signed in"),
                               ("unknown model", {"STUB_MODELS": "x/y\n"}, "not offered")):
        with patch.dict(os.environ, {"JOBO_APPLY_RUNNER": "", "JOBO_APPLY_MODEL": "", **good, **env}):
            res = runner.Module4Result()
            ok = runner.apply_preflight(res)
        check(f"runner.apply_preflight, {label}: False, reason recorded, ABORTED detail, nobody charged",
              ok is False and expect in res.apply_unusable and "no job was charged" in res.apply_unusable
              and any(d.startswith("ABORTED:") for d in res.details), res.apply_unusable)
    with patch.dict(os.environ, {"JOBO_APPLY_RUNNER": "", "JOBO_APPLY_MODEL": "", **good}):
        res = runner.Module4Result()
        check("runner.apply_preflight with a healthy stub: True, nothing recorded",
              runner.apply_preflight(res) is True and not res.apply_unusable and not res.details)
    cli_patch.stop()
    if not os.environ.get("JOBO_HOST_HOME"):  # the real stub script, through the real _cli
        with patch.dict(os.environ, good):
            code, out = od._cli(str(stub), "--standalone", "auth", "list", "--format", "json")
            check("_cli runs the opencode binary and returns (exit code, stdout)",
                  code == 0 and json.loads(out)[0]["id"] == "openkodo", f"{code} {out[:80]}")
            check("_cli: a binary that cannot run is (-1, reason), never an exception",
                  od._cli("/nonexistent/opencode", "--standalone", "models")[0] == -1)


# --- [10] parking a job that may have been sent ----------------------------------------------


class RealServerProcess:
    """Stands in for opencode, but the tool server is REAL and in its own process: started from the
    command and environment of the config opencode would read, driven over stdio (initialize, then
    finish). It writes the result and state files; the driver then reads them like a real run."""

    def __init__(self, env, *, finish, guard=None, seen=None, lines=()):
        import subprocess

        mcp = json.loads(env["OPENCODE_CONFIG_CONTENT"])["mcp"]["jobo"]
        tool_env = mcp["environment"]
        self.guard_file = tool_env["JOBO_RESUME_GUARD_FILE"]
        from module4.guards import resume_guard

        self.seen_path = resume_guard.seen_file(self.guard_file)
        self.seen_existed_at_spawn = Path(self.seen_path).exists()
        if guard is not None:  # what the uploader / guards of an earlier step wrote into the job's folder
            Path(self.guard_file).write_text(json.dumps(guard))
        if seen is not None:
            Path(self.seen_path).write_text(json.dumps(seen))
        self.lines, self.i, self.killed = list(lines), 0, False
        self.server = subprocess.Popen(mcp["command"], env={**os.environ, **tool_env}, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        for mid, msg in enumerate((
                {"method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"method": "tools/call", "params": {"name": "finish", "arguments": finish}}), start=1):
            self.server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, **msg}) + "\n")
            self.server.stdin.flush()
            reply = json.loads(self.server.stdout.readline())
            assert "error" not in reply, reply

    def next_line(self, timeout):
        if self.i < len(self.lines):
            self.i += 1
            return self.lines[self.i - 1] + "\n"
        return od._EOF

    def kill_group(self):
        self.killed = True

    def close(self):
        pass


class RealServerSpawner(Spawner):
    def make(self, env, script):
        return RealServerProcess(env, **script)


def test_resume_evidence_across_processes():
    print("\n[10b] resume evidence crosses the process boundary: tool server (real process) -> state/guard files -> driver")
    global SKIP
    if os.environ.get("JOBO_HOST_HOME"):  # scripts/run_isolated_regressions.py refuses subprocesses it does not know
        SKIP += 1
        print("  SKIPPED: starts a real tool server process (isolated regression harness)")
        return
    from module4 import upload_names

    unblock()
    normal = fixture("normal")
    finish = {"status": "submitted", "detail": "Submitted; the page said thanks.", "fields_filled": {"Name": "Alex"}}

    def run(job_id, *, guard=None, seen=None, stale_seen=None):
        spawner = RealServerSpawner({"finish": finish, "guard": guard, "seen": seen, "lines": normal[:3]})
        if stale_seen is not None:  # a file an earlier attempt of this job left in the job's folder
            folder = upload_names.copies_dir() / str(job_id)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "resume_seen.json").write_text(json.dumps(stale_seen))
        out = run_job(spawner, job_id=job_id)
        return out, spawner.procs[0]

    name_of = lambda job_id: Path(upload_names.prepare(job_id, str(TMP / "resume.pdf"), "resume")).name  # noqa: E731
    (TMP / "resume.pdf").write_bytes(b"%PDF-fake resume")

    out, proc = run(88120)
    check("the real tool server's verdict reaches the driver", out.status == "submitted" and out.detail.startswith("Submitted"), str(out))
    check("control: a submit with no resume evidence anywhere is flagged",
          "no verified upload" in out.resume_rule_violation and out.resume_uploads_ok == 0, out.resume_rule_violation)

    job = 88121
    out, proc = run(job, guard={"job_id": job, "upload_name": name_of(job), "verified": False, "resume_uploads_ok": 1})
    check("an upload proved in the job folder is published by the server process and absorbed by the driver",
          out.resume_uploads_ok == 1 and not out.resume_rule_violation, f"{out.resume_uploads_ok} {out.resume_rule_violation}")

    job = 88122
    out, proc = run(job, seen={"upload_name": name_of(job), "what": "submit", "url": "https://example.test/"})
    check("a page showing this job's own file, recorded by the guard's veto, vouches for the submit",
          out.resume_seen_on_page and not out.resume_rule_violation, f"{out.resume_seen_on_page} {out.resume_rule_violation}")
    other = run(88123, seen={"upload_name": "Someone_Else_Resume_1_abc.pdf", "what": "submit"})[0]
    check("a record for another file name does not", not other.resume_seen_on_page and bool(other.resume_rule_violation),
          other.resume_rule_violation)

    job = 88124
    out, proc = run(job, stale_seen={"upload_name": name_of(job), "what": "submit", "url": "https://example.test/old"})
    check("evidence an earlier attempt left in the job folder is cleared before the run starts",
          not proc.seen_existed_at_spawn, "the stale file was still there at spawn time")
    check("... so it cannot vouch for a later submit", bool(out.resume_rule_violation) and not out.resume_seen_on_page,
          f"{out.resume_seen_on_page} {out.resume_rule_violation}")


def test_sent_park():
    print("\n[10] a job cut off after the agent acted is parked: uncharged, skipped by the queue")
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from db.models import Base, JobModel
    from module4 import preflight, query, sent_park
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
            module3_cover_pdf_path=str(pdf), module4_attempts=0,
            module4_last_status=None, module4_outcome=classify_outcome(applied=False, last_status=None)))
        session.commit()

    def stage(outcomes: dict):
        asked = []

        def fake_oc(**kw):
            jid = kw["job_id"]
            asked.append(jid)
            if outcomes[jid].detail == both_out:  # the driver blocks both before it returns
                od.block_model(PRIMARY, "test", seconds=600)
                od.block_model(FALLBACK, "test", seconds=600)
            return outcomes[jid]

        with ExitStack() as st:
            st.enter_context(patch.dict(os.environ, {"JOBO_OPENCODE_BIN": sys.executable}))
            st.enter_context(patch.object(od, "preflight_problem", return_value=None))  # the real one runs the opencode CLI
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
            result = runner.run_module4(session)
        return result, asked

    quota_detail = (f"agent produced no verdict; model provider quota reached on {PRIMARY} after the agent "
                    f"had acted on the page (click_button x1), so the job was not re-run on the fallback model "
                    f"(it may already have been sent) [model: {PRIMARY}]")
    both_out = ("agent produced no verdict; the model provider says the account is out of quota (hit your usage "
                "limit) on opencode-go/deepseek-v4.1-flash: usage limit reached [model: opencode-go/deepseek-v4.1-flash]")

    # (a) primary out of quota after acting: parked, the next job still runs
    add(601, 5)
    add(602, 4)
    unblock()
    parked = agent_driver.ApplyOutcome("stuck", quota_detail, model=PRIMARY, usage_limit=True, may_have_been_sent=True)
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
    both = agent_driver.ApplyOutcome("stuck", both_out, model=FALLBACK, usage_limit=True, may_have_been_sent=True)
    result, asked = stage({611: both, 612: done})
    job = session.get(JobModel, 611)
    check("(c) both models out: the stage stopped before the next job", asked == [611] and bool(result.models_out) and any("MODELS OUT OF USAGE" in d for d in result.details),
          f"{asked} {result.details}")
    check("(c) ... but the job was parked first", sent_park.is_parked(job.module4_last_status) and (job.module4_attempts or 0) == 0,
          str(job.module4_last_status))
    check("(c) ... and the untouched job kept its attempts", (session.get(JobModel, 612).module4_attempts or 0) == 0)

    # (d) both out with nothing done: stop, nothing parked
    unblock()
    session.query(JobModel).delete()
    session.commit()
    add(621, 5)
    clean = agent_driver.ApplyOutcome("stuck", both_out, model=FALLBACK, usage_limit=True)
    result, asked = stage({621: clean})
    job = session.get(JobModel, 621)
    check("(d) both out, nothing done: stage stops and the job is not parked",
          not sent_park.is_parked(job.module4_last_status) and result.sent_parked == 0 and asked == [621], str(job.module4_last_status))
    check("(d) ... it is charged nothing, and not stored as run by a model",
          (job.module4_attempts or 0) == 0 and job.module4_model is None and result.model_counts == {},
          f"{job.module4_model} {result.model_counts}")

    # (e) a per-tool limit halt after a possible submit: parked, uncharged, never retried
    unblock()
    session.query(JobModel).delete()
    session.commit()
    add(631, 5)
    add(632, 4)
    halted_detail = ("stopped at click_button limit (5 clicks) after an action that may have submitted; "
                     "it may already have been sent")
    halted = agent_driver.ApplyOutcome("stuck", halted_detail, model=PRIMARY, may_have_been_sent=True)
    result, asked = stage({631: halted, 632: done})
    job = session.get(JobModel, 631)
    check("(e) a limit-halted job that may have been sent is parked and the stage goes on",
          sent_park.is_parked(job.module4_last_status) and result.sent_parked == 1 and asked == [631, 632],
          f"{asked} {job.module4_last_status}")
    check("(e) ... with no attempt charged and not overwritten as an ordinary failure",
          (job.module4_attempts or 0) == 0 and job.module4_outcome == "stuck" and result.submitted == 0,
          f"{job.module4_attempts} {job.module4_outcome} {result.submitted}")
    check("(e) ... the stored detail names the limit and that it may already have been sent",
          "click_button limit" in (job.module4_last_status or "")
          and "may already have been sent" in (job.module4_last_status or ""), str(job.module4_last_status))
    check("(e) ... the run detail says it was parked",
          any("PARKED" in d and "631" in d and "may already have been sent" in d for d in result.details),
          str(result.details))
    unblock()
    session.close()


# --- [11] hardening: the tool server's process, logs and scrubbing -----------------------------


def test_driver_hardening():
    print("\n[11] stop file, tool server kill (verified by pid AND command line), scrubbed event log")
    import subprocess

    # scripts/run_isolated_regressions.py refuses subprocesses it does not know (and sets JOBO_HOST_HOME):
    # the checks that start a real process are skipped there, the rest still run.
    real_processes = not os.environ.get("JOBO_HOST_HOME")
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    lines = fixture("normal")
    if real_processes:
        mark = "/tmp/jobo-job-1234.state.json"
        server = subprocess.Popen(sleeper + ["module4/tool_server.py", "--job-state", mark], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        recycled = subprocess.Popen(sleeper + ["module4/tool_server.py", "--job-state", "/tmp/another-job.state.json"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        bare = subprocess.Popen(sleeper + ["module4/tool_server.py"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        stranger = subprocess.Popen(sleeper, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(0.3)
            check("kill_tool_server leaves a tool_server.py of ANOTHER job alone (a recycled pid)",
                  od.kill_tool_server(recycled.pid, mark) is False and recycled.poll() is None)
            check("... and one with no job marker on its command line", od.kill_tool_server(bare.pid, mark) is False and bare.poll() is None)
            check("... and refuses to kill anything without a marker", od.kill_tool_server(server.pid) is False and server.poll() is None)
            check("a pid that is not jobo's tool server is left alone", od.kill_tool_server(stranger.pid, mark) is False and stranger.poll() is None)
            check("kill_tool_server stops this job's server (tool_server.py + its state path)", od.kill_tool_server(server.pid, mark) is True)
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            check("... it is gone", server.poll() is not None)
            check("no pid, pid 1 or a dead pid are no-ops",
                  od.kill_tool_server(None, mark) is False and od.kill_tool_server(1, mark) is False
                  and od.kill_tool_server(server.pid, mark) is False)
        finally:
            for proc in (server, recycled, bare, stranger):
                if proc.poll() is None:
                    proc.kill()
                proc.wait()

        # a run kills the server named in the state file when it is this job's ...
        spawner = Spawner({"lines": lines, "result": FINISH_OK, "state": STATE_OK, "result_at": finish_index(lines),
                           "hang": True, "server": "own"})
        with patch.object(od, "FINISH_GRACE_SEC", 0.2):
            run_job(spawner, job_id=88080)
        victim = spawner.procs[0].server
        try:
            victim.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        check("the run ended: the tool server named in the state file was killed", victim.poll() is not None)
        check("the stop file existed before the process group was closed", spawner.procs[0].stop_file_at_close)
        # ... and leaves a process that merely has the same pid alone
        spawner = Spawner({"lines": lines, "result": FINISH_OK, "state": STATE_OK, "result_at": finish_index(lines),
                           "hang": True, "server": "other"})
        with patch.object(od, "FINISH_GRACE_SEC", 0.2):
            run_job(spawner, job_id=88082)
        other = spawner.procs[0].server
        time.sleep(0.3)
        check("a pid in the state file whose command line names another job is NOT killed", other.poll() is None)
        other.kill()
        other.wait()

        # raw bytes that are not UTF-8 on opencode's stdout must not kill the reader thread
        proc = od.OpenCodeProcess([sys.executable, "-c",
                                   "import sys; sys.stdout.buffer.write(b'\\xff\\xfe bad\\n{\"type\":\"step_finish\"}\\n')"],
                                  dict(os.environ), TMP, TMP / "ocp.stderr")
        got = []
        while True:
            line = proc.next_line(5)
            if line is od._EOF or line is None:
                break
            got.append(line)
        proc.close()
        check("invalid UTF-8 on the process's stdout is replaced, not fatal (both lines arrive)",
              len(got) == 2 and '"step_finish"' in got[1], str(got))
    else:
        print("  SKIPPED: kill_tool_server on real processes (isolated regression harness)")
        spawner = Spawner({"lines": lines, "result": FINISH_OK, "state": STATE_OK, "result_at": finish_index(lines), "hang": True})
        with patch.object(od, "FINISH_GRACE_SEC", 0.2):
            run_job(spawner, job_id=88080)
        check("the stop file existed before the process group was closed", spawner.procs[0].stop_file_at_close)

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
    print("\n[12] jobo doctor: the opencode rows (binary, sign-in, the removed runner setting); no Hermes rows")
    from jobo_setup import doctor

    root = TMP / "doctor_root"
    root.mkdir()
    home = TMP / "doctor_home"
    home.mkdir()
    seen_binaries = []

    def opencode_problem(binary):
        seen_binaries.append(binary)
        return problem_holder["text"]

    problem_holder = {"text": None, "fallback": None}
    fallback_seen = []

    def fallback_problem(binary):
        fallback_seen.append(binary)
        return problem_holder["fallback"]

    probe = doctor.Probe(which=lambda n: None, crontab=lambda: "", home=lambda: home,
                         opencode_problem=opencode_problem, opencode_fallback_problem=fallback_problem)

    def names(*, offline=True, **env):
        with patch.dict(os.environ, {"JOBO_APPLY_RUNNER": "", "JOBO_OPENCODE_BIN": "", **env}):
            return {c.name: c for c in doctor.run_checks(root, offline=offline, probe=probe)}

    got = names()
    check("no binary: 'opencode CLI' is MISSING with an install hint",
          got["opencode CLI"].status == doctor.MISSING and "opencode" in got["opencode CLI"].hint)
    check("no binary: there is no sign-in row to report on", "opencode sign-in" not in got)
    got = names(JOBO_OPENCODE_BIN=sys.executable)
    check("JOBO_OPENCODE_BIN: OK", got["opencode CLI"].status == doctor.OK)
    check("offline: key + sign-in rows are NEEDS_LOGIN (not checked) and the probe was not asked",
          got["opencode sign-in"].status == doctor.NEEDS_LOGIN
          and got["OpenKodo key"].status == doctor.NEEDS_LOGIN and not seen_binaries)
    got = names(offline=False, JOBO_OPENCODE_BIN=sys.executable)
    check("online, signed in: key + sign-in rows are OK and the probe got this binary",
          got["opencode sign-in"].status == doctor.OK and got["OpenKodo key"].status == doctor.OK
          and seen_binaries == [sys.executable])
    problem_holder["text"] = "opencode is not signed in for provider 'openkodo'"
    got = names(offline=False, JOBO_OPENCODE_BIN=sys.executable)
    check("online, not signed in: the sign-in row is MISSING and carries the reason",
          got["opencode sign-in"].status == doctor.MISSING and "openkodo" in got["opencode sign-in"].detail)
    check("a usable fallback model: no fallback row", "opencode fallback model" not in got)
    problem_holder["text"] = None
    problem_holder["fallback"] = "model 'opencode-go/x' is not offered by this opencode (see `opencode models`)"
    got = names(offline=False, JOBO_OPENCODE_BIN=sys.executable)
    row = got.get("opencode fallback model")
    check("online, fallback model not usable: a WARN row with the reason (like the preflight: it only warns)",
          row is not None and row.status == doctor.WARN and "opencode-go/x" in row.detail and fallback_seen[-1] == sys.executable,
          str(row))
    check("... and the apply model's own rows are unaffected", got["opencode sign-in"].status == doctor.OK)
    fallback_seen.clear()
    names(JOBO_OPENCODE_BIN=sys.executable)
    check("offline: the fallback is not probed", not fallback_seen and "opencode fallback model" not in names(JOBO_OPENCODE_BIN=sys.executable))
    problem_holder["fallback"] = None
    # the real probe function: what `opencode models` / `auth list` say about the fallback model
    out = {"auth": json.dumps([{"id": "openkodo", "connections": [{"type": "credential"}]}]),
           "models": f"{PBASE}\n{FBASE}\n"}

    def cli(binary, *args):
        if args[:1] == ("--standalone",):
            args = args[1:]
        return 0, out["auth"] if args[0] == "auth" else out["models"]

    with patch.object(od, "_cli", side_effect=cli), patch.dict(os.environ, {"JOBO_APPLY_MODEL": "", "JOBO_APPLY_FALLBACK_MODEL": ""}):
        got = doctor.read_opencode_fallback_problem("/x/opencode")
        check("real probe: the fallback provider has no sign-in -> the reason names it",
              got is not None and "opencode-go" in got, str(got))
        out["auth"] = json.dumps([{"id": "openkodo", "connections": [{"type": "credential"}]},
                                  {"id": "opencode", "connections": [{"type": "credential"}]}])
        check("real probe: signed in and listed -> no problem", doctor.read_opencode_fallback_problem("/x/opencode") is None)
        out["models"] = f"{PBASE}\n"
        got = doctor.read_opencode_fallback_problem("/x/opencode")
        check("real probe: not listed by `opencode models` -> the reason names the model and the FALLBACK setting",
              got is not None and FBASE in got and "JOBO_APPLY_FALLBACK_MODEL" in got and "fix JOBO_APPLY_MODEL" not in got, str(got))
        check("the primary model's own problem still names JOBO_APPLY_MODEL",
              "fix JOBO_APPLY_MODEL" in (od.model_problem("/x/opencode", "nope/none") or ""))
        with patch.dict(os.environ, {"JOBO_APPLY_FALLBACK_MODEL": PRIMARY}):
            check("real probe: fallback == primary -> nothing to check", doctor.read_opencode_fallback_problem("/x/opencode") is None)
    guess = home / ".opencode" / "bin"
    guess.mkdir(parents=True)
    (guess / "opencode").write_text("#!/bin/sh\n")
    check("~/.opencode/bin/opencode is found: OK", names()["opencode CLI"].status == doctor.OK)
    got = names(JOBO_APPLY_RUNNER="opencode")
    check("JOBO_APPLY_RUNNER=opencode is still fine", got["opencode CLI"].status == doctor.OK)
    got = names(JOBO_APPLY_RUNNER="hermes")
    row = got["opencode CLI"]
    check("JOBO_APPLY_RUNNER=hermes: MISSING, and the fix names the last Hermes commit",
          row.status == doctor.MISSING and "hermes" in row.detail and "df19a5c" in row.hint, f"{row.detail} / {row.hint}")
    check("no row is about Hermes any more", not any("hermes" in n.lower() for n in names()))


def test_surrogates_and_reports():
    print("\n[12] lone surrogates never crash a run or reach storage; plan and run-report know parked jobs")
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from db.models import Base, JobModel
    from module4 import persist, plan, run_report, sent_park
    from module4.outcome_taxonomy import classify_outcome

    engine = create_engine(f"sqlite:///{TMP / 'jobs_sur.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()

    def add(jid, status=None, score=4):
        session.add(JobModel(
            id=jid, company_name=f"Co{jid}", job_title="SWE", job_url=f"https://www.linkedin.com/jobs/view/{jid}/",
            applied=False, referred_json="[]", metadata_json="{}", module2_attempted=True,
            module2_enriched_at=datetime.now(), should_apply=True, module3_fit_score=score,
            module3_cover_pdf_path="x.pdf", module4_attempts=0,
            module4_last_status=status, module4_outcome=classify_outcome(applied=False, last_status=status)))
        session.commit()
        return session.get(JobModel, jid)

    def storable(outcome) -> bool:
        """What persist.record_failed_attempt + the audit/log writers need."""
        try:
            outcome.detail.encode("utf-8")
            json.dumps(outcome.fields_filled).encode("utf-8")
            persist.record_failed_attempt(session, add(900 + int(time.monotonic() * 1000) % 90000), outcome)
            return True
        except UnicodeError:
            return False

    lone = "\\ud800"  # a lone high surrogate, written the way a JSON stream carries it
    quota = fixture("quota")
    unblock()

    # 3: a lone surrogate in an event no longer crashes run_once; the job is parked after a click
    text_ev = '{"type":"text","part":{"text":"half an emoji ' + lone + ' here"}}'
    tool_ev = '{"type":"tool_use","part":{"tool":"jobo_click","state":{"input":{"ref":"e1\\udfff"},"output":"x ' + lone + '"}}}'
    spawner = Spawner({"lines": [text_ev, tool_ev] + quota, "state": acted(click=1)})
    out = run_job(spawner, job_id=88090)
    check("a lone surrogate in opencode events does not crash the run: the click is still parked, uncharged",
          out.may_have_been_sent and runner._is_infra_failure(out.detail), out.detail)
    check("... its detail is storable (record_failed_attempt does not raise)", storable(out))
    log = next((TMP / "events").glob("job88090_*.events.jsonl"))
    check("... and the event log is a readable UTF-8 file", "half an emoji" in log.read_text(encoding="utf-8"))
    unblock()
    spawner = Spawner({"lines": [text_ev]})
    out = run_job(spawner, job_id=88091)
    check("a no-verdict run whose last output holds a surrogate gives a storable detail",
          out.detail.startswith("agent produced no verdict") and storable(out), out.detail)
    odd = ['{"type":"text","part":["not","a","dict"]}', '{"type":"error","error":"just a string"}', "[1,2]"]
    out = run_job(Spawner({"lines": odd}), job_id=88092)
    check("events of an unknown shape are ignored, not fatal", out.status == "stuck" and "agent produced" in out.detail, out.detail)

    # 4: a surrogate written into the verdict file (by an older or hostile server) is sanitized by the driver
    bad = {"status": "stuck", "detail": "could not continue " + "\ud800" + " here", "fields_filled": {"k\udfff": "v\ud800"},
           "mailto": ""}
    lines = fixture("normal")
    out = run_job(Spawner({"lines": lines, "result": bad, "state": STATE_OK, "result_at": finish_index(lines)}), job_id=88093)
    check("a lone surrogate in the finish result becomes a replacement character; the outcome is storable",
          out.status == "stuck" and "could not continue" in out.detail and storable(out), out.detail)

    # 8: run-report files it as needing a person
    for detail in ("agent produced no verdict; quota reached after the agent had acted (click_button x1); upload timeout",
                   f"agent produced no verdict; model provider quota reached on {PRIMARY} after the agent had acted"):
        status = sent_park.status_for(detail)
        sig = run_report.signature_for(status, "Acme")
        check(f"run-report: {status[:50]}... -> signature parked:may_have_been_sent, bucket needs_g",
              sig == "parked:may_have_been_sent" and run_report.suggested_bucket(sig) == "needs_g",
              f"{sig} {run_report.suggested_bucket(sig)}")
    check("run-report: an ordinary no-verdict failure is unchanged (fixable)",
          run_report.suggested_bucket(run_report.signature_for("stuck: agent produced no verdict", "Acme")) == "fixable")

    # 5: `jobo apply --plan`
    session.query(JobModel).delete()
    session.commit()
    add(701, None, 5)
    add(702, sent_park.status_for("quota after click_button x1"), 4)
    rows = plan.build_plan(session)
    byid = {r.job_id: r for r in rows}
    check("plan (no --job-id): the parked job is listed, not hidden", set(byid) == {701, 702}, str(list(byid)))
    check("... as NOT QUEUED, with the reason", not byid[702].queued and "may already have been sent" in byid[702].verdict, byid[702].verdict)
    text = plan.render(rows)
    check("... the rendering names the stored detail", "may have been sent: may_have_been_sent: quota after click_button x1" in text, text)
    check("... and the other job is queued as before", byid[701].queued and byid[701].verdict == "apply" and "(1 queued" in text, text)
    rows = plan.build_plan(session, job_id=702)
    check("plan --job-id: the row says it is parked and runs only because it was named",
          rows[0].queued and rows[0].verdict.startswith("PARKED (may have been sent)"), rows[0].verdict)
    check("plan --force lists it the same way", any(r.job_id == 702 and r.verdict.startswith("PARKED") for r in plan.build_plan(session, force=True)))
    session.close()


# --- [15] vault isolation: the model's process gets no vault access --------------------------

SESSION_SENTINEL = "bwsess-SENTINEL-4c1f9e7a2b8d-do-not-leak=="
SECRET_ENV = {
    "BW_SESSION": SESSION_SENTINEL, "BW_PASSWORD": "master-sentinel-1", "BW_CLIENTID": "user.client-sentinel",
    "BW_CLIENTSECRET": "clientsecret-sentinel", "JOBO_ACCOUNT_PASSWORD": "legacy-sentinel-2",
    "JOBO_LINKEDIN_PASSWORD": "linkedin-sentinel-3", "JOBO_REVIEW_WEBHOOK_SECRET": "webhook-sentinel-4",
    "JOBO_FUTURE_API_TOKEN": "future-token-sentinel-5", "JOBO_SOMETHING_PASSWORD": "pw-sentinel-6",
    "JOBO_BW_SESSION_FILE": "/somewhere/bw_session",
    "OPENKODO_API_KEY": "openkodo-key-sentinel-7",
}
KEEP_ENV = {  # what opencode needs, or non-secret settings
    "ANTHROPIC_API_KEY": "provider-key-keep", "OPENAI_API_KEY": "provider-key-keep2", "OPENCODE_API_KEY": "oc-keep",
    "JOBO_BW_BIN": "/opt/bw", "JOBO_APPLY_MODEL": "m", "PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/"),
}


class SessionSpawner(Spawner):
    """A Spawner that also reads the tool server's session file at spawn time (the driver deletes it later)."""

    def __call__(self, cmd, env, cwd, stderr_path):
        cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        path = cfg["mcp"]["jobo"]["environment"].get(bitwarden.SESSION_FILE_ENV, "")
        info = {"path": path, "exists": False}
        if path and Path(path).exists():
            st, dst = os.stat(path), os.stat(Path(path).parent)
            info.update(exists=True, content=Path(path).read_text(), mode=st.st_mode & 0o777,
                        dir_mode=dst.st_mode & 0o777, dir=str(Path(path).parent))
        self.sessions = getattr(self, "sessions", []) + [info]
        return super().__call__(cmd, env, cwd, stderr_path)


def test_vault_isolation():
    print("\n[15] the model's process gets no vault access; the tool server gets the session as a 0600 file")
    check("STRIPPED_ENV names the vault variables, the OpenKodo key and the known secret variables",
          od.STRIPPED_ENV >= {"BW_SESSION", "BW_PASSWORD", "BW_CLIENTID", "BW_CLIENTSECRET", "JOBO_BW_SESSION_FILE",
                              "JOBO_ACCOUNT_PASSWORD", "JOBO_LINKEDIN_PASSWORD", "JOBO_REVIEW_WEBHOOK_SECRET",
                              "OPENKODO_API_KEY"}, str(od.STRIPPED_ENV))
    check("it strips no model-provider credential", not any(n.startswith(("ANTHROPIC_", "OPENAI_", "OPENCODE_"))
                                                            for n in od.STRIPPED_ENV))
    cfg = od.build_config(tool_env={"JOBO_TOOL_STATE": "/tmp/st.json"})
    with patch.dict(os.environ, {**SECRET_ENV, **KEEP_ENV}):
        env = od.process_environment(cfg, Path("/tmp/emptycfg"))
    for name, value in SECRET_ENV.items():
        check(f"opencode env has no {name}", name not in env and value not in env.values())
    check("provider credentials, PATH and non-secret settings are kept",
          all(env.get(k) == v for k, v in KEEP_ENV.items()), str({k: env.get(k) for k in KEEP_ENV}))
    check("the whole environment text has no sentinel", not any(v in json.dumps(env) for v in SECRET_ENV.values()))

    # tool_environment: a path only, plus the non-secret settings
    te = od.tool_environment(cdp_url="http://x:1", job_id=1, resume_path="", cover_path=None, result_path=Path("/r"),
                             state_path=Path("/s"), log_path=Path("/l"), guard_file="", source_url="", company="",
                             bw_session_file="/work/private/bw_session")
    check("tool environment carries JOBO_BW_SESSION_FILE (a path)", te.get("JOBO_BW_SESSION_FILE") == "/work/private/bw_session")
    with patch.dict(os.environ, {"JOBO_BW_BIN": "/opt/bw", "JOBO_BW_STANDARD_ITEM": "my item", "JOBO_BW_LOCK_FILE": "/tmp/l.lock",
                                 "JOBO_BW_TIMEOUT_SEC": "9", "BW_SESSION": SESSION_SENTINEL}):
        te2 = od.tool_environment(cdp_url="http://x:1", job_id=1, resume_path="", cover_path=None, result_path=Path("/r"),
                                  state_path=Path("/s"), log_path=Path("/l"), guard_file="", source_url="", company="")
    check("the non-secret Bitwarden settings are forwarded to the tool server",
          all(te2.get(k) == v for k, v in {"JOBO_BW_BIN": "/opt/bw", "JOBO_BW_STANDARD_ITEM": "my item",
                                           "JOBO_BW_LOCK_FILE": "/tmp/l.lock", "JOBO_BW_TIMEOUT_SEC": "9"}.items()), str(te2))
    check("... and no session key, with or without a file", SESSION_SENTINEL not in json.dumps(te2) and "BW_SESSION" not in te2)

    # JOBO_BW_FOLDER: the tool server's Client must work in the same folder as the driver's
    with patch.dict(os.environ, {"JOBO_BW_FOLDER": "custom-folder"}):
        te3 = od.tool_environment(cdp_url="http://x:1", job_id=1, resume_path="", cover_path=None, result_path=Path("/r"),
                                  state_path=Path("/s"), log_path=Path("/l"), guard_file="", source_url="", company="")
        driver_client = bitwarden.Client()
    check("JOBO_BW_FOLDER is forwarded to the tool server", te3.get("JOBO_BW_FOLDER") == "custom-folder", str(te3))
    check("a Client built from that tool environment uses the same folder as the driver's",
          bitwarden.Client(env=te3).folder == "custom-folder" == driver_client.folder)
    with patch.dict(os.environ, {"JOBO_BW_FOLDER": "   "}):
        te4 = od.tool_environment(cdp_url="http://x:1", job_id=1, resume_path="", cover_path=None, result_path=Path("/r"),
                                  state_path=Path("/s"), log_path=Path("/l"), guard_file="", source_url="", company="")
    check("a blank JOBO_BW_FOLDER is not forwarded (the default folder applies on both sides)",
          "JOBO_BW_FOLDER" not in te4 and bitwarden.Client(env=te4).folder == bitwarden.DEFAULT_FOLDER)
    every_setting = {getattr(bitwarden, n) for n in dir(bitwarden) if n.endswith("_ENV") and isinstance(getattr(bitwarden, n), str)}
    check("every setting bitwarden.py reads from the environment is forwarded (the session file has its own path)",
          every_setting - {bitwarden.SESSION_FILE_ENV} == set(od.BW_TOOL_SETTINGS), str(every_setting ^ set(od.BW_TOOL_SETTINGS)))

    # a job with BW_SESSION in our env
    lines = fixture("normal")
    run = {"lines": lines, "result": FINISH_OK, "state": STATE_OK, "result_at": finish_index(lines)}
    before = set(Path(tempfile.gettempdir()).glob("jobo-opencode-88100-*"))
    spawner = SessionSpawner(dict(run))
    with patch.dict(os.environ, {**SECRET_ENV, "JOBO_BW_SESSION_FILE": str(TMP / "no-such-session-file")}):
        out = run_job(spawner, job_id=88100)
    call, info = spawner.calls[0], spawner.sessions[0]
    check("the job still runs and submits", out.status == "submitted", str(out))
    blob = json.dumps({"cmd": call["cmd"], "env": call["env"]})
    check("the session key is not in opencode's argv, its env or OPENCODE_CONFIG_CONTENT",
          SESSION_SENTINEL not in blob and not any(v in blob for v in SECRET_ENV.values()), blob[:200])
    check("the config's tool environment holds a session FILE path, not the key",
          info["exists"] and info["path"].endswith("/private/bw_session"), str(info))
    check("the file holds the key; mode 0600 in a 0700 private dir", info.get("content") == SESSION_SENTINEL
          and info.get("mode") == 0o600 and info.get("dir_mode") == 0o700, str(info))
    check("the session file is deleted with the job's work dir",
          not Path(info["path"]).exists() and not Path(info["dir"]).exists())
    check("no job work dir is left behind", set(Path(tempfile.gettempdir()).glob("jobo-opencode-88100-*")) == before)
    leaked = [f for f in list((TMP / "events").glob("job88100_*")) + list((TMP / "state").rglob("*")) if f.is_file()
              and SESSION_SENTINEL in f.read_text(errors="replace")]
    check("the key is in no event log, tool log or state file the driver keeps", not leaked, str(leaked))
    check("the stripped env was what the spawn seam saw (no key under any name)",
          all(SESSION_SENTINEL not in str(v) for v in call["env"].values()))

    # a session that came from a session file is passed on as that path, never copied
    sess = TMP / "own_session"
    sess.write_text(SESSION_SENTINEL)
    os.chmod(sess, 0o600)
    spawner = SessionSpawner(dict(run))
    with patch.dict(os.environ, {"JOBO_BW_SESSION_FILE": str(sess)}):
        os.environ.pop("BW_SESSION", None)
        run_job(spawner, job_id=88101)
    info = spawner.sessions[0]
    check("a session file is handed on as the same path", info["path"] == str(sess), str(info))
    check("... and is left alone after the job", sess.exists() and sess.read_text() == SESSION_SENTINEL)
    check("... while the opencode process still has no JOBO_BW_SESSION_FILE",
          "JOBO_BW_SESSION_FILE" not in spawner.calls[0]["env"] and SESSION_SENTINEL not in json.dumps(spawner.calls[0]["env"]))

    # an unsafe session file never crashes the job: nothing is passed, the fixed reason is logged
    bad = TMP / "loose_session"
    bad.write_text(SESSION_SENTINEL)
    os.chmod(bad, 0o644)
    spawner = SessionSpawner(dict(run))
    warnings: list[str] = []
    with patch.dict(os.environ, {"JOBO_BW_SESSION_FILE": str(bad)}), \
            patch.object(od.logger, "warning", side_effect=lambda msg, *a: warnings.append(msg % a if a else msg)):
        os.environ.pop("BW_SESSION", None)
        out = run_job(spawner, job_id=88102)
    check("an unsafe session file does not stop the job", out.status == "submitted", str(out))
    check("... and nothing is handed to the tool server", spawner.sessions[0]["path"] == "" and not spawner.sessions[0]["exists"])
    check("... the log carries the fixed reason and no key",
          any(bitwarden.UNSAFE_SESSION in w for w in warnings) and not any(SESSION_SENTINEL in w for w in warnings), str(warnings))

    # no session at all: nothing passed
    spawner = SessionSpawner(dict(run))
    with patch.dict(os.environ, {"JOBO_BW_SESSION_FILE": str(TMP / "absent")}):
        os.environ.pop("BW_SESSION", None)
        run_job(spawner, job_id=88103)
    check("no session anywhere: no JOBO_BW_SESSION_FILE for the tool server", spawner.sessions[0]["path"] == "")

    # run_once itself removes the file it wrote (the work dir outlives one attempt: a retry reuses it)
    sp = SessionSpawner(dict(run))
    wd = TMP / "run_once_work"
    with patch.dict(os.environ, {"JOBO_OPENCODE_BIN": sys.executable, "BW_SESSION": SESSION_SENTINEL,
                                 "JOBO_BW_SESSION_FILE": str(TMP / "absent")}), patch.object(od, "spawn", sp):
        od.run_once(model=PRIMARY, prompt="x", cdp_url="http://127.0.0.1:1", job_id=88105, resume_path="", cover_path=None,
                    guard_file="", source_url="", company="", work_dir=wd, step_limit=5,
                    deadline=time.monotonic() + 5, tag="t")
    check("run_once wrote the session file for the spawn and deleted it when the attempt ended",
          sp.sessions[0].get("content") == SESSION_SENTINEL and not (wd / "private" / "bw_session").exists())
    check("... and left its private dir empty at 0700", (wd / "private").is_dir() and not any((wd / "private").iterdir())
          and (os.stat(wd / "private").st_mode & 0o777) == 0o700)

    # the file is also removed when the run raises
    spawner = SessionSpawner(dict(run))
    with patch.dict(os.environ, {"BW_SESSION": SESSION_SENTINEL, "JOBO_BW_SESSION_FILE": str(TMP / "absent")}), \
            patch.object(od, "outcome_from_report", side_effect=RuntimeError("boom")):
        try:
            run_job(spawner, job_id=88104)
        except RuntimeError:
            pass
    check("a crash after the run still removes the session file", not Path(spawner.sessions[0]["path"]).exists())


# --- [16] the Bitwarden blocker decides the outcome ---------------------------------------------

BLOCKER = {"reason": "Bitwarden is locked", "host": "careers.fabrikam.example"}


def test_bitwarden_blocker_outcome():
    print("\n[16] a bitwarden_blocker in the tool server's state makes the job a needs-you sign-in park")
    expect = "needs an account password: careers.fabrikam.example (Bitwarden is locked)"

    def outcome(result, state=None, **report):
        rep = od.RunReport(model=PRIMARY, result=result, state=state or {}, ended="finished", **report)
        return od.outcome_from_report(rep, base_budget=50, timeout_sec=600)

    model_says = {"status": "stuck", "detail": "refused: Bitwarden is locked", "fields_filled": {"Email": "a@example.test"}}
    out = outcome(model_says, dict(STATE_OK, bitwarden_blocker=BLOCKER))
    check("stuck with the fixed 'needs an account password: <host> (<reason>)' detail",
          out.status == "stuck" and out.detail.startswith(expect), out.detail)
    check("the model note is kept", f"[model: {PRIMARY}]" in out.detail, out.detail)
    check("fields_filled is kept", out.fields_filled == {"Email": "a@example.test"})
    need = needs_you.need_for_outcome(out.status, out.detail, "https://x.example/job")
    check("needs_you lists it as a sign-in need", need is not None and need.kind == needs_you.SIGNIN, str(need))
    check("the model's own words do not replace the fixed ones", "refused:" not in out.detail)

    for label, result in (("a made-up status", dict(model_says, status="all good", detail="done")),
                          ("stuck with a different reason", dict(model_says, detail="the form is broken")),
                          ("stuck, uppercase status", dict(model_says, status="STUCK"))):
        out = outcome(result, dict(STATE_OK, bitwarden_blocker=BLOCKER))
        check(f"model finish that is stuck ({label}): stuck, {expect[:30]}...",
              out.status == "stuck" and out.detail.startswith(expect), out.detail)

    # Review finding: a blocker left in the state must not rewrite a verdict that is not a failure.
    # (The tool server clears it when a later fill_password works, so it only ever means the LAST
    # password attempt failed; it explains a job that got nowhere, not one that has a clear verdict.)
    keep = {
        "submitted": dict(FINISH_OK),
        "closed": dict(model_says, status="closed", detail="posting closed"),
        "already_applied": dict(model_says, status="already_applied", detail="the portal says applied"),
        "blocked_employer": dict(model_says, status="blocked_employer", detail="goes to a blocked site"),
        "captcha_failed": dict(model_says, status="captcha_failed", detail="a captcha"),
        "captcha_wall": dict(model_says, status="captcha_wall", detail="hcaptcha on jobs.example.test"),
        "paused_site": dict(model_says, status="paused_site", detail="site paused"),
        "linkedin_signed_out": dict(model_says, status="linkedin_signed_out", detail="signed out"),
        "email_apply": dict(model_says, status="email_apply", detail="mail", mailto="mailto:a@example.test"),
    }
    for label, result in keep.items():
        plain = outcome(result, dict(STATE_OK))
        out = outcome(result, dict(STATE_OK, bitwarden_blocker=BLOCKER))
        check(f"a blocker does not rewrite a {label} verdict (same status and detail as without it)",
              out.status == plain.status and out.detail == plain.detail
              and "needs an account password" not in out.detail, f"{out.status}: {out.detail} / {plain.status}")
        check(f"... {label}: the verdict is the model's own", plain.status == label or label == "captcha_wall",
              plain.status)
    out = outcome(dict(keep["closed"]), dict(STATE_OK, bitwarden_blocker=BLOCKER))
    check("the reviewer's case: finish 'closed' with a blocker stays closed and is not a needs-you sign-in",
          out.status == "closed" and needs_you.need_for_outcome(out.status, out.detail, "https://x.example/job") is None,
          f"{out.status}: {out.detail}")

    out = outcome(dict(FINISH_OK), dict(STATE_OK, bitwarden_blocker=BLOCKER))
    check("a submitted job stays submitted (the application went through)", out.status == "submitted", str(out))
    out = outcome(None, dict(STATE_OK, bitwarden_blocker=BLOCKER))
    check("no finish at all with a blocker: still the needs-you outcome",
          out.status == "stuck" and out.detail.startswith(expect), out.detail)
    out = outcome(None, dict(STATE_OK, bitwarden_blocker=BLOCKER), error_type=od.QUOTA_ERROR)
    check("... also after a model error", out.status == "stuck" and out.detail.startswith(expect), out.detail)
    for ended in ("step_budget", "deadline"):
        rep = od.RunReport(model=PRIMARY, result=None, state=dict(STATE_OK, bitwarden_blocker=BLOCKER), ended=ended)
        out = od.outcome_from_report(rep, base_budget=50, timeout_sec=600)
        check(f"... and when the run ended by {ended} (already a stuck outcome)",
              out.status == "stuck" and out.detail.startswith(expect), out.detail)

    out = outcome(model_says, STATE_OK)
    check("without a blocker the model's own verdict stands", out.status == "stuck" and "refused: Bitwarden is locked" in out.detail
          and "needs an account password" not in out.detail, out.detail)
    for junk in ("locked", ["x"], None, 7, {}):
        out = outcome(model_says, dict(STATE_OK, bitwarden_blocker=junk))
        check(f"a malformed blocker ({junk!r}) is ignored or defaulted, never a crash",
              out.status == "stuck" and (junk == {} and "needs an account password" in out.detail
                                         or "needs an account password" not in out.detail), out.detail)
    out = outcome(model_says, dict(STATE_OK, bitwarden_blocker={"reason": "Bitwarden is locked"}))
    check("a blocker without a host still reads plainly", out.detail.startswith("needs an account password: this site (Bitwarden is locked)"), out.detail)
    out = outcome(model_says, dict(STATE_OK, bitwarden_blocker={"reason": f"locked {SENTINEL_PASSWORD}\nmore",
                                                                "host": f"h.example {SENTINEL_PASSWORD}"}))
    check("a password-shaped value in the blocker is scrubbed and the text is one line",
          SENTINEL_PASSWORD not in out.detail and "\n" not in out.detail, out.detail)
    out = outcome(model_says, dict(STATE_OK, bitwarden_blocker={"reason": "x" * 500, "host": "h" * 500}))
    check("a long blocker is cut", len(out.detail) < 400, str(len(out.detail)))

    # end to end through run_apply_agent: the state file the tool server writes
    lines = fixture("normal")
    spawner = Spawner({"lines": lines, "result": model_says, "state": dict(STATE_OK, bitwarden_blocker=BLOCKER),
                       "result_at": finish_index(lines)})
    out = run_job(spawner, job_id=88110)
    check("through run_apply_agent: stuck needs an account password (Bitwarden is locked)",
          out.status == "stuck" and out.detail.startswith(expect), out.detail)


def _old(path, age=2 * 3600):
    t = time.time() - age
    os.utime(path, (t, t), follow_symlinks=False)


def _fake_work_dir(root: Path, name: str, *, age: int) -> Path:
    wd = root / name
    (wd / "private").mkdir(parents=True)
    (wd / "private" / "bw_session").write_text(SESSION_SENTINEL)
    (wd / "cwd").mkdir()
    (wd / "run1.state.json").write_text("{}")
    if age:
        _old(wd / "private" / "bw_session", age)
        _old(wd / "private", age)
        _old(wd, age)
    return wd


def test_stale_private_dirs():
    print("\n[17] private session dirs of killed runs are removed at the start of the next job")
    root = TMP / "stale_root"
    root.mkdir()
    old = _fake_work_dir(root, "jobo-opencode-1-old", age=2 * 3600)
    fresh = _fake_work_dir(root, "jobo-opencode-2-fresh", age=0)
    old_dir_new_private = _fake_work_dir(root, "jobo-opencode-3-live", age=2 * 3600)
    os.utime(old_dir_new_private / "private")            # a run that wrote its key just now
    # a dir with fresh activity (a retry writes new files in it) but an old private dir is a live run too
    busy = _fake_work_dir(root, "jobo-opencode-7-busy", age=2 * 3600)
    os.utime(busy)
    not_ours = _fake_work_dir(root, "other-tool-old", age=2 * 3600)
    # a work dir whose `private` is a symlink to a directory outside the work root
    outside = TMP / "stale_outside_target"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep me")
    linked = root / "jobo-opencode-4-linked"
    linked.mkdir()
    os.symlink(outside, linked / "private")
    _old(linked, 2 * 3600)
    _old(linked / "private", 2 * 3600)
    # a symlinked WORK dir (the link target holds an old private dir)
    (TMP / "stale_link_target_root").mkdir()
    target_wd = _fake_work_dir(TMP / "stale_link_target_root", "real", age=2 * 3600)
    os.symlink(target_wd, root / "jobo-opencode-5-symlinked-workdir")
    # a symlink INSIDE private: the file it points at is not ours to delete
    inside = _fake_work_dir(root, "jobo-opencode-6-inner-link", age=0)
    (inside / "private" / "link").symlink_to(outside / "precious.txt")
    _old(inside / "private" / "link", 2 * 3600)
    _old(inside / "private", 2 * 3600)
    _old(inside, 2 * 3600)

    n = od.clean_stale_private_dirs(root)
    check("the old work dir's private dir (with the session file) is gone", not (old / "private").exists())
    check("... the rest of that work dir is left alone", (old / "cwd").is_dir() and (old / "run1.state.json").is_file())
    check("a fresh work dir keeps its session file", (fresh / "private" / "bw_session").read_text() == SESSION_SENTINEL)
    check("an old work dir whose private dir is fresh (a live run) is kept",
          (old_dir_new_private / "private" / "bw_session").exists())
    check("an old private dir in a work dir with fresh activity (a live retry) is kept", (busy / "private" / "bw_session").exists())
    check("a dir without the jobo-opencode- prefix is never touched", (not_ours / "private" / "bw_session").exists())
    check("a symlink named private is removed as a link, its target survives",
          not os.path.lexists(linked / "private") and (outside / "precious.txt").read_text() == "keep me")
    check("a symlinked work dir is not followed",
          (target_wd / "private" / "bw_session").exists() and os.path.islink(root / "jobo-opencode-5-symlinked-workdir"))
    check("a symlink inside private is not followed when private is removed",
          not (inside / "private").exists() and (outside / "precious.txt").read_text() == "keep me")
    check("the count is the private dirs removed (old, linked, inner-link)", n == 3, str(n))
    check("a second pass finds nothing more", od.clean_stale_private_dirs(root) == 0)
    check("a missing root is fine", od.clean_stale_private_dirs(root / "no-such-dir") == 0)
    check("the age limit is a parameter: with a huge one nothing is removed",
          od.clean_stale_private_dirs(root, max_age_sec=10 ** 9) == 0)

    # only work dirs of THIS user are touched (a shared /tmp holds other users' dirs)
    other_root = TMP / "stale_other_uid"
    other_root.mkdir()
    foreign = _fake_work_dir(other_root, "jobo-opencode-9-foreign", age=2 * 3600)
    with patch.object(od.os, "getuid", return_value=os.getuid() + 1):
        n_foreign = od.clean_stale_private_dirs(other_root)
    check("a stale work dir owned by another uid is NOT touched (its private dir and key file stay)",
          n_foreign == 0 and (foreign / "private" / "bw_session").read_text() == SESSION_SENTINEL, str(n_foreign))
    check("... the same stale dir, owned by us, is cleaned (control for the uid check)",
          od.clean_stale_private_dirs(other_root) == 1 and not (foreign / "private").exists())

    # the job start does it, in the temp dir the work dirs are made in
    left = _fake_work_dir(root, "jobo-opencode-88200-left-by-a-kill", age=3 * 3600)
    lines = fixture("normal")
    spawner = SessionSpawner({"lines": lines, "result": FINISH_OK, "state": STATE_OK, "result_at": finish_index(lines)})
    with patch.object(tempfile, "tempdir", str(root)), \
            patch.dict(os.environ, {"BW_SESSION": SESSION_SENTINEL, "JOBO_BW_SESSION_FILE": str(TMP / "absent")}):
        out = run_job(spawner, job_id=88201)
    check("a job start removes a killed run's session file and still runs", out.status == "submitted"
          and not (left / "private").exists() and (fresh / "private" / "bw_session").exists(), str(out))
    check("... and its own work dir is gone afterwards", not list(root.glob("jobo-opencode-88201-*")))


def test_harness_counts_these_suites():
    print("\n[13] scripts/run_isolated_regressions.py counts the summary line these suites print")
    import importlib.util

    spec = importlib.util.spec_from_file_location("jobo_isolated_harness", REPO / "scripts" / "run_isolated_regressions.py")
    harness = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(harness)
    line = summary_line()
    check("the real harness counter reads this suite's summary line as the number of checks",
          harness.check_count(f"  ok   something\n{line}\n") == PASS + FAIL and PASS + FAIL > 0, line)
    check("the old 'N passed, M failed' wording counted 0 (a failed suite) - the reason for the format",
          harness.check_count(f"{PASS} passed, {FAIL} failed") == 0)


# --- [14] real opencode against a fake provider (skipped without opencode) ------------------------


def test_fake_provider_events():
    print("\n[14] real opencode + a fake provider: the error events the driver relies on")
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
            self.wfile.write(json.dumps({"data": [{"id": m} for m in
                                                   ("quota", "go", "free", "ratelimit", "auth", "forbidden",
                                                    "payment", "server")]}).encode())

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
            model = body.get("model")
            if model == "quota":
                code, err = 429, {"error": {"message": "You exceeded your current quota: usage limit reached",
                                            "type": "insufficient_quota", "code": "insufficient_quota"}}
            elif model == "go":
                code, err = 429, {"type": "error", "status": 429, "code": "GoUsageLimitError",
                                  "message": "OpenCode Go usage limit reached (5-hour, resets in 39m).",
                                  "error": {"type": "GoUsageLimitError", "message": "usage limit reached"},
                                  "metadata": {"limitName": "5 hour"}}
            elif model == "free":
                code, err = 429, {"type": "error", "error": {"type": "FreeUsageLimitError", "message": "Free usage exceeded"}}
            elif model == "auth":
                code, err = 401, {"error": {"message": "invalid api key", "type": "authentication_error"}}
            elif model == "forbidden":
                code, err = 403, {"error": {"message": "forbidden", "type": "permission_error"}}
            elif model == "payment":
                code, err = 402, {"error": {"message": "payment required", "type": "insufficient_quota"}}
            elif model == "ratelimit_long":
                code, err = 429, {"error": {"message": "Rate limit reached, slow down", "type": "rate_limit_error"}}
            elif model == "concurrency":
                code, err = 429, {"error": {"message": "Concurrency limit reached for this API key",
                                            "type": "rate_limit_error", "code": "concurrency_limit"}}
            elif model == "server":
                code, err = 500, {"error": {"message": "server error", "type": "server_error"}}
            else:
                code, err = 429, {"error": {"message": "Rate limit reached, slow down", "type": "rate_limit_error"}}
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("retry-after", {"go": "2289", "free": "41", "ratelimit_long": "300",
                                             "concurrency": "1"}.get(model, "2"))
            self.end_headers()
            self.wfile.write(json.dumps(err).encode())

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    cfg_dir, cwd = TMP / "fake_cfg", TMP / "fake_cwd"
    cfg_dir.mkdir()
    cwd.mkdir()
    fake_models = {m: {"name": m, "tool_call": True,
                       "capabilities": {"tools": True, "input": ["text"], "output": ["text"],
                                        "reasoning": {"supported": True, "effort": ["high", "max"]}},
                       "variants": [{"id": "high", "settings": {"reasoningEffort": "high"}},
                                    {"id": "max", "settings": {"reasoningEffort": "max"}}]}
                   for m in ("quota", "go", "free", "ratelimit", "ratelimit_long", "concurrency", "auth",
                             "forbidden", "payment", "server")}
    cfg = {"$schema": "https://opencode.ai/config.json",
           "providers": {"fake": {
               "name": "Fake", "package": "@opencode/ai/providers/openai-compatible",
               "settings": {"baseURL": f"http://127.0.0.1:{srv.server_port}/v1", "apiKey": "x"},
               "models": fake_models}},
           "permission": {"*": "deny"}}
    env = od.process_environment(cfg, cfg_dir)
    try:
        cases = (("fake/quota", "provider.quota", 40, 2),
                 ("fake/go", "provider.go-limit", 40, 2289),
                 ("fake/free", "provider.free-limit", 40, 41),
                 ("fake/auth", "provider.auth", 40, None),
                 ("fake/forbidden", "provider.auth", 40, None),
                 ("fake/payment", "provider.quota", 40, None),
                 ("fake/server", "provider.internal", 20, 2),
                 ("fake/ratelimit_long", "provider.rate-limit", 20, 300))
        for model, want, wait, reset_in in cases:
            report = od.RunReport(model=model)
            try:
                p = subprocess.run(od.build_command(binary, model, "hi"), cwd=cwd, env=env, capture_output=True,
                                   text=True, timeout=wait)
                out = p.stdout
            except subprocess.TimeoutExpired as e:  # retry events loop forever: the driver's deadline ends them
                out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            for line in out.splitlines():
                if line.strip().startswith("{"):
                    od.apply_event(report, json.loads(line))
            check(f"real opencode: {model} arrives as {want}, unavailable (a limit for the driver)",
                  report.limit_hit and report.error_type == want, f"{report.error_type!r}")
            if reset_in is not None:
                left = (report.limit_until - datetime.now(timezone.utc)).total_seconds() if report.limit_until else -999
                check(f"... and its reset time ({reset_in}s from the retry-after header) is read",
                      reset_in - 60 < left <= reset_in + 1, f"{report.limit_until} {left:.0f}")
        # the short 429 (retry-after 2 s, or concurrency_limit): busy, not a usage limit
        report = od.RunReport(model="fake/ratelimit")
        try:
            p = subprocess.run(od.build_command(binary, "fake/ratelimit", "hi"), cwd=cwd, env=env,
                               capture_output=True, text=True, timeout=12)
            out = p.stdout
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        for line in out.splitlines():
            if line.strip().startswith("{"):
                od.apply_event(report, json.loads(line))
        check("real opencode: fake/ratelimit (short retry-after 2 s) arrives as rate_busy, not a usage limit",
              report.rate_busy and not report.limit_hit and report.rate_busy_retry_after == 2.0,
              f"busy={report.rate_busy} hit={report.limit_hit} after={report.rate_busy_retry_after}")
        report = od.RunReport(model="fake/concurrency")
        try:
            p = subprocess.run(od.build_command(binary, "fake/concurrency", "hi"), cwd=cwd, env=env,
                               capture_output=True, text=True, timeout=12)
            out = p.stdout
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        for line in out.splitlines():
            if line.strip().startswith("{"):
                od.apply_event(report, json.loads(line))
        check("real opencode: 429 code concurrency_limit (retry-after 1 s) arrives as rate_busy, not a usage limit",
              report.rate_busy and not report.limit_hit and report.rate_busy_retry_after == 1.0,
              f"busy={report.rate_busy} hit={report.limit_hit} after={report.rate_busy_retry_after}")
    finally:
        srv.shutdown()


def main() -> int:
    try:
        for fn in (test_config, test_real_prompts_have_no_password, test_normal_stream, test_no_finish_and_budget, test_budgets,
                   test_rate_limit_and_errors, test_quota_and_fallback, test_fallback_decision, test_captcha_verdict,
                   test_limit_halt_verdicts,
                   test_runner_switch, test_model_in_audit_record, test_preflight, test_resume_evidence_across_processes, test_sent_park, test_driver_hardening, test_doctor, test_surrogates_and_reports,
                   test_vault_isolation, test_bitwarden_blocker_outcome, test_stale_private_dirs, test_harness_counts_these_suites, test_fake_provider_events):
            fn()
    finally:
        agent_driver._JOB = agent_driver._JobContext()
        shutil.rmtree(TMP, ignore_errors=True)
        bw_test_support.cleanup()
    print("\n" + summary_line())
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
