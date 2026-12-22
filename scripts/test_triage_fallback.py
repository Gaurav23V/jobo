#!/usr/bin/env python3
"""Triage falls back to DeepSeek when the Sonnet subscription is out of usage.

jobo has no usage thresholds. Triage (module3) runs `claude -p` until it says the subscription
is out of usage, then answers through `opencode run` (opencode-go/deepseek-v4.1-flash) until the
limit's reset time, and stops early (jobs left unscored) only when BOTH are out.

No real model is ever called: `claude` and `opencode` are fake executables (JOBO_CLAUDE_BIN /
JOBO_OPENCODE_BIN) that print scripted answers and record how they were called. Run directly they
are real processes; under scripts/run_isolated_regressions.py (which refuses unknown subprocesses)
the same fake programs run in-process behind a patched subprocess.run (also: --inproc).

  1. claude_client: the subscription limit is detected (envelope / stderr / stdout / curly
     apostrophe / reset time), never retried, and never mistaken for text inside an answer
  2. opencode_triage: the DeepSeek call (command, isolation, events, limits, retries)
  3. llm.generate_structured: Sonnet -> block file -> DeepSeek, shared block both ways,
     ModelsOutOfUsage with no process started when both are blocked
  4. run_module3: module3_model written with the score, early stop, limit_skipped, health verdict
  5. triage_health, the module3_model / module4_model migration, claude_auth self-containment

Run: PYTHON_DOTENV_DISABLED=1 uv run python scripts/test_triage_fallback.py
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

# Before anything imports db.database: never the live data/jobs.db.
_ROOT = Path(tempfile.mkdtemp(prefix="jobo-triage-fallback-"))
os.environ["JOBO_DB_PATH"] = str(_ROOT / "unused-live-db.sqlite")

from sqlalchemy import create_engine, inspect, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from db.models import Base, JobModel  # noqa: E402
from module3 import claude_auth, claude_client, llm, opencode_triage, runner  # noqa: E402
from module3.runner import MODELS_OUT_EXIT, Module3Result  # noqa: E402
from module3.schema import FitDecisionOutput, MaterialsOutput  # noqa: E402
from policy import model_limits  # noqa: E402

results: list[tuple[str, bool, str]] = []
INPROC = bool(os.environ.get("JOBO_HOST_HOME")) or "--inproc" in sys.argv
SUB = model_limits.subscription_model()  # claude-agent/sonnet
FALLBACK = model_limits.DEFAULT_FALLBACK_MODEL  # opencode-go/deepseek-v4.1-flash
KOLKATA = "Asia/Kolkata"


def check(label: str, ok: bool, note: str = "") -> None:
    results.append((label, ok, note))
    print(f"  {'PASS' if ok else 'FAIL'}  {label:76s} {note}")


# --------------------------------------------------------------------------------------
# The fake `claude` / `opencode` programs
# --------------------------------------------------------------------------------------

FAKE_CLI = r'''
"""Scripted stand-in for `claude` and `opencode`. Rules in <kind>.rules.json are tried in
order; a rule with "if" matches when that text is in argv + stdin; "times" limits its uses."""
import fcntl
import json
import os
import sys
import time

DIR = os.path.dirname(os.path.abspath(__file__))
WATCH = ("OPENCODE_CONFIG_DIR", "OPENCODE_DISABLE_CLAUDE_CODE", "OPENCODE_DISABLE_PROJECT_CONFIG",
         "OPENCODE_CONFIG_CONTENT", "JOBO_TEST_API_TOKEN", "BW_SESSION")


def handle(kind, argv, stdin, cwd, env):
    text = "\n".join(argv) + "\n" + stdin
    record = {"argv": list(argv), "stdin": stdin, "cwd": str(cwd), "env": {k: env.get(k) for k in WATCH}}
    cfg = env.get("OPENCODE_CONFIG_DIR")
    record["config_dir_entries"] = sorted(os.listdir(cfg)) if cfg and os.path.isdir(cfg) else None
    record["cwd_entries"] = sorted(os.listdir(cwd)) if cwd and os.path.isdir(cwd) else None
    with open(os.path.join(DIR, kind + ".lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = os.path.join(DIR, kind + ".rules.json")
        rules = json.load(open(path))
        with open(os.path.join(DIR, kind + ".calls.jsonl"), "a") as fh:
            fh.write(json.dumps(record) + "\n")
        resp = {"rc": 1, "stdout": "", "stderr": "fake: no rule matched"}
        for rule in rules:
            if rule.get("if") and rule["if"] not in text:
                continue
            if rule.get("times") is not None:
                if rule["times"] <= 0:
                    continue
                rule["times"] -= 1
            resp = rule["resp"]
            break
        json.dump(rules, open(path, "w"))
    if resp.get("sleep"):
        time.sleep(resp["sleep"])
    out = resp.get("stdout", "")
    if "events" in resp:
        out = "".join(json.dumps(e) + "\n" for e in resp["events"])
    return resp.get("rc", 0), out, resp.get("stderr", "")


def run_as_process(kind):
    rc, out, err = handle(kind, sys.argv[1:], sys.stdin.read(), os.getcwd(), os.environ)
    sys.stdout.write(out)
    sys.stderr.write(err)
    sys.exit(rc)
'''

_fake: dict = {}


def setup_fakes(root: Path) -> None:
    fdir = root / "fakes"
    fdir.mkdir()
    (fdir / "fake_cli.py").write_text(FAKE_CLI, encoding="utf-8")
    for kind in ("claude", "opencode"):
        exe = fdir / kind
        exe.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(fdir)!r})\n"
                       f"import fake_cli\nfake_cli.run_as_process({kind!r})\n", encoding="utf-8")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        _fake[kind] = exe
    _fake["dir"] = fdir
    sys.path.insert(0, str(fdir))
    import fake_cli  # noqa: PLC0415

    _fake["mod"] = fake_cli


def script(kind: str, rules: list[dict]) -> None:
    """Set what the fake `kind` answers and forget its recorded calls."""
    (_fake["dir"] / f"{kind}.rules.json").write_text(json.dumps(rules), encoding="utf-8")
    (_fake["dir"] / f"{kind}.calls.jsonl").write_text("", encoding="utf-8")


def calls(kind: str) -> list[dict]:
    path = _fake["dir"] / f"{kind}.calls.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def inproc_run(argv, *, input=None, capture_output=None, text=None, timeout=None, cwd=None, env=None, **_kw):
    """subprocess.run for the fake programs only, executed in this process (isolated harness)."""
    exe = str(argv[0])
    for kind in ("claude", "opencode"):
        if exe == str(_fake[kind]):
            rc, out, err = _fake["mod"].handle(kind, [str(a) for a in argv[1:]], input or "", cwd or os.getcwd(),
                                               env if env is not None else os.environ)
            return subprocess.CompletedProcess(argv, rc, out, err)
    raise AssertionError(f"unexpected subprocess in an offline test: {argv!r}")


# --- scripted answers, shaped like the real ones -----------------------------------------

FIT = {"fit_score": 4, "reasoning": "good fit", "highlighted_project_names": []}
MATERIALS = {"resume_needs_update": False, "skills_section": "", "projects_section": "",
             "cover_letter": "Dear hiring team, I would like to apply."}
LIMIT_LINE = "You've hit your session limit · resets 3:20am (Asia/Kolkata)"


def claude_ok(obj: dict) -> dict:
    return {"rc": 0, "stdout": json.dumps({
        "type": "result", "subtype": "success", "is_error": False, "result": "", "structured_output": obj,
        "usage": {"input_tokens": 10, "output_tokens": 5}})}


def claude_envelope_error(text_: str, rc: int = 1) -> dict:
    return {"rc": rc, "stdout": json.dumps({"type": "result", "subtype": "success", "is_error": True,
                                            "result": text_, "usage": {"input_tokens": 0}})}


def oc_text(text_: str) -> dict:
    return {"rc": 0, "events": [
        {"type": "step_start", "part": {"type": "step-start"}},
        {"type": "text", "part": {"type": "text", "text": text_}},
        {"type": "step_finish", "part": {"type": "step-finish", "reason": "stop",
                                         "tokens": {"input": 10, "output": 5}}}]}


def oc_json(obj: dict) -> dict:
    return oc_text("```json\n" + json.dumps(obj, indent=2) + "\n```")


def oc_go_limit(retry_after: int = 2289) -> dict:
    body = json.dumps({"type": "error", "status": 429, "code": "GoUsageLimitError",
                       "message": "OpenCode Go usage limit reached (5-hour, resets in 39m). To keep going now, turn on Use balance",
                       "metadata": {"limitName": "5 hour"}, "headers": {"retry-after": str(retry_after)}})
    return {"rc": 1, "events": [
        {"type": "step_start", "part": {"type": "step-start"}},
        {"type": "error", "error": {"type": "provider.go-limit", "message": "OpenCode Go 5 hour usage limit reached. "
                                    "Switch to a free model, or turn on Extra Usage.", "response": {"body": body}}}]}


def oc_free_limit(ms: int = 40820) -> dict:
    return {"rc": 1, "events": [{"type": "error", "error": {
        "type": "provider.free-limit", "status": 429, "retryAfterMs": ms, "message": "Free usage limit reached"}}]}


# --- environment ---------------------------------------------------------------------------

ENV_KEYS = ("JOBO_CLAUDE_BIN", "JOBO_OPENCODE_BIN", "JOBO_OPENCODE_STATE_DIR", "JOBO_CLAUDE_MODEL",
            "JOBO_CLAUDE_FIT_MODEL", "JOBO_APPLY_MODEL", "JOBO_APPLY_FALLBACK_MODEL", "JOBO_MODEL_BLOCK_SEC",
            "JOBO_LLM_BACKEND", "JOBO_TEST_API_TOKEN", "BW_SESSION", "JOBO_OPENCODE_TRIAGE_TIMEOUT_SEC",
            "JOBO_OPENCODE_TRIAGE_WORKERS", "JOBO_BASE_RESUME_TEX", "JOBO_DEFAULT_RESUME_PDF",
            "JOBO_ARTIFACTS_DIR", "JOBO_TRIAGE_WORKERS", "JOBO_PROFILE_CONTEXT_PATH")
_saved_env: dict = {}
SLEEPS: list[float] = []
_state_counter = [0]


def fresh_state(root: Path) -> None:
    """A clean block file / event log / fake-call record, default models."""
    _state_counter[0] += 1
    for k in ("JOBO_CLAUDE_MODEL", "JOBO_CLAUDE_FIT_MODEL", "JOBO_APPLY_MODEL", "JOBO_APPLY_FALLBACK_MODEL",
              "JOBO_MODEL_BLOCK_SEC", "JOBO_LLM_BACKEND", "JOBO_OPENCODE_TRIAGE_TIMEOUT_SEC",
              "JOBO_OPENCODE_TRIAGE_WORKERS"):
        os.environ.pop(k, None)
    state = root / f"state{_state_counter[0]}"
    state.mkdir()
    os.environ["JOBO_OPENCODE_STATE_DIR"] = str(state)
    os.environ["JOBO_CLAUDE_BIN"] = str(_fake["claude"])
    os.environ["JOBO_OPENCODE_BIN"] = str(_fake["opencode"])
    os.environ["JOBO_TEST_API_TOKEN"] = "s3cret-must-not-reach-opencode"
    os.environ["BW_SESSION"] = "vault-session-must-not-reach-opencode"
    SLEEPS.clear()
    script("claude", [])
    script("opencode", [])


def install_patches() -> None:
    _saved_env.update({k: os.environ.get(k) for k in ENV_KEYS})
    fake_time = SimpleNamespace(sleep=lambda s: SLEEPS.append(s), monotonic=time.monotonic, time=time.time)
    claude_client.time = fake_time
    opencode_triage.time = fake_time
    if INPROC:
        ns = SimpleNamespace(run=inproc_run, TimeoutExpired=subprocess.TimeoutExpired)
        claude_client.subprocess = ns
        opencode_triage.subprocess = ns


def restore_patches() -> None:
    claude_client.time = time
    opencode_triage.time = time
    claude_client.subprocess = subprocess
    opencode_triage.subprocess = subprocess
    for k, v in _saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def run_claude(model_cls=FitDecisionOutput):
    return claude_client.generate_structured(system_instruction="SYS", user_text="USER", response_model=model_cls)


def raised(fn):
    try:
        return fn(), None
    except BaseException as e:  # noqa: BLE001
        return None, e


def near(when: datetime | None, expected: datetime, secs: float = 5) -> bool:
    return when is not None and abs((when - expected).total_seconds()) <= secs


# --------------------------------------------------------------------------------------
# 1. claude_client
# --------------------------------------------------------------------------------------


def section_claude(root: Path) -> None:
    print("1. claude_client: the subscription limit")
    fresh_state(root)
    from zoneinfo import ZoneInfo

    # (a) envelope, is_error true, exit 1
    script("claude", [{"resp": claude_envelope_error(LIMIT_LINE)}])
    _, err = raised(run_claude)
    check("envelope result + is_error + exit 1 -> ClaudeLimitError", isinstance(err, claude_client.ClaudeLimitError), repr(err)[:70])
    check("not retried: one call, no sleep", len(calls("claude")) == 1 and not SLEEPS, f"{len(calls('claude'))} calls")
    until = getattr(err, "until", None)
    now = datetime.now(timezone.utc)
    local = until.astimezone(ZoneInfo(KOLKATA)) if until else None
    check("'resets 3:20am (Asia/Kolkata)' is parsed into `until`",
          local is not None and local.strftime("%H:%M") == "03:20" and now < until <= now + timedelta(hours=24, minutes=1),
          str(local))
    check("message is claude's own line", "hit your session limit" in getattr(err, "message", ""))

    # (b) stderr only, empty stdout
    script("claude", [{"resp": {"rc": 1, "stdout": "", "stderr": "Error: You've hit your weekly limit · resets Dec 24, 5pm\n"}}])
    _, err = raised(run_claude)
    check("stderr-only, empty stdout -> ClaudeLimitError, one call",
          isinstance(err, claude_client.ClaudeLimitError) and len(calls("claude")) == 1, repr(err)[:60])
    check("'resets Dec 24, 5pm' parsed", getattr(err, "until", None) is not None and err.until > datetime.now(timezone.utc))

    # (c) plain text on stdout, exit 0 and exit 1, with the epoch form
    epoch = int((datetime.now(timezone.utc) + timedelta(hours=2)).timestamp())
    for rc in (0, 1):
        script("claude", [{"resp": {"rc": rc, "stdout": f"Claude AI usage limit reached|{epoch}\n"}}])
        _, err = raised(run_claude)
        check(f"plain text on stdout (exit {rc}) -> limit, epoch reset read",
              isinstance(err, claude_client.ClaudeLimitError) and len(calls("claude")) == 1
              and err.until is not None and abs(err.until.timestamp() - epoch) < 2, repr(err)[:60])

    # (d) curly apostrophe, exit 0, error envelope
    script("claude", [{"resp": claude_envelope_error("You\u2019ve hit your weekly limit", rc=0)}])
    _, err = raised(run_claude)
    check("curly apostrophe, exit 0 -> limit; no reset time -> until None",
          isinstance(err, claude_client.ClaudeLimitError) and err.until is None, repr(err)[:60])

    # (e) not is_error, no structured output, short result
    script("claude", [{"resp": {"rc": 0, "stdout": json.dumps({"is_error": False, "subtype": "success",
                                                               "result": "You've hit your limit · resets 5pm"})}}])
    _, err = raised(run_claude)
    check("short non-error envelope without structured output that says it -> limit",
          isinstance(err, claude_client.ClaudeLimitError) and len(calls("claude")) == 1)

    # (f) not a limit: answers that merely mention the words
    mention = {"fit_score": 2, "reasoning": "The posting says: usage limit reached after 10 requests; "
                                            "you've hit your usage limit and we are out of usage.",
               "highlighted_project_names": []}
    script("claude", [{"resp": claude_ok(mention)}])
    out, err = raised(run_claude)
    check("structured output that mentions 'usage limit' is a normal answer",
          err is None and isinstance(out, FitDecisionOutput) and out.fit_score == 2 and len(calls("claude")) == 1, repr(err)[:60])
    script("claude", [{"resp": {"rc": 0, "stdout": json.dumps({"is_error": False, "subtype": "success",
                                                               "result": json.dumps(mention)})}}])
    out, err = raised(run_claude)
    check("same words in the JSON text `result` (no structured_output) -> parsed, not a limit",
          err is None and isinstance(out, FitDecisionOutput), repr(err)[:60])
    script("claude", [{"resp": {"rc": 1, "stdout": json.dumps(mention), "stderr": ""}}])
    out, err = raised(run_claude)
    check("exit 1 with a valid answer on stdout that mentions it -> still not a limit",
          not isinstance(err, claude_client.ClaudeLimitError), repr(err)[:60])
    long_text = "I could not produce JSON. " * 30 + "the job says usage limit reached, you've hit your limit"
    script("claude", [{"resp": {"rc": 0, "stdout": json.dumps({"is_error": False, "subtype": "success", "result": long_text})}}])
    _, err = raised(run_claude)
    check("a long rambling unparseable answer quoting the words is a plain failure, retried 3x",
          isinstance(err, RuntimeError) and not isinstance(err, claude_client.ClaudeLimitError)
          and len(calls("claude")) == claude_client.MAX_ATTEMPTS, f"{len(calls('claude'))} calls")

    # (g) other failures and auth keep their behaviour
    script("claude", [{"resp": claude_envelope_error("API Error: 529 Overloaded")}])
    _, err = raised(run_claude)
    check("an outage is still a RuntimeError retried 3x (not a limit)",
          type(err) is RuntimeError and len(calls("claude")) == 3, f"{len(calls('claude'))} calls")
    script("claude", [{"resp": claude_envelope_error("Failed to authenticate: OAuth session expired and could not be refreshed")}])
    _, err = raised(run_claude)
    check("auth failure -> ClaudeAuthError, one call", isinstance(err, claude_auth.ClaudeAuthError) and len(calls("claude")) == 1)
    script("claude", [{"resp": {"rc": 1, "stdout": "", "stderr": "Invalid API key · Please run /login"}}])
    _, err = raised(run_claude)
    check("auth failure on stderr -> ClaudeAuthError", isinstance(err, claude_auth.ClaudeAuthError))
    script("claude", [{"resp": claude_ok(FIT)}])
    out, err = raised(run_claude)
    check("a normal answer is returned", err is None and out.fit_score == 4)
    check("the fake claude got the lean command", "--tools" in calls("claude")[0]["argv"] and "-p" in calls("claude")[0]["argv"])


# --------------------------------------------------------------------------------------
# 2. opencode_triage
# --------------------------------------------------------------------------------------


def run_oc(model_cls=FitDecisionOutput, **kw):
    return opencode_triage.generate_structured(system_instruction="SYS PROMPT", user_text="USER TEXT",
                                               response_model=model_cls, **kw)


def section_opencode(root: Path) -> None:
    print("\n2. opencode_triage: the DeepSeek call")
    fresh_state(root)
    script("opencode", [{"resp": oc_json(FIT)}])
    out, err = raised(run_oc)
    rec = (calls("opencode") or [{}])[0]
    argv = rec.get("argv", [])
    check("fenced JSON in the last text event -> validated FitDecisionOutput",
          err is None and isinstance(out, FitDecisionOutput) and out.fit_score == 4 and out.reasoning == "good fit", repr(err)[:70])
    check("command: run --standalone --format json -m <fallback model>",
          argv[:2] == ["run", "--standalone"] and "--format" in argv and argv[argv.index("--format") + 1] == "json"
          and argv[argv.index("-m") + 1] == FALLBACK, " ".join(argv))
    check("a fixed --title, so opencode makes no second request with the job text to write one",
          "--title" in argv and argv[argv.index("--title") + 1] == "jobo triage", " ".join(argv))
    check("prompt goes on stdin (system text, user text, schema, JSON-only instruction); none in argv",
          all(x in rec.get("stdin", "") for x in ("SYS PROMPT", "USER TEXT", "fit_score", "ONLY a single JSON object"))
          and "USER TEXT" not in " ".join(argv))
    env = rec.get("env", {})
    check("isolated config: OPENCODE_DISABLE_CLAUDE_CODE / PROJECT_CONFIG set, empty config dir",
          env.get("OPENCODE_DISABLE_CLAUDE_CODE") == "1" and env.get("OPENCODE_DISABLE_PROJECT_CONFIG") == "1"
          and rec.get("config_dir_entries") == [], str(rec.get("config_dir_entries")))
    cfg = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
    check("permission {'*': 'deny'} (the model has no tools)", cfg.get("permission") == {"*": "deny"}, str(cfg)[:60])
    check("cwd is an empty temp dir outside the repo",
          rec.get("cwd_entries") == [] and not str(rec.get("cwd", "")).startswith(str(REPO)), str(rec.get("cwd")))
    check("secrets are scrubbed from its environment (JOBO_*_TOKEN, BW_SESSION)",
          env.get("JOBO_TEST_API_TOKEN") is None and env.get("BW_SESSION") is None)
    check("its temp dirs are gone afterwards", not Path(rec.get("cwd", "/x")).exists())

    # last non-empty text event wins
    two = {"rc": 0, "events": [
        {"type": "step_start"},
        {"type": "text", "part": {"text": "Let me think about this."}},
        {"type": "text", "part": {"text": ""}},
        {"type": "text", "part": {"text": json.dumps({**FIT, "fit_score": 1})}},
        {"type": "step_finish", "part": {"reason": "stop"}}]}
    script("opencode", [{"resp": two}])
    out, err = raised(run_oc)
    check("the LAST non-empty text event is the answer", err is None and out.fit_score == 1, repr(err)[:60])

    # prose around the JSON
    script("opencode", [{"resp": oc_text("Here is the result:\n" + json.dumps(FIT) + "\nHope that helps!")}])
    out, err = raised(run_oc)
    check("JSON inside prose is extracted", err is None and out.fit_score == 4, repr(err)[:60])

    # invalid first, then valid -> retry
    script("opencode", [{"times": 1, "resp": oc_text("I think it is a good fit")}, {"resp": oc_json(FIT)}])
    SLEEPS.clear()
    out, err = raised(run_oc)
    check("invalid output first, valid second -> 2 calls, result returned",
          err is None and out.fit_score == 4 and len(calls("opencode")) == 2, f"{len(calls('opencode'))} calls {repr(err)[:50]}")
    check("short, patchable sleep between tries", SLEEPS and max(SLEEPS) <= 10, str(SLEEPS))
    script("opencode", [{"times": 1, "resp": oc_json({"fit_score": 99, "reasoning": "x"})}, {"resp": oc_json(FIT)}])
    out, err = raised(run_oc)
    check("schema-invalid JSON (fit_score 99) -> retried", err is None and len(calls("opencode")) == 2)
    script("opencode", [{"resp": oc_text("no json, ever")}])
    _, err = raised(run_oc)
    check("always invalid -> RuntimeError after 3 attempts",
          type(err) is RuntimeError and len(calls("opencode")) == opencode_triage.MAX_ATTEMPTS and "3 attempts" in str(err), str(err)[:70])
    script("opencode", [{"resp": {"rc": 0, "events": []}}])
    _, err = raised(run_oc)
    check("empty output -> retried then RuntimeError", type(err) is RuntimeError and len(calls("opencode")) == 3)
    script("opencode", [{"resp": {"rc": 1, "events": [{"type": "error", "error": {"type": "provider.auth", "message": "bad key"}}]}}])
    _, err = raised(run_oc)
    check("a non-limit error event -> RuntimeError (retried), not a limit",
          type(err) is RuntimeError and len(calls("opencode")) == 3 and "provider.auth" in str(err), str(err)[:60])

    # limits
    for label, resp, secs in (("provider.go-limit (retry-after in the body string)", oc_go_limit(2289), 2289),
                              ("provider.free-limit (retryAfterMs)", oc_free_limit(40820), 40.82)):
        script("opencode", [{"resp": resp}])
        before = datetime.now(timezone.utc)
        _, err = raised(run_oc)
        until = getattr(err, "until", None)
        check(f"{label}: DeepSeekLimitError, one call, reset read",
              isinstance(err, opencode_triage.DeepSeekLimitError) and len(calls("opencode")) == 1
              and near(until, before + timedelta(seconds=secs), 6), f"{repr(err)[:40]} until={until}")
    quota = {"rc": 1, "events": [{"type": "error", "error": {"type": "provider.quota", "status": 429, "retryAfterMs": 2000,
                                                              "message": "quota"}}]}
    script("opencode", [{"resp": quota}])
    _, err = raised(run_oc)
    check("provider.quota is a limit too", isinstance(err, opencode_triage.DeepSeekLimitError) and len(calls("opencode")) == 1)
    script("opencode", [{"resp": {"rc": 1, "stdout": "", "stderr": "\n> build · deepseek-v4.1-flash\nError: OpenCode Go 5 hour usage limit reached. "
                                                                    "Switch to a free model (resets in 39m)\n"}}])
    _, err = raised(run_oc)
    check("limit notice on stderr with no events -> limit, 'resets in 39m' read",
          isinstance(err, opencode_triage.DeepSeekLimitError) and err.until is not None, repr(err)[:60])
    go_no_header = oc_go_limit()
    go_no_header["events"][1]["error"]["response"] = {"body": "not json"}
    script("opencode", [{"resp": go_no_header}])
    _, err = raised(run_oc)
    check("limit with no readable reset -> until None (the cool-down applies)",
          isinstance(err, opencode_triage.DeepSeekLimitError) and err.until is None)

    # missing binary
    os.environ["JOBO_OPENCODE_BIN"] = str(root / "no-such-opencode")
    n = len(calls("opencode"))
    _, err = raised(run_oc)
    check("no opencode binary -> DeepSeekUnavailable, nothing started",
          isinstance(err, opencode_triage.DeepSeekUnavailable) and len(calls("opencode")) == n, repr(err)[:70])
    os.environ["JOBO_OPENCODE_BIN"] = str(_fake["opencode"])

    # the model id follows JOBO_APPLY_FALLBACK_MODEL
    os.environ["JOBO_APPLY_FALLBACK_MODEL"] = "opencode-go/some-other-model"
    script("opencode", [{"resp": oc_json(FIT)}])
    raised(lambda: run_oc(model=None))
    argv = calls("opencode")[0]["argv"]
    check("JOBO_APPLY_FALLBACK_MODEL picks the model id", argv[argv.index("-m") + 1] == "opencode-go/some-other-model")


# --------------------------------------------------------------------------------------
# 3. llm.generate_structured: the switch
# --------------------------------------------------------------------------------------


def block_file_until(model: str) -> datetime | None:
    return model_limits.blocked_until(model)


def section_switch(root: Path) -> None:
    print("\n3. llm: Sonnet -> block file -> DeepSeek -> both out")
    from zoneinfo import ZoneInfo

    def call(model_cls=FitDecisionOutput, model=None):
        return llm.structured_call(system_instruction="SYS", user_text="USER", response_model=model_cls, model=model)

    # healthy Sonnet
    fresh_state(root)
    script("claude", [{"resp": claude_ok(FIT)}])
    script("opencode", [{"resp": oc_json(FIT)}])
    res, err = raised(call)
    check("Sonnet answers: recorded as claude/sonnet, DeepSeek untouched",
          err is None and res.model == "claude/sonnet" and not calls("opencode") and res.value.fit_score == 4, repr(err)[:60])
    res, _ = raised(lambda: call(model="haiku"))
    check("a fit-model override is recorded as claude/<that model>", res.model == "claude/haiku")
    os.environ["JOBO_CLAUDE_MODEL"] = "opus"
    res, _ = raised(call)
    check("JOBO_CLAUDE_MODEL is what gets recorded", res.model == "claude/opus")
    check("nothing blocked", not block_file_until(SUB) and not block_file_until(FALLBACK))

    # limit -> block + DeepSeek
    fresh_state(root)
    script("claude", [{"resp": claude_envelope_error(LIMIT_LINE)}])
    script("opencode", [{"resp": oc_json(FIT)}])
    res, err = raised(call)
    until = block_file_until(SUB)
    local = until.astimezone(ZoneInfo(KOLKATA)) if until else None
    check("claude limit: same call answered by DeepSeek, recorded as opencode-go/deepseek-v4.1-flash",
          err is None and res.model == FALLBACK and res.value.fit_score == 4, repr(err)[:60])
    check("claude called once (limit not retried), DeepSeek once", len(calls("claude")) == 1 and len(calls("opencode")) == 1)
    check("subscription key blocked in the shared file until the parsed reset (03:20 Asia/Kolkata)",
          local is not None and local.strftime("%H:%M") == "03:20", str(local))
    events = model_limits.read_events()
    check("limit event logged for stage triage on the subscription key",
          any(e["kind"] == "limit" and e["model"] == SUB and e["stage"] == "triage" for e in events))
    check("the fallback is not blocked", not block_file_until(FALLBACK))
    res, err = raised(call)
    check("next call: claude not called at all (blocked), DeepSeek answers",
          err is None and res.model == FALLBACK and len(calls("claude")) == 1 and len(calls("opencode")) == 2)
    check("generate_structured (module5's entry) returns the plain instance and last_model() says who",
          isinstance(llm.generate_structured(system_instruction="S", user_text="U", response_model=FitDecisionOutput), FitDecisionOutput)
          and llm.last_model() == FALLBACK)

    # unparseable reset -> cool-down
    fresh_state(root)
    script("claude", [{"resp": claude_envelope_error("You've hit your usage limit")}])
    script("opencode", [{"resp": oc_json(FIT)}])
    before = datetime.now(timezone.utc)
    raised(call)
    until = block_file_until(SUB)
    check("no reset time in the message -> the 3600 s cool-down", near(until, before + timedelta(seconds=3600), 10), str(until))

    # pre-blocked subscription (e.g. by the apply stage)
    fresh_state(root)
    model_limits.block_model(SUB, "apply stage hit the limit", seconds=1800)
    script("claude", [{"resp": claude_ok(FIT)}])
    script("opencode", [{"resp": oc_json(FIT)}])
    res, err = raised(call)
    check("subscription blocked by the apply stage -> claude never called, DeepSeek answers",
          err is None and res.model == FALLBACK and not calls("claude") and len(calls("opencode")) == 1, repr(err)[:60])

    # DeepSeek limit after a claude limit
    fresh_state(root)
    script("claude", [{"resp": claude_envelope_error(LIMIT_LINE)}])
    script("opencode", [{"resp": oc_go_limit(2289)}])
    before = datetime.now(timezone.utc)
    _, err = raised(call)
    until = block_file_until(FALLBACK)
    check("DeepSeek limit too -> ModelsOutOfUsage naming both",
          isinstance(err, llm.ModelsOutOfUsage) and "Both models are out of usage" in str(err)
          and "Sonnet until" in str(err) and "DeepSeek until" in str(err), str(err)[:100])
    check("fallback key blocked until its retry-after", near(until, before + timedelta(seconds=2289), 10), str(until))
    check("both keys in the block file", bool(block_file_until(SUB)) and bool(block_file_until(FALLBACK)))
    check("fallback limit logged", any(e["kind"] == "limit" and e["model"] == FALLBACK for e in model_limits.read_events()))

    # both already blocked: nothing is started
    n_c, n_o = len(calls("claude")), len(calls("opencode"))
    boom = {"n": 0}

    def forbidden(*a, **k):
        boom["n"] += 1
        raise AssertionError("a process was started although both models are blocked")

    saved = (claude_client.subprocess, opencode_triage.subprocess)
    claude_client.subprocess = opencode_triage.subprocess = SimpleNamespace(run=forbidden, TimeoutExpired=subprocess.TimeoutExpired)
    try:
        _, err = raised(call)
    finally:
        claude_client.subprocess, opencode_triage.subprocess = saved
    check("both blocked: ModelsOutOfUsage at once, subprocess.run never called",
          isinstance(err, llm.ModelsOutOfUsage) and boom["n"] == 0 and len(calls("claude")) == n_c and len(calls("opencode")) == n_o,
          str(err)[:60])

    # fallback blocked, claude fine -> claude answers; then claude limit -> out, no DeepSeek call
    fresh_state(root)
    model_limits.block_model(FALLBACK, "test", seconds=1800)
    script("claude", [{"times": 1, "resp": claude_ok(FIT)}, {"resp": claude_envelope_error(LIMIT_LINE)}])
    script("opencode", [{"resp": oc_json(FIT)}])
    res, err = raised(call)
    check("only DeepSeek blocked: Sonnet still answers", err is None and res.model == "claude/sonnet")
    _, err = raised(call)
    check("then Sonnet hits its limit with DeepSeek blocked: ModelsOutOfUsage, DeepSeek never called",
          isinstance(err, llm.ModelsOutOfUsage) and not calls("opencode") and bool(block_file_until(SUB)), str(err)[:60])

    # no opencode binary while Sonnet is out
    fresh_state(root)
    os.environ["JOBO_OPENCODE_BIN"] = str(root / "no-such-opencode")
    script("claude", [{"resp": claude_envelope_error(LIMIT_LINE)}])
    _, err = raised(call)
    check("Sonnet out and no opencode binary -> ModelsOutOfUsage that says so",
          isinstance(err, llm.ModelsOutOfUsage) and "opencode binary was not found" in str(err), str(err)[:90])
    os.environ["JOBO_OPENCODE_BIN"] = str(_fake["opencode"])

    # fallback configured as the subscription itself: no usable fallback
    fresh_state(root)
    os.environ["JOBO_APPLY_FALLBACK_MODEL"] = SUB
    script("claude", [{"resp": claude_envelope_error(LIMIT_LINE)}])
    _, err = raised(call)
    check("fallback == subscription model: no usable fallback -> ModelsOutOfUsage, no DeepSeek call",
          isinstance(err, llm.ModelsOutOfUsage) and not calls("opencode"))

    # other failures never switch models
    fresh_state(root)
    script("claude", [{"resp": claude_envelope_error("API Error: 529 Overloaded")}])
    script("opencode", [{"resp": oc_json(FIT)}])
    _, err = raised(call)
    check("a plain claude failure is a failure: no fallback call, nothing blocked",
          type(err) is RuntimeError and not calls("opencode") and not block_file_until(SUB), repr(err)[:60])

    # an answer quoting the words does not switch either
    fresh_state(root)
    script("claude", [{"resp": claude_ok({"fit_score": 1, "reasoning": "Job text: 'usage limit reached' and 'you've hit your limit'",
                                          "highlighted_project_names": []})}])
    script("opencode", [{"resp": oc_json(FIT)}])
    res, err = raised(call)
    check("'usage limit' inside the structured answer: Sonnet's answer, no fallback, no block",
          err is None and res.model == "claude/sonnet" and not calls("opencode") and not block_file_until(SUB))

    # Sonnet comes back after the reset
    fresh_state(root)
    past = datetime.now(timezone.utc) - timedelta(seconds=5)
    path = Path(os.environ["JOBO_OPENCODE_STATE_DIR"]) / model_limits.BLOCKED_FILE
    path.write_text(json.dumps({"models": {SUB: {"until": past.isoformat(), "reason": "old"}}}))
    script("claude", [{"resp": claude_ok(FIT)}])
    res, _ = raised(call)
    check("an expired block no longer counts: Sonnet is used again", res is not None and res.model == "claude/sonnet")

    # thread safety of the shared file: many workers hit the limit at once
    fresh_state(root)
    script("claude", [{"resp": claude_envelope_error(LIMIT_LINE)}])
    script("opencode", [{"resp": oc_json(FIT)}])
    outs: list = []

    def worker():
        outs.append(raised(call))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    check("8 concurrent calls hitting the limit: all answered by DeepSeek, block file intact",
          all(e is None and r.model == FALLBACK for r, e in outs) and bool(block_file_until(SUB)),
          str([repr(e)[:40] for _, e in outs if e]))


# --------------------------------------------------------------------------------------
# 4. run_module3
# --------------------------------------------------------------------------------------


class FakePdf:
    @staticmethod
    def compile_latex_to_pdf(tex_content, out_dir, stem="resume"):
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{stem}.tex").write_text(tex_content, encoding="utf-8")
        p = out_dir / f"{stem}.pdf"
        p.write_bytes(b"%PDF-fake")
        return p

    @staticmethod
    def count_pdf_pages(pdf_path):
        return 1

    @staticmethod
    def cover_to_pdf(text_, out_pdf):
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        out_pdf.write_bytes(b"%PDF-fake")
        return out_pdf


def make_session(root: Path, name: str):
    engine = create_engine(f"sqlite:///{root / name}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def add_jobs(session, ids) -> None:
    for jid in ids:
        session.add(JobModel(
            id=jid, company_name=f"Co{jid}", job_title=f"Backend Engineer {jid}",
            job_url=f"https://www.linkedin.com/jobs/view/{jid}/", applied=False, referred_json="[]",
            metadata_json=json.dumps({"stack": ["Python"]}), module2_attempted=True,
            module2_enriched_at=datetime.now(), module4_attempts=0))
    session.commit()


def run_stage(session, root: Path, *, workers: int = 1, min_score: int | None = 99):
    saved = (runner.preflight.check_job_open, runner.pdf)
    art = root / f"art{_state_counter[0]}"
    art.mkdir(exist_ok=True)
    os.environ.update(JOBO_BASE_RESUME_TEX=str(REPO / "personal.example" / "resume.tex"),
                      JOBO_DEFAULT_RESUME_PDF=str(REPO / "personal.example" / "resume.pdf"),
                      JOBO_ARTIFACTS_DIR=str(art), JOBO_TRIAGE_WORKERS=str(workers),
                      JOBO_PROFILE_CONTEXT_PATH=str(REPO / "scripts" / "fixtures" / "module3_profile.md"))
    runner.preflight.check_job_open = lambda url: SimpleNamespace(should_skip=False, reason="open")
    runner.pdf = FakePdf
    try:
        return runner.run_module3(session, min_score=min_score)
    finally:
        runner.preflight.check_job_open, runner.pdf = saved


def models_by_job(session) -> dict[int, str | None]:
    session.expire_all()
    return {j.id: j.module3_model for j in session.query(JobModel).order_by(JobModel.id)}


def scored(session) -> int:
    session.expire_all()
    return session.query(JobModel).filter(JobModel.module3_fit_score.isnot(None)).count()


def section_runner(root: Path) -> None:
    print("\n4. run_module3: module3_model, early stop, verdict")
    FIT_RULE = {"if": "FitDecisionOutput"}

    # (a) Sonnet limit on the first job: that call and every later one run on DeepSeek
    fresh_state(root)
    script("claude", [{**FIT_RULE, "resp": claude_envelope_error(LIMIT_LINE)}])
    script("opencode", [{**FIT_RULE, "resp": oc_json(FIT)}])
    s = make_session(root, "a.db")
    add_jobs(s, range(1, 7))
    r = run_stage(s, root, workers=3)
    health = runner.triage_health(r)
    check("6 jobs, Sonnet out from the first call: all 6 scored", r.phase1_run == 6 and scored(s) == 6 and r.failed == 0,
          f"run={r.phase1_run} failed={r.failed} {r.errors[:1]}")
    check("module3_model = the DeepSeek model id on every row",
          set(models_by_job(s).values()) == {FALLBACK}, str(set(models_by_job(s).values())))
    check("model_counts has it; claude was asked exactly once (the warm-up call), then the block held",
          r.model_counts == {FALLBACK: 6} and len(calls("claude")) == 1, f"{r.model_counts} claude={len(calls('claude'))}")
    check("scoring on DeepSeek is a healthy stage: OK, exit 0, nothing stopped",
          health.label == "OK" and health.exit_code == 0 and not r.models_out and r.limit_skipped == 0, health.label)

    # (b) mixed: Sonnet scores two, then runs out
    fresh_state(root)
    script("claude", [{**FIT_RULE, "times": 2, "resp": claude_ok(FIT)}, {**FIT_RULE, "resp": claude_envelope_error(LIMIT_LINE)}])
    script("opencode", [{**FIT_RULE, "resp": oc_json({**FIT, "fit_score": 3})}])
    s = make_session(root, "b.db")
    add_jobs(s, range(1, 7))
    r = run_stage(s, root, workers=1)
    by = models_by_job(s)
    check("2 on claude/sonnet, 4 on DeepSeek, counted per model",
          r.model_counts == {"claude/sonnet": 2, FALLBACK: 4}
          and sorted(by.values()).count("claude/sonnet") == 2 and sorted(by.values()).count(FALLBACK) == 4, f"{r.model_counts} {by}")
    check("a row's model matches who scored it (score 4 = claude, 3 = deepseek)",
          all((j.module3_fit_score == 4) == (j.module3_model == "claude/sonnet") for j in s.query(JobModel)))
    check("mixed stage is still OK / exit 0", runner.triage_health(r).exit_code == 0)

    # (c) both out, from the first call
    for workers in (1, 4):
        fresh_state(root)
        script("claude", [{"resp": claude_envelope_error(LIMIT_LINE)}])
        script("opencode", [{"resp": oc_go_limit(2289)}])
        s = make_session(root, f"c{workers}.db")
        add_jobs(s, range(1, 11))
        r = run_stage(s, root, workers=workers)
        health = runner.triage_health(r)
        check(f"both out (workers={workers}): stops at the first job, nothing scored, nothing counted failed",
              scored(s) == 0 and r.phase1_run == 0 and r.failed == 0 and not r.errors, f"scored={scored(s)} failed={r.failed}")
        check(f"  all 10 jobs left (limit_skipped=10); one claude call, one opencode call",
              r.limit_skipped == 10 and len(calls("claude")) == 1 and len(calls("opencode")) == 1,
              f"skipped={r.limit_skipped} claude={len(calls('claude'))} oc={len(calls('opencode'))}")
        check("  models_out names both with their reset times",
              r.models_out.startswith("Both models are out of usage") and "Sonnet until" in r.models_out and "DeepSeek until" in r.models_out,
              r.models_out[:90])
        check("  verdict STOPPED (models out of usage), exit 6 = MODELS_OUT_EXIT",
              health.label == "STOPPED (models out of usage)" and health.exit_code == MODELS_OUT_EXIT == 6, health.label)
        check("  reasons: the message and 'jobs left unscored for the next run'",
              any("Both models are out of usage" in x for x in health.reasons)
              and any("10 job(s) left unscored for the next run" in x for x in health.reasons), str(health.reasons)[:80])
        # the next run, both still blocked: no process at all
        n_c, n_o = len(calls("claude")), len(calls("opencode"))
        r2 = run_stage(s, root, workers=workers)
        check(f"  next run while both are blocked: stops at once, no claude/opencode process started",
              r2.models_out and r2.limit_skipped == 10 and len(calls("claude")) == n_c and len(calls("opencode")) == n_o,
              f"claude +{len(calls('claude')) - n_c} oc +{len(calls('opencode')) - n_o}")

    # (d) DeepSeek scores two, then runs out; Sonnet already blocked
    fresh_state(root)
    model_limits.block_model(SUB, "apply stage", seconds=3600)
    script("claude", [{"resp": claude_ok(FIT)}])
    script("opencode", [{**FIT_RULE, "times": 2, "resp": oc_json(FIT)}, {**FIT_RULE, "resp": oc_free_limit(90000)}])
    s = make_session(root, "d.db")
    add_jobs(s, range(1, 9))
    r = run_stage(s, root, workers=1)
    check("DeepSeek scores 2 then hits its limit: stage stops early, 2 kept, the other 6 unscored",
          r.phase1_run == 2 and scored(s) == 2 and r.limit_skipped == 6 and r.failed == 0
          and r.model_counts == {FALLBACK: 2}, f"run={r.phase1_run} skipped={r.limit_skipped} failed={r.failed}")
    check("  no claude call (blocked), DeepSeek process started 3 times only (2 ok + the limit)",
          not calls("claude") and len(calls("opencode")) == 3, f"oc={len(calls('opencode'))}")
    check("  verdict STOPPED, exit 6, even though 2 jobs were scored",
          runner.triage_health(r).exit_code == MODELS_OUT_EXIT)
    check("  DeepSeek key blocked in the shared file from the retryAfterMs",
          near(block_file_until(FALLBACK), datetime.now(timezone.utc) + timedelta(seconds=90), 15), str(block_file_until(FALLBACK)))

    # (e) phase 2: fit on Sonnet, materials hit both limits -> stop, fit scores kept
    fresh_state(root)
    script("claude", [{**FIT_RULE, "resp": claude_ok(FIT)}, {"if": "MaterialsOutput", "resp": claude_envelope_error(LIMIT_LINE)}])
    script("opencode", [{"if": "MaterialsOutput", "resp": oc_go_limit(600)}])
    s = make_session(root, "e.db")
    add_jobs(s, range(1, 4))
    r = run_stage(s, root, workers=1, min_score=1)
    paths = s.query(JobModel).filter(JobModel.module3_resume_pdf_path.isnot(None)).count()
    check("phase 2 out of models: fit scores kept (module3_model claude/sonnet), no materials, stage stopped",
          r.phase1_run == 3 and set(models_by_job(s).values()) == {"claude/sonnet"} and paths == 0 and r.phase2_run == 0
          and r.models_out and r.limit_skipped == 3 and r.failed == 0,
          f"p1={r.phase1_run} p2={r.phase2_run} skipped={r.limit_skipped} failed={r.failed} {r.errors[:1]}")
    check("  only one materials attempt was made on each model (early stop)",
          len([c for c in calls("claude") if "MaterialsOutput" in c["stdin"] + " ".join(c["argv"])]) == 1
          and len(calls("opencode")) == 1)
    check("  verdict STOPPED, exit 6", runner.triage_health(r).exit_code == MODELS_OUT_EXIT)

    # (f) materials written by DeepSeek, fit by Sonnet: module3_model stays the fit model, log names both
    fresh_state(root)
    script("claude", [{**FIT_RULE, "resp": claude_ok(FIT)}, {"if": "MaterialsOutput", "resp": claude_envelope_error(LIMIT_LINE)}])
    script("opencode", [{"if": "MaterialsOutput", "resp": oc_json(MATERIALS)}])
    s = make_session(root, "f.db")
    add_jobs(s, [1, 2])
    log_lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):
            log_lines.append(record.getMessage())

    handler = Capture(level=logging.INFO)
    runner.logger.addHandler(handler)
    old_level = runner.logger.level
    runner.logger.setLevel(logging.INFO)
    try:
        r = run_stage(s, root, workers=1, min_score=1)
    finally:
        runner.logger.removeHandler(handler)
        runner.logger.setLevel(old_level)
    paths = s.query(JobModel).filter(JobModel.module3_resume_pdf_path.isnot(None)).count()
    check("materials via DeepSeek after a Sonnet limit: both jobs get their PDFs, stage OK",
          r.phase2_run == 2 and paths == 2 and not r.models_out and runner.triage_health(r).exit_code == 0,
          f"p2={r.phase2_run} paths={paths} {r.errors[:1]}")
    check("  module3_model stays 'claude/sonnet' (the fit scorer); the log line names the materials model",
          set(models_by_job(s).values()) == {"claude/sonnet"}
          and any(FALLBACK in x and "claude/sonnet" in x and "materials" in x for x in log_lines), str(log_lines[-2:])[:120])
    check("  claude was asked for materials once (the limit), then skipped", len(
        [c for c in calls("claude") if "MaterialsOutput" in c["stdin"] + " ".join(c["argv"])]) == 1)

    # (g) a plain failure is still a failure and does not stop the stage
    fresh_state(root)
    script("claude", [{"resp": claude_envelope_error("API Error: 529 Overloaded")}])
    s = make_session(root, "g.db")
    add_jobs(s, range(1, 4))
    r = run_stage(s, root, workers=1)
    check("non-limit claude failures: FAILED (exit 4), no early stop, no DeepSeek call",
          r.failed == 3 and not r.models_out and not calls("opencode") and runner.triage_health(r).exit_code == 4, f"failed={r.failed}")


# --------------------------------------------------------------------------------------
# 5. verdicts, migration, claude_auth
# --------------------------------------------------------------------------------------


def section_misc(root: Path) -> None:
    print("\n5. triage_health, migration, claude_auth")
    out = Module3Result(attempted=10, phase1_run=2, limit_skipped=8, models_out="Both models are out of usage (Sonnet until 14:20, DeepSeek until 13:05)")
    h = runner.triage_health(out)
    check("models_out -> label 'STOPPED (models out of usage)' and exit 6",
          h.label == "STOPPED (models out of usage)" and h.exit_code == 6 and runner.MODELS_OUT_EXIT == 6)
    check("models_out beats FAILED", runner.triage_health(Module3Result(attempted=3, failed=3, limit_skipped=1, models_out="x")).exit_code == 6)
    both = Module3Result(attempted=3, failed=3, auth_failures=3, auth_error="Failed to authenticate", models_out="x")
    check("auth beats everything (exit 77)", runner.triage_health(both).exit_code == claude_auth.AUTH_EXIT)
    check("failed-and-nothing-scored is still FAILED exit 4", runner.triage_health(Module3Result(attempted=3, failed=3)).exit_code == 4)
    check("scored on DeepSeek is OK",
          runner.triage_health(Module3Result(attempted=4, phase1_run=4, model_counts={FALLBACK: 4})).label == "OK")
    check("nothing to do is OK", runner.triage_health(Module3Result()).exit_code == 0)

    # migration
    from db import database

    path = root / "old.db"
    old_engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    with old_engine.begin() as conn:
        conn.execute(text("CREATE TABLE jobs (id INTEGER PRIMARY KEY, company_name VARCHAR)"))
    saved_engine = database.engine
    database.engine = old_engine
    try:
        def cols():
            return {c["name"] for c in inspect(old_engine).get_columns("jobs")}

        check("old table has neither column", not ({"module3_model", "module4_model"} & cols()))
        for _ in range(2):
            database._ensure_jobs_module3_columns()
            database._ensure_jobs_module4_columns()
        first = cols()
        for _ in range(2):
            database._ensure_jobs_module3_columns()
            database._ensure_jobs_module4_columns()
        check("migration adds module3_model and module4_model", {"module3_model", "module4_model"} <= first)
        check("running it again (idempotent) changes nothing and raises nothing", cols() == first)
    finally:
        database.engine = saved_engine
        old_engine.dispose()

    # claude_auth is self-contained
    src = (REPO / "module3" / "claude_auth.py").read_text(encoding="utf-8")
    check("claude_auth no longer imports budget_guard and has no usage endpoint",
          "budget_guard" not in src and "oauth/usage" not in src and "urllib" not in src and "requests" not in src)
    home = root / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "tok", "expiresAt": int((time.time() + 3600) * 1000)}}))
    check("read_access_token reads a valid token", claude_auth.read_access_token(home) == "tok")
    check("check_auth with a valid token: OK, no probe", claude_auth.check_auth(home, probe=lambda: (False, "no")).decision == "OK")
    (home / ".claude" / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "tok", "expiresAt": int((time.time() - 3600) * 1000)}}))
    check("expired token: None + a reason that never contains the token",
          claude_auth.read_access_token(home) is None and "expired at" in claude_auth.token_problem(home)
          and "tok" not in claude_auth.token_problem(home).replace("token", ""))
    check("check_auth with an expired token probes", claude_auth.check_auth(home, probe=lambda: (True, "ok")).decision == "PROBED_OK")


def main() -> int:
    print(f"triage fallback ({'in-process fakes' if INPROC else 'fake claude/opencode executables'})")
    setup_fakes(_ROOT)
    install_patches()
    try:
        section_claude(_ROOT)
        section_opencode(_ROOT)
        section_switch(_ROOT)
        section_runner(_ROOT)
        section_misc(_ROOT)
    finally:
        restore_patches()
        shutil.rmtree(_ROOT, ignore_errors=True)
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} passed")
    if passed != len(results):
        print("\nFailures:")
        for label, ok, note in results:
            if not ok:
                print(f"  {label}: {note}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
