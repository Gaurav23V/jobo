#!/usr/bin/env python3
"""Triage through OpenCode: OpenKodo primary, OpenCode Go backup, and stopping when both fail.

jobo has no usage thresholds. Every triage call runs through `opencode run` (module3/
opencode_triage.py): the step's OpenKodo model (with thinking: #high for scoring, #max for
cover letters and their fact-check) until it says it is unavailable (out of usage, refused
credentials, rate limited, provider/transport error, missing key), then the backup
`opencode-go/deepseek-v4.1-flash` (same thinking) until the reset; when both are unavailable
the stage stops early (jobs left unscored).

No real model is ever called: the opencode process seam (opencode_triage.start_process) is
replaced by a scripted in-process process that records how it was called and replays event
streams; a fake executable file stands in for the binary path.

  1. opencode_triage: command, isolation, config, key store, events, limits, retries
  2. llm.structured_call: primary -> block file -> backup, shared block, ModelsOutOfUsage
  3. run_module3: module3_model with thinking, early stop, limit_skipped, health verdict
  4. triage_health and the module3_model / module4_model migration

Run: PYTHON_DOTENV_DISABLED=1 uv run python scripts/test_triage_fallback.py
"""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import sqlite3
import stat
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
os.environ["JOBO_PERSONAL_DIR"] = "personal.example"

from sqlalchemy import create_engine, inspect, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from db.models import Base, JobModel  # noqa: E402
from module3 import llm, opencode_triage, runner  # noqa: E402
from module3.runner import MODELS_OUT_EXIT, Module3Result  # noqa: E402
from module3.schema import FitDecisionOutput  # noqa: E402
from policy import model_limits, openkodo  # noqa: E402

results: list[tuple[str, bool, str]] = []
PRIMARY = "openkodo/deepseek-v4.1-flash-1214#high"
PRIMARY_MAX = "openkodo/deepseek-v4.1-flash-1214#max"
FALLBACK = "opencode-go/deepseek-v4.1-flash#high"
FALLBACK_MAX = "opencode-go/deepseek-v4.1-flash#max"
PKEY = "openkodo/deepseek-v4.1-flash-1214"
FKEY = "opencode-go/deepseek-v4.1-flash"
KEY = "fake"
KOLKATA = "Asia/Kolkata"


def check(label: str, ok: bool, note: str = "") -> None:
    results.append((label, ok, note))
    print(f"  {'PASS' if ok else 'FAIL'}  {label:76s} {note}")


# --------------------------------------------------------------------------------------
# Scripted opencode process (in-process; no subprocess)
# --------------------------------------------------------------------------------------

_lock = threading.Lock()
_rules: list[dict] = []
_calls: list[dict] = []
_procs: list["FakeProc"] = []


class _Stdin:
    def __init__(self):
        self.buf = io.StringIO()
        self.closed = threading.Event()

    def write(self, s):
        return self.buf.write(s)

    def close(self):
        self.closed.set()

    def getvalue(self):
        return self.buf.getvalue()


class FakeProc:
    """Stands in for `opencode run`: waits for the prompt, then replays a scripted answer."""

    def __init__(self, cmd, env, cwd):
        self.pid = 0
        self.cmd = cmd
        self.env = env
        self.cwd = cwd
        self.stdin = _Stdin()
        self.killed = False
        self._resp = None
        self._resolve_lock = threading.Lock()
        cfg = env.get("OPENCODE_CONFIG_DIR")
        rec = {
            "argv": list(cmd[1:]), "binary": cmd[0], "cwd": str(cwd),
            "env": {k: env.get(k) for k in (
                "OPENCODE_CONFIG_DIR", "OPENCODE_DISABLE_CLAUDE_CODE", "OPENCODE_DISABLE_PROJECT_CONFIG",
                "OPENCODE_CONFIG_CONTENT", "OPENKODO_API_KEY", "JOBO_TEST_API_TOKEN", "BW_SESSION")},
            "config_dir_entries": sorted(os.listdir(cfg)) if cfg and os.path.isdir(cfg) else None,
            "cwd_entries": sorted(os.listdir(cwd)) if cwd and os.path.isdir(cwd) else None,
            "stdin": "",
        }
        with _lock:
            _calls.append(rec)
            self.rec = rec
        self.stdout = self._lines("stdout")
        self.stderr = self._lines("stderr")

    def _resolve(self):
        with self._resolve_lock:
            if self._resp is not None:
                return self._resp
            self.stdin.closed.wait(timeout=5)
            self.rec["stdin"] = self.stdin.getvalue()
            text = "\n".join(self.rec["argv"]) + "\n" + self.rec["stdin"]
            argv = self.rec["argv"]
            model = argv[argv.index("-m") + 1] if "-m" in argv else ""
            base = model.split("#", 1)[0]
            with _lock:
                resp = {"rc": 1, "stdout": "", "stderr": "fake: no rule matched"}
                for rule in _rules:
                    if rule.get("if") and rule["if"] not in text:
                        continue
                    if rule.get("model") and not (base == rule["model"] or base.startswith(rule["model"] + "/")
                                                  or rule["model"] in base):
                        continue
                    if rule.get("times") is not None:
                        if rule["times"] <= 0:
                            continue
                        rule["times"] -= 1
                    resp = rule["resp"]
                    break
            if "events" in resp:
                out = "".join(json.dumps(e) + "\n" for e in resp["events"])
            else:
                out = resp.get("stdout", "")
            self._resp = (int(resp.get("rc", 0)), out, resp.get("stderr", ""))
            return self._resp

    def _lines(self, which):
        def gen():
            rc, out, err = self._resolve()
            yield from (out if which == "stdout" else err).splitlines(keepends=True)
        return gen()

    def poll(self):
        return self._resolve()[0] if self.stdin.closed.is_set() else None

    def wait(self, timeout=None):
        rc = self._resolve()[0]
        return rc

    def kill(self):
        self.killed = True


def fake_start(cmd, *, env, cwd):
    proc = FakeProc(cmd, env, cwd)
    with _lock:
        _procs.append(proc)
    return proc


def script(rules: list[dict]) -> None:
    with _lock:
        _rules[:] = json.loads(json.dumps(rules))
        _calls.clear()
        _procs.clear()


def calls() -> list[dict]:
    with _lock:
        return list(_calls)


def procs() -> list[FakeProc]:
    with _lock:
        return list(_procs)


# --- scripted answers, shaped like the real ones -----------------------------------------

FIT = {"fit_score": 4, "reasoning": "good fit", "highlighted_project_names": []}
LETTER = {"cover_letter": "Dear hiring team,\n\nI am based in USA and work remotely. I am applying for the Backend Engineer role at Co."}
LIMIT_LINE = "You've hit your session limit · resets 3:20am (Asia/Kolkata)"


def oc_text(text_: str, rc: int = 0) -> dict:
    return {"rc": rc, "events": [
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


def oc_error(etype: str, message: str = "unavailable", **extra) -> dict:
    return {"rc": 1, "events": [{"type": "error", "error": {"type": etype, "message": message, **extra}}]}


def oc_retry(etype: str, message: str = "retry", **extra) -> dict:
    """A persistent provider failure as OpenCode reports it: three retry events in a row."""
    ev = {"type": "retry", "error": {"type": etype, "message": message, **extra}}
    return {"rc": 1, "events": [dict(ev), dict(ev), dict(ev)]}


def oc_retry_short(message: str = "Concurrency limit reached for this API key", code: str = "concurrency_limit",
                   retry_after_ms: int = 1000, body_only: bool = False) -> dict:
    """A short 429 exactly as OpenCode reports it: provider.rate-limit retry with the provider
    body (code concurrency_limit) and a short retryAfterMs."""
    body = json.dumps({"error": {"message": message, "type": "rate_limit_error", "code": code}})
    err = {"type": "provider.rate-limit", "message": message, "status": 429,
           "retryAfterMs": retry_after_ms, "response": {"body": body}}
    if body_only:
        err.pop("retryAfterMs", None)
    ev = {"type": "retry", "error": err}
    return {"rc": 1, "events": [dict(ev), dict(ev), dict(ev)]}


# --- environment ---------------------------------------------------------------------------

ENV_KEYS = ("JOBO_OPENCODE_BIN", "JOBO_OPENCODE_STATE_DIR", "JOBO_OPENKODO_ENV_FILE",
            "JOBO_OPENCODE_DB_PATH", "JOBO_APPLY_MODEL", "JOBO_APPLY_FALLBACK_MODEL",
            "JOBO_SCORING_MODEL", "JOBO_SCORING_THINKING", "JOBO_LETTER_MODEL", "JOBO_LETTER_THINKING",
            "JOBO_APPLY_THINKING", "JOBO_APPLY_FALLBACK_THINKING",
            "JOBO_MODEL_BLOCK_SEC", "JOBO_LLM_BACKEND", "JOBO_TEST_API_TOKEN", "BW_SESSION",
            "JOBO_OPENCODE_TRIAGE_TIMEOUT_SEC", "JOBO_OPENCODE_TRIAGE_WORKERS",
            "JOBO_DEFAULT_RESUME_PDF", "JOBO_ARTIFACTS_DIR", "JOBO_TRIAGE_WORKERS",
            "JOBO_PROFILE_CONTEXT_PATH")
_saved_env: dict = {}
SLEEPS: list[float] = []
_state_counter = [0]
FAKE_BIN = _ROOT / "fakes" / "opencode"
FAKE_ENV = _ROOT / "fakes" / "hermes.env"


def setup_fakes() -> None:
    FAKE_BIN.parent.mkdir(parents=True, exist_ok=True)
    FAKE_BIN.write_text("#!/bin/sh\nexit 0\n")
    FAKE_BIN.chmod(FAKE_BIN.stat().st_mode | stat.S_IXUSR)
    FAKE_ENV.write_text(f"OPENKODO_API_KEY={KEY}\n")


def make_store(db: Path) -> None:
    """An existing OpenCode sign-in store stand-in (the unit tests do not run real opencode)."""
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE credential (id text PRIMARY KEY, integration_id text, label text NOT NULL, "
                "value text NOT NULL, connector_id text, method_id text, active integer, "
                "time_created integer NOT NULL, time_updated integer NOT NULL)")
    con.commit()
    con.close()


def fresh_state(root: Path) -> None:
    """A clean block file / event log / key store / call record, default models."""
    _state_counter[0] += 1
    for k in ENV_KEYS:
        if k in ("JOBO_LLM_BACKEND", "JOBO_TEST_API_TOKEN", "BW_SESSION"):
            continue
        os.environ.pop(k, None)
    state = root / f"state{_state_counter[0]}"
    state.mkdir()
    db = root / f"store{_state_counter[0]}.db"
    make_store(db)
    os.environ["JOBO_OPENCODE_STATE_DIR"] = str(state)
    os.environ["JOBO_OPENKODO_ENV_FILE"] = str(FAKE_ENV)
    os.environ["JOBO_OPENCODE_DB_PATH"] = str(db)
    os.environ["JOBO_OPENCODE_BIN"] = str(FAKE_BIN)
    os.environ["JOBO_TEST_API_TOKEN"] = "s3cret-must-not-reach-opencode"
    os.environ["BW_SESSION"] = "vault-session-must-not-reach-opencode"
    openkodo.reset_cache()
    SLEEPS.clear()
    script([])


def install_patches() -> None:
    _saved_env.update({k: os.environ.get(k) for k in ENV_KEYS})
    fake_time = SimpleNamespace(sleep=lambda s: SLEEPS.append(s), monotonic=time.monotonic)
    opencode_triage.time = fake_time
    opencode_triage.start_process = fake_start


def restore_patches() -> None:
    opencode_triage.time = time
    opencode_triage.start_process = lambda cmd, *, env, cwd: opencode_triage.subprocess.Popen(
        cmd, stdin=opencode_triage.subprocess.PIPE, stdout=opencode_triage.subprocess.PIPE,
        stderr=opencode_triage.subprocess.PIPE, cwd=cwd, env=env, start_new_session=True,
        text=True, encoding="utf-8", errors="replace", bufsize=1)
    for k, v in _saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def run_oc(model_cls=FitDecisionOutput, model: str = PRIMARY):
    return opencode_triage.generate_structured(system_instruction="SYS PROMPT", user_text="USER TEXT",
                                               response_model=model_cls, model=model)


def raised(fn):
    try:
        return fn(), None
    except BaseException as e:  # noqa: BLE001
        return None, e


def near(when: datetime | None, expected: datetime, secs: float = 5) -> bool:
    return when is not None and abs((when - expected).total_seconds()) <= secs


# --------------------------------------------------------------------------------------
# 1. opencode_triage
# --------------------------------------------------------------------------------------


def section_opencode(root: Path) -> None:
    print("1. opencode_triage: the OpenCode call")
    fresh_state(root)
    script([{"resp": oc_json(FIT)}])
    out, err = raised(run_oc)
    rec = (calls() or [{}])[0]
    argv = rec.get("argv", [])
    check("fenced JSON in the last text event -> validated FitDecisionOutput",
          err is None and isinstance(out, FitDecisionOutput) and out.fit_score == 4 and out.reasoning == "good fit",
          repr(err)[:70])
    check("command: run --standalone --format json -m <primary model with #high>",
          argv[:2] == ["run", "--standalone"] and "--format" in argv and argv[argv.index("--format") + 1] == "json"
          and argv[argv.index("-m") + 1] == PRIMARY, " ".join(argv))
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
    check("config has the providers block (no key) and permission {'*': 'deny'}",
          cfg.get("permission") == {"*": "deny"}
          and cfg.get("providers", {}).get("openkodo", {}).get("models", {}).get("deepseek-v4.1-flash-1214") is not None
          and KEY not in json.dumps(cfg), str(cfg)[:80])
    check("cwd is an empty temp dir outside the repo",
          rec.get("cwd_entries") == [] and not str(rec.get("cwd", "")).startswith(str(REPO)), str(rec.get("cwd")))
    check("secrets and the OpenKodo key are scrubbed from its environment",
          env.get("JOBO_TEST_API_TOKEN") is None and env.get("BW_SESSION") is None
          and env.get("OPENKODO_API_KEY") is None and KEY not in json.dumps(env))
    check("its temp dirs are gone afterwards", not Path(rec.get("cwd", "/x")).exists())
    import sqlite3

    con = sqlite3.connect(os.environ["JOBO_OPENCODE_DB_PATH"])
    rows = con.execute("SELECT integration_id, value, active FROM credential").fetchall()
    con.close()
    check("the OpenKodo key was stored in OpenCode's own credential store before the run",
          len(rows) == 1 and rows[0][0] == "openkodo" and rows[0][2] == 1
          and json.loads(rows[0][1]) == {"type": "key", "key": KEY})

    # last non-empty text event wins
    two = {"rc": 0, "events": [
        {"type": "step_start"},
        {"type": "text", "part": {"text": "Let me think about this."}},
        {"type": "text", "part": {"text": ""}},
        {"type": "text", "part": {"text": json.dumps({**FIT, "fit_score": 1})}},
        {"type": "step_finish", "part": {"reason": "stop"}}]}
    script([{"resp": two}])
    out, err = raised(run_oc)
    check("the LAST non-empty text event is the answer", err is None and out.fit_score == 1, repr(err)[:60])

    # prose around the JSON
    script([{"resp": oc_text("Here is the result:\n" + json.dumps(FIT) + "\nHope that helps!")}])
    out, err = raised(run_oc)
    check("JSON inside prose is extracted", err is None and out.fit_score == 4, repr(err)[:60])

    # invalid first, then valid -> retry
    script([{"times": 1, "resp": oc_text("I think it is a good fit")}, {"resp": oc_json(FIT)}])
    SLEEPS.clear()
    out, err = raised(run_oc)
    check("invalid output first, valid second -> 2 calls, result returned",
          err is None and out.fit_score == 4 and len(calls()) == 2,
          f"{len(calls())} calls {repr(err)[:50]}")
    check("short, patchable sleep between tries", SLEEPS and max(SLEEPS) <= 10, str(SLEEPS))
    script([{"times": 1, "resp": oc_json({"fit_score": 99, "reasoning": "x"})}, {"resp": oc_json(FIT)}])
    out, err = raised(run_oc)
    check("schema-invalid JSON (fit_score 99) -> retried", err is None and len(calls()) == 2)
    script([{"resp": oc_text("no json, ever")}])
    _, err = raised(run_oc)
    check("always invalid -> RuntimeError after 3 attempts",
          type(err) is RuntimeError and len(calls()) == opencode_triage.MAX_ATTEMPTS and "3 attempts" in str(err),
          str(err)[:70])
    script([{"resp": {"rc": 0, "events": []}}])
    _, err = raised(run_oc)
    check("empty output -> retried then RuntimeError", type(err) is RuntimeError and len(calls()) == 3)

    # unavailable answers: one call, killed at once, reset time read
    for label, resp, secs in (
            ("provider.go-limit (retry-after in the body string)", oc_go_limit(2289), 2289),
            ("provider.free-limit (retryAfterMs)", oc_free_limit(40820), 40.82),
            ("provider.quota (402)", oc_error("provider.quota", "payment required", retryAfterMs=2000), 2),
            ("provider.auth (401)", oc_error("provider.auth", "invalid key"), None),
            ("provider.rate-limit retry (429, long retry-after)", oc_retry("provider.rate-limit", "slow down", retryAfterMs=300000), 300),
            ("provider.internal retry (500)", oc_retry("provider.internal", "server error", retryAfterMs=10000), 10),
            ("provider.transport retry", oc_retry("provider.transport", "connection refused"), None)):
        script([{"resp": resp}])
        SLEEPS.clear()
        before = datetime.now(timezone.utc)
        _, err = raised(run_oc)
        ok = isinstance(err, opencode_triage.ModelUnavailable) and len(calls()) == 1 and len(procs()) == 1 \
            and procs()[0].killed and not SLEEPS
        if secs is not None:
            ok = ok and near(getattr(err, "until", None), before + timedelta(seconds=secs), 6)
        else:
            ok = ok and getattr(err, "until", "missing") is None
        check(f"{label}: ModelUnavailable, one call, killed, not retried, reset read", ok,
              f"{repr(err)[:60]} calls={len(calls())} killed={procs()[0].killed if procs() else '?'}")

    # one transient retry event is tolerated: OpenCode retries transient failures itself and
    # the same call completes on the primary without blocking it.
    script([{"resp": {"rc": 0, "events": [
        {"type": "step_start", "part": {"type": "step-start"}},
        {"type": "retry", "error": {"type": "provider.internal", "message": "one blip"}},
        {"type": "text", "part": {"type": "text", "text": json.dumps(FIT)}},
        {"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}}]}}])
    res, err = raised(run_oc)
    check("a single transient retry: same call succeeds on the primary, nothing blocked",
          err is None and res is not None and res.fit_score == 4 and len(calls()) == 1
          and not procs()[0].killed and block_file_until(PKEY) is None,
          f"{repr(err)[:60]} calls={len(calls())}")

    # a short 429 (concurrency_limit or retry-after <= 60 s) is "wait a moment": the same
    # call is retried with a growing wait and jitter, never blocked.
    script([{"times": 1, "resp": oc_retry_short()}, {"resp": oc_json(FIT)}])
    SLEEPS.clear()
    res, err = raised(run_oc)
    check("short 429 (concurrency_limit): same call retried on the primary and succeeds",
          err is None and res is not None and res.fit_score == 4 and len(calls()) == 2
          and block_file_until(PKEY) is None, f"{repr(err)[:60]} calls={len(calls())}")
    check("short 429: waited before retrying (short growing wait with jitter)",
          1 <= len(SLEEPS) <= 2 and all(0.5 <= s <= 10 for s in SLEEPS), str(SLEEPS))
    fresh_state(root)
    script([{"times": 11, "resp": oc_retry_short()}])
    SLEEPS.clear()
    res, err = raised(run_oc)
    check("persistent short 429: 10 patient waits (minutes, capped at 30 s) then RateLimitBusy, not blocked",
          isinstance(err, opencode_triage.RateLimitBusy) and len(calls()) == 11
          and len(SLEEPS) == opencode_triage.MAX_RATE_LIMIT_RETRIES == 10
          and all(a < b for a, b in zip(SLEEPS[:4], SLEEPS[1:5]))
          and sum(SLEEPS) >= 180 and max(SLEEPS) <= 61 and block_file_until(PKEY) is None,
          f"{repr(err)[:60]} calls={len(calls())} sleeps={SLEEPS}")
    fresh_state(root)
    script([{"times": 1, "resp": oc_retry_short(message="You exceeded your current quota: usage limit reached",
                                                code="insufficient_quota", retry_after_ms=1000)}])
    res, err = raised(run_oc)
    check("a 429 that says the account is out of usage is ModelUnavailable, not busy",
          isinstance(err, opencode_triage.ModelUnavailable) and len(calls()) == 1,
          f"{repr(err)[:60]} calls={len(calls())}")
    fresh_state(root)
    script([{"times": 1, "resp": oc_retry_short(retry_after_ms=120000, code="rate_limit_exceeded",
                                                message="Rate limit reached")}])
    res, err = raised(run_oc)
    check("a 429 with a long retry-after (>60 s) is ModelUnavailable, not busy",
          isinstance(err, opencode_triage.ModelUnavailable) and len(calls()) == 1,
          f"{repr(err)[:60]} calls={len(calls())}")

    script([{"resp": oc_error("provider.no-route", "no route")}])
    _, err = raised(run_oc)
    check("provider.no-route is not an unavailable limit: RuntimeError retried 3x",
          type(err) is RuntimeError and not isinstance(err, opencode_triage.ModelUnavailable) and len(calls()) == 3,
          f"{type(err).__name__} calls={len(calls())}")

    script([{"resp": {"rc": 1, "stdout": "", "stderr": "\n> build · deepseek-v4.1-flash\nError: OpenCode Go 5 hour usage limit reached. "
                                                       "Switch to a free model (resets in 39m)\n"}}])
    _, err = raised(run_oc)
    check("limit notice on stderr with no events -> ModelUnavailable, 'resets in 39m' read",
          isinstance(err, opencode_triage.ModelUnavailable) and err.until is not None, repr(err)[:60])
    go_no_header = oc_go_limit()
    go_no_header["events"][1]["error"]["response"] = {"body": "not json"}
    script([{"resp": go_no_header}])
    _, err = raised(run_oc)
    check("limit with no readable reset -> until None (the cool-down applies)",
          isinstance(err, opencode_triage.ModelUnavailable) and err.until is None)

    # the model id passed through
    script([{"resp": oc_json(FIT)}])
    raised(lambda: run_oc(model="opencode-go/some-other-model#max"))
    argv = calls()[0]["argv"]
    check("the model id (incl. thinking variant) is passed through to -m",
          argv[argv.index("-m") + 1] == "opencode-go/some-other-model#max")

    # missing key: openkodo model cannot start; opencode-go model does not need the key
    os.environ["JOBO_OPENKODO_ENV_FILE"] = str(root / "no-such.env")
    openkodo.reset_cache()
    n = len(calls())
    _, err = raised(run_oc)
    check("missing OpenKodo key -> OpenCodeUnavailable, no process started",
          isinstance(err, opencode_triage.OpenCodeUnavailable) and len(calls()) == n
          and "OPENKODO_API_KEY" in str(err) and KEY not in str(err), repr(err)[:80])
    script([{"resp": oc_json(FIT)}])
    out, err = raised(lambda: run_oc(model=FALLBACK))
    check("the OpenCode Go backup does not need the OpenKodo key", err is None and out.fit_score == 4,
          repr(err)[:60])
    os.environ["JOBO_OPENKODO_ENV_FILE"] = str(FAKE_ENV)
    openkodo.reset_cache()

    # missing binary
    os.environ["JOBO_OPENCODE_BIN"] = str(root / "no-such-opencode")
    n = len(calls())
    _, err = raised(run_oc)
    check("no opencode binary -> OpenCodeUnavailable, nothing started",
          isinstance(err, opencode_triage.OpenCodeUnavailable) and len(calls()) == n, repr(err)[:70])
    os.environ["JOBO_OPENCODE_BIN"] = str(FAKE_BIN)


# --------------------------------------------------------------------------------------
# 2. llm.structured_call: the switch
# --------------------------------------------------------------------------------------


def block_file_until(model: str) -> datetime | None:
    return model_limits.blocked_until(model)


def section_switch(root: Path) -> None:
    print("\n2. llm: OpenKodo primary -> block file -> OpenCode Go backup -> both out")
    from zoneinfo import ZoneInfo

    def call(model_cls=FitDecisionOutput, purpose="scoring"):
        return llm.structured_call(system_instruction="SYS", user_text="USER", response_model=model_cls,
                                   purpose=purpose)

    # healthy primary
    fresh_state(root)
    script([{"resp": oc_json(FIT)}])
    res, err = raised(call)
    check("primary answers: recorded as the full OpenKodo #high id, backup untouched",
          err is None and res.model == PRIMARY and len(calls()) == 1 and res.value.fit_score == 4, repr(err)[:60])
    check("nothing blocked", not block_file_until(PKEY) and not block_file_until(FKEY))
    fresh_state(root)
    script([{"times": 11, "resp": oc_retry_short()}, {"resp": oc_json(FIT)}])
    SLEEPS.clear()
    res, err = raised(call)
    check("persistent short 429: after 10 waits (minutes) the backup answers for this call, primary not blocked",
          err is None and res is not None and res.model == FALLBACK and len(calls()) == 12
          and len(SLEEPS) == opencode_triage.MAX_RATE_LIMIT_RETRIES == 10
          and sum(SLEEPS) >= 180 and max(SLEEPS) <= 61
          and block_file_until(PKEY) is None and block_file_until(FKEY) is None,
          f"{repr(err)[:60]} calls={len(calls())} sleeps={SLEEPS}")
    script([{"resp": oc_json(FIT)}])
    res, err = raised(call)
    check("... and the next call goes back to the primary (nothing moved the run to the backup)",
          err is None and res is not None and res.model == PRIMARY and len(calls()) == 1,
          f"{repr(err)[:60]} calls={len(calls())}")
    fresh_state(root)
    script([{"times": 11, "resp": oc_retry_short()}, {"times": 11, "resp": oc_retry_short()}])
    SLEEPS.clear()
    res, err = raised(call)
    check("both models busy on short 429: ModelsOutOfUsage saying busy, nothing blocked",
          isinstance(err, llm.ModelsOutOfUsage) and "busy" in str(err).lower()
          and len(calls()) == 22 and block_file_until(PKEY) is None and block_file_until(FKEY) is None,
          f"{repr(err)[:80]} calls={len(calls())}")
    fresh_state(root)
    script([{"resp": oc_json(FIT)}])
    res, err = raised(lambda: call(purpose="letters"))
    check("letters call uses the #max thinking variant and records it",
          err is None and res.model == PRIMARY_MAX
          and calls()[0]["argv"][calls()[0]["argv"].index("-m") + 1] == PRIMARY_MAX, repr(err)[:60])
    os.environ["JOBO_SCORING_MODEL"] = "openkodo/other"
    fresh_state(root)
    os.environ["JOBO_SCORING_MODEL"] = "openkodo/other"
    script([{"resp": oc_json(FIT)}])
    res, _ = raised(call)
    check("JOBO_SCORING_MODEL is what gets recorded (with its #high)",
          res is not None and res.model == "openkodo/other#high", str(res and res.model))

    # primary unavailable -> block base key + backup answers same call
    for i, (label, resp) in enumerate((
            ("provider.quota", oc_error("provider.quota", "payment required")),
            ("provider.auth", oc_error("provider.auth", "invalid key")),
            ("provider.rate-limit retry (long)", oc_retry("provider.rate-limit", "slow", retryAfterMs=300000)),
            ("provider.internal retry", oc_retry("provider.internal", "server", retryAfterMs=10000)),
            ("provider.transport retry", oc_retry("provider.transport", "refused")))):
        fresh_state(root)
        script([{"times": 1, "resp": resp}, {"resp": oc_json(FIT)}])
        res, err = raised(call)
        check(f"{label}: same call answered by the backup, recorded with #high",
              err is None and res.model == FALLBACK and res.value.fit_score == 4, repr(err)[:60])
        check(f"{label}: one primary call (no retry), one backup call; block key has no #variant",
              len(calls()) == 2 and not SLEEPS and block_file_until(PKEY) is not None
              and block_file_until(f"{PKEY}#max") is not None
              and list(json.loads((Path(os.environ["JOBO_OPENCODE_STATE_DIR"]) / model_limits.BLOCKED_FILE)
                                  .read_text())["models"]) == [PKEY],
              str([c["argv"][c["argv"].index("-m") + 1] for c in calls()]))
        check(f"{label}: limit event logged for stage triage on the full primary id",
              any(e["kind"] == "limit" and e["model"] == PRIMARY and e["stage"] == "triage"
                  for e in model_limits.read_events()))
        res, err = raised(call)
        check(f"{label}: next call goes straight to the backup (primary not started)",
              err is None and res.model == FALLBACK and len(calls()) == 3)

    # quota reset time parsed
    fresh_state(root)
    script([{"resp": oc_error("provider.quota", LIMIT_LINE, retryAfterMs=30000)}, {"resp": oc_json(FIT)}])
    raised(call)
    # use the go-limit body reset for an explicit wall-clock parse
    fresh_state(root)
    script([{"times": 1, "resp": oc_go_limit(2289)}, {"resp": oc_json(FIT)}])
    before = datetime.now(timezone.utc)
    raised(call)
    until = block_file_until(PKEY)
    check("go-limit reset time (retry-after) is written to the block file",
          near(until, before + timedelta(seconds=2289), 10), str(until))

    # unparseable reset -> cool-down
    fresh_state(root)
    script([{"times": 1, "resp": oc_error("provider.quota", "You've hit your limit")}, {"resp": oc_json(FIT)}])
    before = datetime.now(timezone.utc)
    raised(call)
    check("no reset time in the message -> the 3600 s cool-down",
          near(block_file_until(PKEY), before + timedelta(seconds=3600), 10), str(block_file_until(PKEY)))

    # pre-blocked primary (e.g. by the apply stage)
    fresh_state(root)
    model_limits.block_model(PKEY, "apply stage hit the limit", seconds=1800)
    script([{"resp": oc_json(FIT)}])
    res, err = raised(call)
    check("primary blocked by the apply stage -> never started, backup answers",
          err is None and res.model == FALLBACK and len(calls()) == 1, repr(err)[:60])

    # backup limit after primary limit
    fresh_state(root)
    script([{"times": 1, "resp": oc_error("provider.quota", "out")}, {"resp": oc_go_limit(2289)}])
    before = datetime.now(timezone.utc)
    _, err = raised(call)
    check("backup limit too -> ModelsOutOfUsage naming OpenKodo and DeepSeek",
          isinstance(err, llm.ModelsOutOfUsage) and "Both models are out of usage" in str(err)
          and "OpenKodo until" in str(err) and "DeepSeek until" in str(err), str(err)[:100])
    check("backup base key blocked until its retry-after",
          near(block_file_until(FKEY), before + timedelta(seconds=2289), 10), str(block_file_until(FKEY)))
    check("both base keys in the block file", bool(block_file_until(PKEY)) and bool(block_file_until(FKEY)))
    check("backup limit logged on the full fallback id",
          any(e["model"] == FALLBACK for e in model_limits.read_events()))

    # both already blocked: nothing is started
    n = len(calls())
    saved_start = opencode_triage.start_process

    def forbidden(*a, **k):
        raise AssertionError("a process was started although both models are blocked")

    opencode_triage.start_process = forbidden
    try:
        _, err = raised(call)
    finally:
        opencode_triage.start_process = saved_start
    check("both blocked: ModelsOutOfUsage at once, no process started",
          isinstance(err, llm.ModelsOutOfUsage) and len(calls()) == n, str(err)[:60])

    # backup blocked, primary fine -> primary answers; then primary limit -> out, no backup call
    fresh_state(root)
    model_limits.block_model(FKEY, "test", seconds=1800)
    script([{"times": 1, "resp": oc_json(FIT)}, {"resp": oc_error("provider.quota", "out")}])
    res, err = raised(call)
    check("only backup blocked: primary still answers", err is None and res.model == PRIMARY)
    _, err = raised(call)
    check("then primary unavailable with backup blocked: ModelsOutOfUsage, backup never called",
          isinstance(err, llm.ModelsOutOfUsage) and len(calls()) == 2 and bool(block_file_until(PKEY)),
          str(err)[:60])

    # missing key: primary treated unavailable without starting opencode
    fresh_state(root)
    os.environ["JOBO_OPENKODO_ENV_FILE"] = str(root / "missing.env")
    openkodo.reset_cache()
    script([{"resp": oc_json(FIT)}])
    res, err = raised(call)
    check("missing OpenKodo key: primary unavailable without an opencode call, backup answers",
          err is None and res.model == FALLBACK and len(calls()) == 1
          and calls()[0]["argv"][calls()[0]["argv"].index("-m") + 1] == FALLBACK, repr(err)[:60])
    check("missing key does not write a usage block for the primary (setup problem, not a limit)",
          block_file_until(PKEY) is None
          and (not (Path(os.environ["JOBO_OPENCODE_STATE_DIR"]) / model_limits.BLOCKED_FILE).exists()
               or KEY not in (Path(os.environ["JOBO_OPENCODE_STATE_DIR"]) / model_limits.BLOCKED_FILE).read_text()))

    # no opencode binary while primary is out: a setup failure, never "models out of usage"
    fresh_state(root)
    os.environ["JOBO_OPENCODE_BIN"] = str(root / "no-such-opencode")
    script([{"resp": oc_error("provider.quota", "out")}])
    _, err = raised(call)
    check("primary out and no opencode binary -> ModelSetupError that says so",
          isinstance(err, llm.ModelSetupError) and "opencode binary was not found" in str(err)
          and not isinstance(err, llm.ModelsOutOfUsage), str(err)[:90])
    check("  ... and nothing is blocked by a setup failure", block_file_until(PKEY) is None
          and block_file_until(FKEY) is None)
    os.environ["JOBO_OPENCODE_BIN"] = str(FAKE_BIN)

    # fallback configured as the primary itself: no usable backup
    fresh_state(root)
    os.environ["JOBO_APPLY_FALLBACK_MODEL"] = "openkodo/deepseek-v4.1-flash-1214"
    script([{"resp": oc_error("provider.quota", "out")}])
    _, err = raised(call)
    check("backup == primary model: no usable backup -> ModelsOutOfUsage, one call",
          isinstance(err, llm.ModelsOutOfUsage) and len(calls()) == 1, str(err)[:60])

    # ordinary failures never switch models
    fresh_state(root)
    script([{"resp": oc_error("provider.no-route", "no route")}])
    _, err = raised(call)
    check("a plain provider error (no-route) is a failure: no backup call, nothing blocked",
          type(err) is RuntimeError and len(calls()) == 3 and not block_file_until(PKEY), repr(err)[:60])

    # an answer quoting the words does not switch either
    fresh_state(root)
    quoted = {"fit_score": 1, "reasoning": "Job text: 'usage limit reached' and 'you've hit your limit'",
              "highlighted_project_names": []}
    script([{"resp": oc_json(quoted)}])
    res, err = raised(call)
    check("'usage limit' inside the structured answer: primary's answer, no backup, no block",
          err is None and res.model == PRIMARY and len(calls()) == 1 and not block_file_until(PKEY))

    # primary comes back after the reset
    fresh_state(root)
    past = datetime.now(timezone.utc) - timedelta(seconds=5)
    path = Path(os.environ["JOBO_OPENCODE_STATE_DIR"]) / model_limits.BLOCKED_FILE
    path.write_text(json.dumps({"models": {PKEY: {"until": past.isoformat(), "reason": "old"}}}))
    script([{"resp": oc_json(FIT)}])
    res, _ = raised(call)
    check("an expired block no longer counts: primary is used again",
          res is not None and res.model == PRIMARY)

    # thread safety of the shared file: many workers hit the limit at once
    fresh_state(root)
    script([{"if": "FitDecisionOutput", "model": "openkodo", "resp": oc_error("provider.quota", "out")},
            {"if": "FitDecisionOutput", "model": "opencode-go", "resp": oc_json(FIT)}])
    outs: list = []

    def worker():
        outs.append(raised(call))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    check("8 concurrent calls hitting the limit: all answered by the backup, block file intact",
          all(e is None and r.model == FALLBACK for r, e in outs) and bool(block_file_until(PKEY)),
          str([repr(e)[:40] for _, e in outs if e]))


# --------------------------------------------------------------------------------------
# 3. run_module3
# --------------------------------------------------------------------------------------


class FakePdf:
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
    os.environ.update(JOBO_DEFAULT_RESUME_PDF=str(REPO / "personal.example" / "resume.pdf"),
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
    print("\n3. run_module3: module3_model with thinking, early stop, verdict")
    FIT_RULE = {"if": "FitDecisionOutput"}

    # (a) primary unavailable on the first job: that call and every later one run on the backup
    fresh_state(root)
    script([{**FIT_RULE, "times": 1, "resp": oc_error("provider.quota", "out")},
            {**FIT_RULE, "resp": oc_json(FIT)}])
    s = make_session(root, "a.db")
    add_jobs(s, range(1, 7))
    r = run_stage(s, root, workers=3)
    health = runner.triage_health(r)
    check("6 jobs, primary out from the first call: all 6 scored",
          r.phase1_run == 6 and scored(s) == 6 and r.failed == 0,
          f"run={r.phase1_run} failed={r.failed} {r.errors[:1]}")
    check("module3_model = the backup model id (with #high) on every row",
          set(models_by_job(s).values()) == {FALLBACK}, str(set(models_by_job(s).values())))
    check("model_counts has it; primary was asked exactly once (the warm-up call), then the block held",
          r.model_counts == {FALLBACK: 6} and len(calls()) == 7,
          f"{r.model_counts} calls={len(calls())}")
    check("scoring on the backup is a healthy stage: OK, exit 0, nothing stopped",
          health.label == "OK" and health.exit_code == 0 and not r.models_out and r.limit_skipped == 0,
          health.label)

    # (b) mixed: primary scores two, then becomes unavailable
    fresh_state(root)
    script([{**FIT_RULE, "times": 2, "resp": oc_json(FIT)},
            {**FIT_RULE, "times": 1, "resp": oc_error("provider.quota", "out")},
            {**FIT_RULE, "resp": oc_json({**FIT, "fit_score": 3})}])
    s = make_session(root, "b.db")
    add_jobs(s, range(1, 7))
    r = run_stage(s, root, workers=1)
    by = models_by_job(s)
    check("2 on the primary #high, 4 on the backup #high, counted per model",
          r.model_counts == {PRIMARY: 2, FALLBACK: 4}
          and sorted(by.values()).count(PRIMARY) == 2 and sorted(by.values()).count(FALLBACK) == 4,
          f"{r.model_counts} {by}")
    check("a row's model matches who scored it (score 4 = primary, 3 = backup)",
          all((j.module3_fit_score == 4) == (j.module3_model == PRIMARY) for j in s.query(JobModel)))
    check("mixed stage is still OK / exit 0", runner.triage_health(r).exit_code == 0)

    # (c) both out, from the first call
    for workers in (1, 4):
        fresh_state(root)
        script([{"times": 1, "resp": oc_error("provider.quota", "out")},
                {"resp": oc_go_limit(2289)}])
        s = make_session(root, f"c{workers}.db")
        add_jobs(s, range(1, 11))
        r = run_stage(s, root, workers=workers)
        health = runner.triage_health(r)
        check(f"both out (workers={workers}): stops at the first job, nothing scored, nothing failed",
              scored(s) == 0 and r.phase1_run == 0 and r.failed == 0 and not r.errors,
              f"scored={scored(s)} failed={r.failed}")
        check(f"  all 10 jobs left (limit_skipped=10); one primary call, one backup call",
              r.limit_skipped == 10 and len(calls()) == 2, f"skipped={r.limit_skipped} calls={len(calls())}")
        check("  models_out names both with their reset times",
              r.models_out.startswith("Both models are out of usage") and "OpenKodo until" in r.models_out
              and "DeepSeek until" in r.models_out, r.models_out[:90])
        check("  verdict STOPPED (models out of usage), exit 6 = MODELS_OUT_EXIT",
              health.label == "STOPPED (models out of usage)" and health.exit_code == MODELS_OUT_EXIT == 6,
              health.label)
        check("  reasons: the message and 'jobs left unscored for the next run'",
              any("Both models are out of usage" in x for x in health.reasons)
              and any("10 job(s) left unscored for the next run" in x for x in health.reasons),
              str(health.reasons)[:80])
        n = len(calls())
        r2 = run_stage(s, root, workers=workers)
        check(f"  next run while both are blocked: stops at once, no opencode process started",
              r2.models_out and r2.limit_skipped == 10 and len(calls()) == n,
              f"calls +{len(calls()) - n}")

    # (d) backup scores two, then runs out; primary already blocked
    fresh_state(root)
    model_limits.block_model(PKEY, "apply stage", seconds=3600)
    script([{**FIT_RULE, "times": 2, "resp": oc_json(FIT)},
            {**FIT_RULE, "resp": oc_free_limit(90000)}])
    s = make_session(root, "d.db")
    add_jobs(s, range(1, 9))
    r = run_stage(s, root, workers=1)
    check("backup scores 2 then hits its limit: stage stops early, 2 kept, the other 6 unscored",
          r.phase1_run == 2 and scored(s) == 2 and r.limit_skipped == 6 and r.failed == 0
          and r.model_counts == {FALLBACK: 2}, f"run={r.phase1_run} skipped={r.limit_skipped} failed={r.failed}")
    check("  no primary call (blocked), backup process started 3 times only (2 ok + the limit)",
          len(calls()) == 3 and all(c["argv"][c["argv"].index("-m") + 1] == FALLBACK for c in calls()),
          f"calls={len(calls())}")
    check("  verdict STOPPED, exit 6, even though 2 jobs were scored",
          runner.triage_health(r).exit_code == MODELS_OUT_EXIT)
    check("  backup base key blocked in the shared file from the retryAfterMs",
          near(block_file_until(FKEY), datetime.now(timezone.utc) + timedelta(seconds=90), 15),
          str(block_file_until(FKEY)))

    # (e) phase 2: fit on primary, the cover letter hits both limits -> stop, fit scores kept
    fresh_state(root)
    script([{**FIT_RULE, "resp": oc_json(FIT)},
            {"if": "CoverLetterOutput", "times": 1, "resp": oc_error("provider.quota", "out")},
            {"if": "CoverLetterOutput", "resp": oc_go_limit(600)}])
    s = make_session(root, "e.db")
    add_jobs(s, range(1, 4))
    r = run_stage(s, root, workers=1, min_score=1)
    paths = s.query(JobModel).filter(JobModel.module3_cover_pdf_path.isnot(None)).count()
    check("phase 2 out of models: fit scores kept (module3_model primary #high), no cover letter, stage stopped",
          r.phase1_run == 3 and set(models_by_job(s).values()) == {PRIMARY} and paths == 0
          and r.phase2_run == 0 and r.models_out and r.limit_skipped == 3 and r.failed == 0,
          f"p1={r.phase1_run} p2={r.phase2_run} skipped={r.limit_skipped} failed={r.failed} {r.errors[:1]}")
    letter_calls = [c for c in calls() if "CoverLetterOutput" in c["stdin"]]
    check("  only one cover letter attempt was made on each model, both with the #max variant",
          len(letter_calls) == 2 and [c["argv"][c["argv"].index("-m") + 1] for c in letter_calls]
          == [PRIMARY_MAX, FALLBACK_MAX], str([c["argv"][c["argv"].index("-m") + 1] for c in letter_calls]))
    check("  verdict STOPPED, exit 6", runner.triage_health(r).exit_code == MODELS_OUT_EXIT)

    # (f) cover letters written by the backup after a primary limit: fit stays primary, log names both
    fresh_state(root)
    script([{**FIT_RULE, "resp": oc_json(FIT)},
            {"if": "CoverLetterOutput", "times": 1, "resp": oc_error("provider.quota", "out")},
            {"if": "CoverLetterOutput", "resp": oc_json(LETTER)},
            {"if": "CoverLetterCheckOutput", "resp": oc_json({"supported": True, "problems": []})}])
    s = make_session(root, "f.db")
    add_jobs(s, [1, 2])
    for row in s.query(JobModel).order_by(JobModel.id):
        row.company_name, row.job_title = "Co", "Backend Engineer"
    s.commit()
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
    paths = s.query(JobModel).filter(JobModel.module3_cover_pdf_path.isnot(None)).count()
    check("cover letters via the backup after a primary limit: both jobs get PDFs, stage OK",
          r.phase2_run == 2 and paths == 2 and not r.models_out and runner.triage_health(r).exit_code == 0,
          f"p2={r.phase2_run} paths={paths} {r.errors[:1]}")
    check("  module3_model stays the primary #high (the fit scorer); the log names the cover letter model",
          set(models_by_job(s).values()) == {PRIMARY}
          and any(FALLBACK_MAX in x and PRIMARY in x and "cover letter" in x for x in log_lines),
          str(log_lines[-2:])[:120])
    letter_calls = [c for c in calls() if "CoverLetterOutput" in c["stdin"]]
    check("  the primary was asked for the cover letter once (the limit), then the backup wrote them (#max)",
          len(letter_calls) == 3 and [c["argv"][c["argv"].index("-m") + 1] for c in letter_calls]
          == [PRIMARY_MAX, FALLBACK_MAX, FALLBACK_MAX],
          str([c["argv"][c["argv"].index("-m") + 1] for c in letter_calls]))

    # (g) a plain failure is still a failure and does not stop the stage
    fresh_state(root)
    script([{"resp": oc_error("provider.no-route", "no route")}])
    s = make_session(root, "g.db")
    add_jobs(s, range(1, 4))
    r = run_stage(s, root, workers=1)
    check("non-unavailable failures: FAILED (exit 4), no early stop, no backup call",
          r.failed == 3 and not r.models_out and len(calls()) == 9
          and runner.triage_health(r).exit_code == 4, f"failed={r.failed} calls={len(calls())}")


# --------------------------------------------------------------------------------------
# 4. verdicts and migration
# --------------------------------------------------------------------------------------


def section_misc(root: Path) -> None:
    print("\n4. triage_health and the model-column migration")
    saved_w = os.environ.pop("JOBO_TRIAGE_WORKERS", None)
    saved_ow = os.environ.pop("JOBO_OPENCODE_TRIAGE_WORKERS", None)
    try:
        opencode_triage._slots = None
        check("default scoring/letter parallelism is 2 for OpenKodo (overridable)",
              runner._workers() == 2 and opencode_triage._workers() == 2
              and opencode_triage._slot()._value == 2)
        os.environ["JOBO_TRIAGE_WORKERS"] = "5"
        os.environ["JOBO_OPENCODE_TRIAGE_WORKERS"] = "3"
        check("... JOBO_TRIAGE_WORKERS / JOBO_OPENCODE_TRIAGE_WORKERS still override it",
              runner._workers() == 5 and opencode_triage._workers() == 3
              and opencode_triage._slot()._value == 3)
    finally:
        opencode_triage._slots = None
        for name, value in (("JOBO_TRIAGE_WORKERS", saved_w), ("JOBO_OPENCODE_TRIAGE_WORKERS", saved_ow)):
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    out = Module3Result(attempted=10, phase1_run=2, limit_skipped=8,
                        models_out="Both models are out of usage (OpenKodo until 14:20, DeepSeek until 13:05)")
    h = runner.triage_health(out)
    check("models_out -> label 'STOPPED (models out of usage)' and exit 6",
          h.label == "STOPPED (models out of usage)" and h.exit_code == 6 and runner.MODELS_OUT_EXIT == 6)
    check("models_out beats FAILED",
          runner.triage_health(Module3Result(attempted=3, failed=3, limit_skipped=1, models_out="x")).exit_code == 6)
    check("failed-and-nothing-scored is still FAILED exit 4",
          runner.triage_health(Module3Result(attempted=3, failed=3)).exit_code == 4)
    h_setup = runner.triage_health(Module3Result(attempted=3, limit_skipped=3,
                                                 setup_error="OpenCode cannot start: binary not found"))
    check("setup_error -> FAILED (model setup), exit 4, never 'out of usage' exit 6",
          h_setup.exit_code == 4 and h_setup.label == "FAILED (model setup)"
          and "OpenCode cannot start" in " ".join(h_setup.reasons), str(h_setup))
    check("scored on the backup is OK",
          runner.triage_health(Module3Result(attempted=4, phase1_run=4, model_counts={FALLBACK: 4})).label == "OK")
    check("nothing to do is OK", runner.triage_health(Module3Result()).exit_code == 0)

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


def main() -> int:
    print("triage fallback (scripted in-process opencode process)")
    setup_fakes()
    install_patches()
    try:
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
