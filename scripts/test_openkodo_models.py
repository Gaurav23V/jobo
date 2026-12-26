#!/usr/bin/env python3
"""OpenKodo through OpenCode: key/credential sync, model + thinking resolution, error
classification, block keys, old model display names, and triage's primary -> backup switch.

No real model is called. The offline sections use a fake `opencode` process seam
(opencode_triage.start_process) that replays event streams; the last section runs the real
`opencode` against the local fake provider only when it is allowed (not under the isolated
regression harness, and only when opencode is installed).

Run: PYTHON_DOTENV_DISABLED=1 JOBO_PERSONAL_DIR=personal.example uv run python scripts/test_openkodo_models.py
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

TMP = Path(tempfile.mkdtemp(prefix="jobo-openkodo-models-"))
os.environ["JOBO_PERSONAL_DIR"] = "personal.example"
os.environ["JOBO_OPENKODO_ENV_FILE"] = str(TMP / "hermes.env")
os.environ["JOBO_OPENCODE_DB_PATH"] = str(TMP / "opencode.db")
os.environ["JOBO_OPENCODE_STATE_DIR"] = str(TMP / "state")

from module3 import llm, opencode_triage  # noqa: E402
from module3.schema import FitDecisionOutput  # noqa: E402
from module4 import opencode_driver as od  # noqa: E402
from policy import model_limits, openkodo  # noqa: E402

results: list[tuple[str, bool, str]] = []
KEY = "fake"


def check(label: str, ok: bool, note: str = "") -> None:
    results.append((label, bool(ok), note))
    print(f"  {'PASS' if ok else 'FAIL'}  {label:72s} {note}")


@contextmanager
def env(**kv):
    old = {k: os.environ.get(k) for k in kv}
    try:
        for k, v in kv.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def write_env_file(path: Path, key: str | None = KEY, extra: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "# test env file\nOTHER=1\n" + extra
    if key is not None:
        text += f"OPENKODO_API_KEY={key}\n"
    path.write_text(text, encoding="utf-8")


def fresh_store(tag: str) -> Path:
    """An already-initialized OpenCode sign-in store (its schema is OpenCode's own).

    Unit tests run against a temp credential table as a stand-in for an existing store;
    the real-binary test in section 7 checks the fresh-store path end to end."""
    db = TMP / f"store-{tag}.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE credential (id text PRIMARY KEY, integration_id text, label text NOT NULL, "
                "value text NOT NULL, connector_id text, method_id text, active integer, "
                "time_created integer NOT NULL, time_updated integer NOT NULL)")
    con.commit()
    con.close()
    os.chmod(db, 0o600)
    os.environ["JOBO_OPENCODE_DB_PATH"] = str(db)
    openkodo.reset_cache()
    return db


def fresh_state(tag: str) -> Path:
    state = TMP / f"state-{tag}"
    state.mkdir(parents=True, exist_ok=True)
    os.environ["JOBO_OPENCODE_STATE_DIR"] = str(state)
    return state


# --- 1. env file / key --------------------------------------------------------------------


def section_key() -> None:
    print("1. OpenKodo env file and key handling")
    parsed = openkodo.parse_env_text(
        "# c\nA=1\nexport B = \"two words\"\nC='three'\nEMPTY=\nnot a line\n")
    check("parse_env_text: comments, export, quotes, blank values",
          parsed == {"A": "1", "B": "two words", "C": "three", "EMPTY": ""}, str(parsed))
    path = TMP / "key.env"
    write_env_file(path)
    with env(JOBO_OPENKODO_ENV_FILE=str(path)):
        check("read_key finds OPENKODO_API_KEY", openkodo.read_key() == KEY)
        check("key_problem is None when the key is present", openkodo.key_problem() is None)
    with env(JOBO_OPENKODO_ENV_FILE=str(TMP / "missing.env")):
        check("missing env file -> read_key None", openkodo.read_key() is None)
        msg = openkodo.key_problem() or ""
        check("missing env file -> plain problem naming the path and the setting, no key",
              "OPENKODO_API_KEY" in msg and "missing.env" in msg and KEY not in msg, msg)
    no_key = TMP / "nokey.env"
    write_env_file(no_key, key=None)
    with env(JOBO_OPENKODO_ENV_FILE=str(no_key)):
        msg = openkodo.key_problem() or ""
        check("env file without the key -> problem names the setting",
              "OPENKODO_API_KEY" in msg and "no OPENKODO_API_KEY" in msg, msg)


# --- 2. credential store sync -------------------------------------------------------------


def section_credential() -> None:
    print("\n2. OpenKodo key synced into OpenCode's own sign-in store (temp sqlite)")
    path = TMP / "sync.env"
    write_env_file(path)
    with env(JOBO_OPENKODO_ENV_FILE=str(path)):
        db = fresh_store("insert")
        problem = openkodo.sync_credential()
        check("first sync: no error and no key in the returned text",
              problem is None, str(problem))
        check("store file exists with mode 600",
              db.is_file() and stat.S_IMODE(db.stat().st_mode) == 0o600, oct(db.stat().st_mode & 0o777))
        con = sqlite3.connect(db)
        rows = con.execute("SELECT id, integration_id, label, value, connector_id, method_id, active, "
                           "time_created, time_updated FROM credential").fetchall()
        con.close()
        check("one row: openkodo / OpenKodo / active / value {'type':'key','key':...}",
              len(rows) == 1 and rows[0][0].startswith("cred_") and rows[0][1] == "openkodo"
              and rows[0][2] == "OpenKodo" and rows[0][6] == 1
              and json.loads(rows[0][3]) == {"type": "key", "key": KEY}
              and rows[0][4] is None and rows[0][5] is None
              and isinstance(rows[0][7], int) and isinstance(rows[0][8], int), str(rows))
        first_id, first_updated = rows[0][0], rows[0][8]

        problem = openkodo.sync_credential()
        con = sqlite3.connect(db)
        again = con.execute("SELECT id, time_updated FROM credential").fetchall()
        con.close()
        check("second sync with the same key: cached, no rewrite",
              problem is None and again == [(first_id, first_updated)], str(again))

        rotated = "ok-rotated-key-SENTINEL-2b8e"
        write_env_file(path, key=rotated)
        problem = openkodo.sync_credential()
        con = sqlite3.connect(db)
        after = con.execute("SELECT id, value, active, time_updated FROM credential").fetchall()
        con.close()
        check("rotated key updates the same row in place",
              problem is None and len(after) == 1 and after[0][0] == first_id
              and json.loads(after[0][1]) == {"type": "key", "key": rotated}
              and after[0][2] == 1 and after[0][3] >= first_updated
              and rotated not in str(problem), str(after))
        check("sync result string never contains the key", rotated not in str(problem or ""))

    # an existing OpenCode store with another provider's rows is left alone
    db = fresh_store("existing")
    con = sqlite3.connect(db)
    con.execute("INSERT INTO credential VALUES ('cred_other', 'opencode', 'Default', '{}', NULL, NULL, 1, 1, 1)")
    con.commit()
    con.close()
    with env(JOBO_OPENKODO_ENV_FILE=str(path)):
        problem = openkodo.sync_credential()
    con = sqlite3.connect(db)
    ids = [r[0] for r in con.execute("SELECT integration_id FROM credential ORDER BY integration_id")]
    con.close()
    check("existing store keeps its other rows and gains the openkodo row",
          problem is None and set(ids) == {"openkodo", "opencode"}, str(ids))

    # missing key -> error string, no key; unreadable store -> plain error
    with env(JOBO_OPENKODO_ENV_FILE=str(TMP / "absent.env")):
        openkodo.reset_cache()
        problem = openkodo.sync_credential()
        check("missing key: sync returns a plain error naming the setting, no key",
              bool(problem) and "OPENKODO_API_KEY" in problem and KEY not in problem, str(problem))
    with env(JOBO_OPENKODO_ENV_FILE=str(path), JOBO_OPENCODE_DB_PATH=str(TMP)):
        openkodo.reset_cache()
        problem = openkodo.sync_credential()
        check("unusable store path: sync returns a plain error, not an exception",
              bool(problem) and "sign-in store" in problem and KEY not in problem, str(problem))

    # a missing store is never created by jobo (a partial database makes OpenCode refuse to
    # start): with no opencode binary it is a plain error and no file is left behind.
    missing = TMP / "missing-store" / "opencode" / "opencode.db"
    with env(JOBO_OPENKODO_ENV_FILE=str(path), JOBO_OPENCODE_DB_PATH=str(missing),
             JOBO_OPENCODE_BIN=str(TMP / "no-such-opencode")):
        openkodo.reset_cache()
        problem = openkodo.sync_credential()
        check("missing store + no opencode binary: plain error, no partial db created",
              bool(problem) and "sign-in store is missing" in problem and not missing.exists()
              and KEY not in problem, str(problem))
    # an empty sqlite file that OpenCode did not initialize is refused, not patched
    bad = TMP / "not-an-opencode-store.db"
    sqlite3.connect(bad).close()
    with env(JOBO_OPENKODO_ENV_FILE=str(path), JOBO_OPENCODE_DB_PATH=str(bad)):
        openkodo.reset_cache()
        problem = openkodo.sync_credential()
    con = sqlite3.connect(bad)
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    con.close()
    check("existing file with no credential table: plain error, no table created",
          bool(problem) and "sign-in store" in problem and tables == [] and KEY not in problem, str(problem))
    openkodo.reset_cache()


# --- 3. provider config / no key ----------------------------------------------------------


def section_config() -> None:
    print("\n3. OpenCode config: v2 providers block, no key anywhere")
    cfg = openkodo.provider_config()
    prov = cfg.get("providers", {}).get("openkodo", {})
    model = prov.get("models", {}).get("deepseek-v4.1-flash-1214", {})
    variants = [v.get("id") for v in model.get("variants", [])]
    check("providers.openkodo: name, package, baseURL",
          prov.get("name") == "OpenKodo"
          and prov.get("package") == "@opencode/ai/providers/openai-compatible"
          and prov.get("settings", {}).get("baseURL") == "https://api.openkodo.ai/v1", str(prov)[:120])
    check("model: tool_call, capabilities, high/max reasoning variants",
          model.get("tool_call") is True and model.get("capabilities", {}).get("tools") is True
          and model.get("capabilities", {}).get("reasoning", {}).get("effort") == ["high", "max"]
          and variants == ["high", "max"], str(model)[:120])
    blob = json.dumps(cfg)
    check("provider config has no key/apiKey field",
          KEY not in blob and "apiKey" not in blob and "api_key" not in blob.lower(), blob[:100])

    od_cfg = od.build_config(tool_env={"JOBO_TOOL_STATE": "/tmp/s.json"})
    check("apply config has the providers block and the mcp jobo server",
          od_cfg.get("providers", {}).get("openkodo") is not None and "jobo" in od_cfg.get("mcp", {})
          and od_cfg.get("permission") == {"*": "deny", "jobo_*": "allow"})
    triage_cfg = opencode_triage.opencode_config()
    check("triage config has the providers block and deny-all permission",
          triage_cfg.get("providers", {}).get("openkodo") is not None
          and triage_cfg.get("permission") == {"*": "deny"})
    check("neither config contains the key", KEY not in json.dumps(od_cfg) and KEY not in json.dumps(triage_cfg))

    with env(OPENKODO_API_KEY=KEY):
        env_apply = od.process_environment(od_cfg, Path("/tmp/cfg"))
        env_cli = od.cli_environment()
        te = od.tool_environment(cdp_url="http://x:1", job_id=1, resume_path="", cover_path=None,
                                 result_path=Path("/r"), state_path=Path("/s"), log_path=Path("/l"),
                                 guard_file="", source_url="", company="")
    check("OPENKODO_API_KEY is stripped from the opencode process environment",
          "OPENKODO_API_KEY" not in env_apply and KEY not in json.dumps(env_apply))
    check("OPENKODO_API_KEY is stripped from CLI queries too, which carry the provider config",
          "OPENKODO_API_KEY" not in env_cli and KEY not in json.dumps(env_cli)
          and "openkodo" in env_cli.get("OPENCODE_CONFIG_CONTENT", ""))
    check("the tool server environment never carries the key",
          "OPENKODO_API_KEY" not in te and KEY not in json.dumps(te))
    check("STRIPPED_ENV names OPENKODO_API_KEY", "OPENKODO_API_KEY" in od.STRIPPED_ENV)

    # The CLI queries need --standalone: without it opencode ignores the custom provider
    # block, so `auth list` hides openkodo and `models` does not list its model.
    from unittest.mock import patch

    env_file = TMP / "cli.env"
    write_env_file(env_file)
    fresh_store("cli")
    openkodo.reset_cache()
    seen: list[tuple] = []

    def fake_cli(binary, *args):
        seen.append(args)
        if args[:3] == ("--standalone", "auth", "list"):
            return 0, json.dumps([{"id": "openkodo", "connections": [{"type": "credential"}]}])
        if args[:2] == ("--standalone", "models"):
            return 0, model_limits.block_key(model_limits.primary_model()) + "\n"
        return 2, ""

    with env(JOBO_OPENKODO_ENV_FILE=str(env_file)), patch.object(od, "_cli", side_effect=fake_cli):
        a = od.auth_problem("/bin/opencode")
        m = od.model_problem("/bin/opencode")
    check("auth list and models are queried with --standalone (the custom provider is seen)",
          a is None and m is None
          and ("--standalone", "auth", "list", "--format", "json") in seen
          and ("--standalone", "models") in seen, str(seen))


# --- 4. models and thinking ----------------------------------------------------------------


def section_models() -> None:
    print("\n4. step model + thinking resolution")
    base = "openkodo/deepseek-v4.1-flash-1214"
    fb = "opencode-go/deepseek-v4.1-flash"
    keys = ("JOBO_SCORING_MODEL", "JOBO_SCORING_THINKING", "JOBO_LETTER_MODEL", "JOBO_LETTER_THINKING",
            "JOBO_APPLY_MODEL", "JOBO_APPLY_THINKING", "JOBO_APPLY_FALLBACK_MODEL",
            "JOBO_APPLY_FALLBACK_THINKING")
    with env(**{k: None for k in keys}):
        check("default scoring = openkodo base #high", model_limits.step_model("scoring") == f"{base}#high")
        check("default letters = openkodo base #max", model_limits.step_model("letters") == f"{base}#max")
        check("default apply = openkodo base #high", model_limits.step_model("apply") == f"{base}#high"
              and model_limits.primary_model() == f"{base}#high")
        check("default fallback gets the step's thinking (scoring #high, letters #max, apply #high)",
              model_limits.fallback_model("scoring") == f"{fb}#high"
              and model_limits.fallback_model("letters") == f"{fb}#max"
              and model_limits.fallback_model("apply") == f"{fb}#high")
    with env(JOBO_SCORING_MODEL="openkodo/other", JOBO_SCORING_THINKING="max"):
        check("JOBO_SCORING_MODEL + JOBO_SCORING_THINKING override scoring",
              model_limits.step_model("scoring") == "openkodo/other#max")
    with env(JOBO_LETTER_MODEL="openkodo/other#high"):
        check("a model value with #variant keeps it", model_limits.step_model("letters") == "openkodo/other#high")
    with env(JOBO_LETTER_MODEL="openkodo/other#high", JOBO_LETTER_THINKING="max"):
        check("a non-empty *_THINKING overrides an inline #variant",
              model_limits.step_model("letters") == "openkodo/other#max")
    with env(JOBO_SCORING_MODEL="openkodo/other#high", JOBO_SCORING_THINKING=""):
        check("an explicitly empty *_THINKING means no variant",
              model_limits.step_model("scoring") == "openkodo/other")
    with env(JOBO_SCORING_THINKING="low"):
        try:
            model_limits.step_model("scoring")
            bad = ""
        except ValueError as e:
            bad = str(e)
        check("an unknown thinking level is rejected", "not a known thinking level" in bad and "low" in bad, bad)
    with env(JOBO_APPLY_MODEL="openkodo/other#max", JOBO_APPLY_THINKING="high"):
        check("apply thinking env overrides inline variant", model_limits.primary_model() == "openkodo/other#high")
    with env(JOBO_APPLY_FALLBACK_MODEL="opencode-go/other#max"):
        check("fallback keeps its own #variant", model_limits.fallback_model("apply") == "opencode-go/other#max")
    with env(JOBO_APPLY_FALLBACK_MODEL="opencode-go/other", JOBO_APPLY_FALLBACK_THINKING=""):
        check("JOBO_APPLY_FALLBACK_THINKING='' drops the fallback variant",
              model_limits.fallback_model("apply") == "opencode-go/other")
    with env(JOBO_APPLY_FALLBACK_MODEL="opencode-go/other", JOBO_APPLY_FALLBACK_THINKING="max"):
        check("JOBO_APPLY_FALLBACK_THINKING sets the fallback variant",
              model_limits.fallback_model("apply") == "opencode-go/other#max")
    with env(JOBO_SCORING_THINKING="max"):
        check("fallback follows the step's thinking env",
              model_limits.fallback_model("scoring") == f"{fb}#max")
    check("block key strips the thinking variant",
          model_limits.block_key(f"{base}#high") == base
          and model_limits.block_key(f"{fb}#max") == fb)
    check("short names: OpenKodo, DeepSeek, and old stored ids still read nicely",
          model_limits.short_name(f"{base}#high") == "OpenKodo"
          and model_limits.short_name(fb) == "DeepSeek"
          and model_limits.short_name("claude/sonnet") == "Sonnet"
          and model_limits.short_name("claude-agent/sonnet") == "Sonnet"
          and model_limits.short_name("claude/opus") == "Opus"
          and model_limits.short_name("claude/haiku") == "Haiku"
          and model_limits.short_name("claude/whatever") == "Claude",
          str([model_limits.short_name(x) for x in (f"{base}#high", fb, "claude/sonnet", "claude-agent/sonnet")]))


# --- 5. error classification and reset times ---------------------------------------------


def section_events() -> None:
    print("\n5. unavailable event classification, reset times, block file")
    for etype in ("provider.quota", "provider.go-limit", "provider.free-limit", "provider.auth",
                  "provider.internal", "provider.transport"):
        report = od.RunReport(model="openkodo/deepseek-v4.1-flash-1214#high")
        od.apply_event(report, {"type": "error", "error": {"type": etype, "message": "x"}})
        check(f"apply_event: error {etype} is unavailable", report.limit_hit and report.error_type == etype)
    report = od.RunReport(model="openkodo/deepseek-v4.1-flash-1214#high")
    od.apply_event(report, {"type": "error", "error": {"type": "provider.rate-limit", "message": "slow",
                                                       "retryAfterMs": 300000}})
    check("apply_event: a long rate-limit error is unavailable", report.limit_hit)
    report = od.RunReport(model="openkodo/deepseek-v4.1-flash-1214#high")
    short_err = {"type": "provider.rate-limit", "message": "Concurrency limit reached", "status": 429,
                 "retryAfterMs": 1000, "response": {"body": json.dumps({"error": {"code": "concurrency_limit"}})}}
    od.apply_event(report, {"type": "error", "error": short_err})
    check("apply_event: a short rate-limit error is busy, not a usage limit",
          report.rate_busy and not report.limit_hit, str(report.limit_reason))
    for etype in ("provider.internal", "provider.transport"):
        report = od.RunReport(model="openkodo/deepseek-v4.1-flash-1214#high")
        ev = {"type": "retry", "error": {"type": etype, "message": "x", "retryAfterMs": 40000}}
        for _ in range(3):
            od.apply_event(report, ev)
        check(f"apply_event: three retry events ({etype}) are unavailable with the reset time",
              report.limit_hit and report.limit_until is not None
              and abs((report.limit_until - datetime.now(timezone.utc)).total_seconds() - 40) < 5,
              str(report.limit_until))
    report = od.RunReport(model="openkodo/deepseek-v4.1-flash-1214#high")
    ev = {"type": "retry", "error": {"type": "provider.rate-limit", "message": "slow", "retryAfterMs": 300000}}
    for _ in range(3):
        od.apply_event(report, ev)
    check("apply_event: three long rate-limit retry events are unavailable with the reset time",
          report.limit_hit and report.limit_until is not None, str(report.limit_until))
    report = od.RunReport(model="openkodo/deepseek-v4.1-flash-1214#high")
    ev_short = {"type": "retry", "error": short_err}
    for _ in range(2):
        od.apply_event(report, ev_short)
    check("apply_event: one or two short 429 retries are busy but not stopped yet",
          not report.limit_hit and not report.rate_busy)
    od.apply_event(report, ev_short)
    check("apply_event: three short 429 retries set rate_busy (not a usage limit)",
          report.rate_busy and not report.limit_hit, str(report.limit_reason))
    report = od.RunReport(model="openkodo/deepseek-v4.1-flash-1214#high")
    od.apply_event(report, {"type": "retry", "error": {"type": "provider.internal", "message": "one blip"}})
    check("apply_event: one transient retry is not a limit", not report.limit_hit, str(report.limit_reason))
    od.apply_event(report, {"type": "text", "part": {"text": "still working"}})
    od.apply_event(report, {"type": "retry", "error": {"type": "provider.internal", "message": "one blip"}})
    check("apply_event: progress between retries resets the streak", not report.limit_hit)
    report = od.RunReport(model="openkodo/deepseek-v4.1-flash-1214#high")
    od.apply_event(report, {"type": "error", "error": {"type": "provider.no-route", "message": "no route"}})
    check("provider.no-route is not an unavailable limit", not report.limit_hit)
    for etype in ("provider.quota", "provider.go-limit", "provider.free-limit", "provider.auth",
                  "provider.rate-limit", "provider.internal", "provider.transport"):
        check(f"is_unavailable_error({etype})", model_limits.is_unavailable_error(etype))
    check("is_unavailable_error(no-route/unknown) is False",
          not model_limits.is_unavailable_error("provider.no-route")
          and not model_limits.is_unavailable_error("provider.unknown"))
    for label, error, short in (
            ("concurrency_limit body", {"type": "provider.rate-limit", "message": "slow", "status": 429,
                                        "response": {"body": json.dumps({"error": {"code": "concurrency_limit"}})}}, True),
            ("short retryAfterMs", {"type": "provider.rate-limit", "message": "slow", "status": 429,
                                    "retryAfterMs": 30000}, True),
            ("retry-after 300 s in body", {"type": "provider.rate-limit", "message": "slow", "status": 429,
                                           "response": {"body": json.dumps({"headers": {"retry-after": "300"}})}}, False),
            ("resets in 39m in message", {"type": "provider.rate-limit", "message": "Rate limit (resets in 39m)",
                                          "status": 429}, False),
            ("insufficient credits", {"type": "provider.rate-limit", "message": "Insufficient credits",
                                      "status": 429}, False),
            ("payment required", {"type": "provider.rate-limit", "message": "Payment required",
                                  "status": 429}, False),
            ("nested error.message resets in 39m", {"type": "provider.rate-limit", "message": "slow", "status": 429,
                                                    "response": {"body": json.dumps(
                                                        {"error": {"message": "Rate limit (resets in 39m)"}})}}, False),
            ("raw HTTP retry-after 300", {"type": "provider.rate-limit", "message": "slow", "status": 429,
                                          "response": {"body": "HTTP 429\r\nretry-after: 300\r\n"}}, False),
            ("usage limit wording", {"type": "provider.rate-limit",
                                     "message": "You exceeded your current quota: usage limit reached",
                                     "status": 429, "retryAfterMs": 1000}, False)):
        check(f"is_short_rate_limit: {label} -> {short}",
              model_limits.is_short_rate_limit(error) is short, str(error)[:90])

    now = datetime(2026, 12, 22, 6, 0, tzinfo=timezone.utc)
    check("reset: retryAfterMs", model_limits.reset_from_error({"retryAfterMs": 41000}, now)
          == now + timedelta(seconds=41))
    check("reset: retry-after header in the body string",
          model_limits.reset_from_error({"response": {"body": json.dumps({"headers": {"retry-after": "2289"}})}}, now)
          == now + timedelta(seconds=2289))
    check("reset: resets in 39m in the message",
          model_limits.reset_from_error({"message": "limit (resets in 39m)"}, now) == now + timedelta(minutes=39))

    # wording of the outcome for each unavailable kind
    words = {}
    for etype, needle in (("provider.auth", "refused the credentials"),
                          ("provider.rate-limit", "rate limited"),
                          ("provider.internal", "internal error"),
                          ("provider.transport", "could not be reached"),
                          ("provider.quota", "out of usage")):
        report = od.RunReport(model="openkodo/deepseek-v4.1-flash-1214#high", limit_reason="why",
                              error_type=etype, ended="eof")
        out = od.outcome_from_report(report, base_budget=10, timeout_sec=60)
        words[etype] = needle in out.detail
        check(f"outcome wording for {etype}: says {needle!r}", words[etype], out.detail)

    # block file: keyed by base model; legacy file still read
    state = fresh_state("block")
    until = model_limits.block_model("openkodo/deepseek-v4.1-flash-1214#high", "test", seconds=600)
    data = json.loads((state / model_limits.BLOCKED_FILE).read_text())
    check("block file is model_blocked_until, keyed without the variant",
          model_limits.BLOCKED_FILE == "model_blocked_until"
          and list(data["models"]) == ["openkodo/deepseek-v4.1-flash-1214"]
          and until > datetime.now(timezone.utc), str(data))
    check("blocked_until sees the block from the full model id and from the base",
          model_limits.blocked_until("openkodo/deepseek-v4.1-flash-1214#max") is not None
          and model_limits.blocked_until("openkodo/deepseek-v4.1-flash-1214") is not None)
    legacy = fresh_state("legacy")
    past = datetime.now(timezone.utc) + timedelta(minutes=30)
    (legacy / model_limits.LEGACY_BLOCKED_FILE).write_text(json.dumps(
        {"models": {"claude-agent/sonnet": {"until": past.isoformat(), "reason": "old"}}}))
    check("legacy claude_blocked_until is read when the new file is absent",
          model_limits.blocked_until("claude-agent/sonnet") is not None)


# --- 6. triage switch through the real opencode_triage + llm -------------------------------


class FakeProc:
    """Stands in for opencode_triage's started process: replays stdout lines, records kill."""

    def __init__(self, events: list[dict]):
        self.pid = 0
        self.stdout = iter([json.dumps(e) + "\n" for e in events])
        self.stderr = iter([])
        self.stdin = io.StringIO()
        self.killed = False
        self.returncode = 0

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True


def valid_answer(score: int = 4) -> dict:
    return {"type": "text", "part": {"text": json.dumps(
        {"fit_score": score, "reasoning": "good fit", "highlighted_project_names": []})}}


def run_switch(tag: str, primary_events: list[dict], fallback_events: list[dict] | None,
               *, purpose: str = "scoring", env_extra: dict | None = None, remove_key: bool = False):
    state = fresh_state(tag)
    env_file = TMP / f"switch-{tag}.env"
    write_env_file(env_file, key=None if remove_key else KEY)
    db = fresh_store(f"switch-{tag}")
    openkodo.reset_cache()
    calls, procs, sleeps = [], [], []

    def fake_start(cmd, *, env, cwd):
        calls.append(cmd)
        model = cmd[cmd.index("-m") + 1]
        if model.startswith("opencode-go/") and fallback_events is not None:
            events = fallback_events
        elif model.startswith("openkodo/"):
            events = primary_events
        else:
            events = fallback_events if fallback_events is not None else primary_events
        proc = FakeProc(events)
        procs.append(proc)
        return proc

    fake_time = SimpleNamespace(sleep=lambda s: sleeps.append(s), monotonic=__import__("time").monotonic)
    saved = (opencode_triage.start_process, opencode_triage.time)
    opencode_triage.start_process = fake_start
    opencode_triage.time = fake_time
    overrides = {
        "JOBO_OPENKODO_ENV_FILE": str(env_file), "JOBO_OPENCODE_DB_PATH": str(db),
        "JOBO_OPENCODE_BIN": sys.executable, "JOBO_OPENCODE_STATE_DIR": str(state),
        **(env_extra or {}),
    }
    old_env = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        try:
            res = llm.structured_call(system_instruction="SYS", user_text="USER",
                                      response_model=FitDecisionOutput, purpose=purpose)
            err = None
        except BaseException as e:  # noqa: BLE001
            res, err = None, e
    finally:
        opencode_triage.start_process, opencode_triage.time = saved
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return res, err, calls, procs, sleeps, state, db


def section_triage_switch() -> None:
    print("\n6. triage: unavailable primary -> backup, no retry; both out stops")
    base = "openkodo/deepseek-v4.1-flash-1214"
    fb = "opencode-go/deepseek-v4.1-flash"
    cases = [
        ("402 quota", [{"type": "error", "error": {"type": "provider.quota", "status": 402, "message": "payment required"}}]),
        ("401 auth", [{"type": "error", "error": {"type": "provider.auth", "status": 401, "message": "invalid key"}}]),
        ("403 auth", [{"type": "error", "error": {"type": "provider.auth", "status": 403, "message": "forbidden"}}]),
        ("429 rate-limit (long)", [{"type": "retry", "error": {"type": "provider.rate-limit", "message": "slow down",
                                                       "retryAfterMs": 300000}}] * 3),
        ("500 internal", [{"type": "retry", "error": {"type": "provider.internal", "message": "server error",
                                                     "retryAfterMs": 10000}}] * 3),
        ("transport", [{"type": "retry", "error": {"type": "provider.transport", "message": "connection refused"}}] * 3),
    ]
    for i, (label, primary_events) in enumerate(cases):
        res, err, calls, procs, sleeps, state, db = run_switch(
            f"sw{i}", primary_events, [valid_answer()])
        models = [c[c.index("-m") + 1] for c in calls]
        check(f"{label}: same call answered by the backup, recorded with its variant",
              err is None and res is not None and res.model == f"{fb}#high"
              and res.value.fit_score == 4, f"{res!r} {err!r}")
        check(f"{label}: primary tried once, backup once, commands carry #high",
              models == [f"{base}#high", f"{fb}#high"] and len(sleeps) == 0, str(models))
        check(f"{label}: primary process killed, no retry; blocked under the base id only",
              procs[0].killed and model_limits.blocked_until(base) is not None
              and model_limits.blocked_until(f"{base}#max") is not None
              and not any("#" in k for k in json.loads((state / model_limits.BLOCKED_FILE).read_text())["models"]),
              str(json.loads((state / model_limits.BLOCKED_FILE).read_text()))[:120])
        check(f"{label}: limit event logged for stage triage with the full model id", any(
            e["model"] == f"{base}#high" and e["stage"] == "triage" for e in model_limits.read_events()))

    # letters use the #max variant on both models
    res, err, calls, procs, sleeps, state, db = run_switch(
        "letters", [{"type": "error", "error": {"type": "provider.quota", "message": "out"}}],
        [valid_answer()], purpose="letters")
    models = [c[c.index("-m") + 1] for c in calls]
    check("letters: primary and backup use the #max thinking variant",
          err is None and res is not None and models == [f"{base}#max", f"{fb}#max"], str(models))

    # backup also unavailable -> ModelsOutOfUsage, no retry
    res, err, calls, procs, sleeps, state, db = run_switch(
        "both", [{"type": "error", "error": {"type": "provider.quota", "message": "out"}}],
        [{"type": "retry", "error": {"type": "provider.rate-limit", "message": "slow", "retryAfterMs": 300000}}] * 3)
    models = [c[c.index("-m") + 1] for c in calls]
    check("both unavailable: ModelsOutOfUsage, one call each, never retried",
          isinstance(err, llm.ModelsOutOfUsage) and len(calls) == 2 and not sleeps
          and models == [f"{base}#high", f"{fb}#high"], f"{err!r} {models}")
    check("both unavailable: both base keys blocked",
          model_limits.blocked_until(base) is not None and model_limits.blocked_until(fb) is not None)

    # missing OpenKodo key: primary treated unavailable without running opencode
    res, err, calls, procs, sleeps, state, db = run_switch(
        "nokey", [valid_answer()], [valid_answer()], remove_key=True)
    models = [c[c.index("-m") + 1] for c in calls]
    check("missing key: opencode never started for the primary, backup answers",
          err is None and res is not None and res.model == f"{fb}#high" and models == [f"{fb}#high"],
          f"{err!r} {models}")
    check("missing key: primary not blocked, no key text in the block reason",
          model_limits.blocked_until(base) is None
          and (not (state / model_limits.BLOCKED_FILE).exists()
               or KEY not in (state / model_limits.BLOCKED_FILE).read_text()))

    # provider.no-route is not a limit: retried as an ordinary failure, no backup call
    res, err, calls, procs, sleeps, state, db = run_switch(
        "noroute", [{"type": "error", "error": {"type": "provider.no-route", "message": "no route"}}] * 3, None)
    check("provider.no-route: not a limit, retried 3 times on the primary, nothing blocked",
          isinstance(err, RuntimeError) and not isinstance(err, llm.ModelsOutOfUsage)
          and len(calls) == 3 and model_limits.blocked_until(base) is None,
          f"{type(err).__name__} calls={len(calls)}")
    check("provider.no-route: sleeps between retries", len(sleeps) == 2, str(sleeps))


# --- 7. real opencode + fake provider: thinking level in the request body (opt-in) ---------


def section_real_thinking() -> int:
    print("\n7. real opencode + fake provider: reasoning_effort per step (opt-in)")
    binary = od.opencode_binary()
    if not binary:
        print("  SKIPPED: opencode is not installed")
        return 1
    if os.environ.get("JOBO_HOST_HOME"):
        print("  SKIPPED: running under the isolated regression harness (no real opencode process)")
        return 1
    import subprocess  # noqa: PLC0415

    import opencode_fake_provider as fakeprov  # noqa: PLC0415

    scenario = lambda ctx: ("text", json.dumps(  # noqa: E731
        {"fit_score": 4, "reasoning": "fake", "highlighted_project_names": []}))
    fake = fakeprov.Fake({"primary": scenario, "fallback": scenario}, TMP / "fake_reqs")
    real_config = opencode_triage.opencode_config

    def config():
        cfg = real_config()
        providers = dict(cfg.get("providers") or {})
        providers.update(fake.provider_block()["providers"])
        cfg["providers"] = providers
        return cfg

    saved = opencode_triage.opencode_config
    opencode_triage.opencode_config = config
    state = fresh_state("real")
    env_file = TMP / "real.env"
    write_env_file(env_file)
    db = fresh_store("real")
    openkodo.reset_cache()
    try:
        with env(JOBO_OPENKODO_ENV_FILE=str(env_file), JOBO_OPENCODE_DB_PATH=str(db),
                 JOBO_OPENCODE_BIN=binary, JOBO_OPENCODE_STATE_DIR=str(state),
                 JOBO_SCORING_MODEL="fake/primary", JOBO_LETTER_MODEL="fake/primary",
                 JOBO_APPLY_MODEL="fake/primary", JOBO_APPLY_FALLBACK_MODEL="fake/fallback",
                 JOBO_OPENCODE_TRIAGE_TIMEOUT_SEC="90"):
            for step, want in (("scoring", "high"), ("letters", "max"), ("apply", "high")):
                model = model_limits.step_model(step)
                try:
                    out = opencode_triage.generate_structured(
                        system_instruction="Reply with JSON.", user_text="hello",
                        response_model=FitDecisionOutput, model=model)
                    ok = out.fit_score == 4
                except Exception as e:  # noqa: BLE001
                    ok = False
                    print(f"    {step} call failed: {e!r}")
                reqs = sorted((TMP / "fake_reqs").glob("req_*.json"))
                body = json.loads(reqs[-1].read_text()) if reqs else {}
                check(f"real opencode: {step} ({model}) sends reasoning_effort={want!r}",
                      ok and body.get("reasoning_effort") == want,
                      f"body reasoning_effort={body.get('reasoning_effort')!r} model={body.get('model')!r}")
            # The apply stage builds its own config/command; drive the real CLI with that config
            # and the apply step's model (fake/primary#high) and read the request body it sends.
            apply_cfg = od.build_config(tool_env={}, command=["/bin/false"])
            apply_providers = dict(apply_cfg.get("providers") or {})
            apply_providers.update(fake.provider_block()["providers"])
            apply_cfg["providers"] = apply_providers
            apply_env = od.process_environment(apply_cfg, TMP / "apply_cfg")
            apply_model = model_limits.step_model("apply")
            proc = subprocess.run(od.build_command(binary, apply_model, "hello"), cwd=TMP,
                                  env=apply_env, capture_output=True, text=True, timeout=90)
            reqs = sorted((TMP / "fake_reqs").glob("req_*.json"))
            body = json.loads(reqs[-1].read_text()) if reqs else {}
            check(f"real opencode: apply ({apply_model}) sends reasoning_effort='high'",
                  apply_model == "fake/primary#high" and body.get("reasoning_effort") == "high"
                  and body.get("model") == "primary",
                  f"rc={proc.returncode} reasoning_effort={body.get('reasoning_effort')!r} "
                  f"model={body.get('model')!r}")
            # OpenCode sends the first model request about 1.6 s after starting the MCP server,
            # without the tools if it has not answered by then: the tool server's imports are
            # made to take 5 s here and the jobo tools must still be in that request.
            probe = [sys.executable, str(REPO / "scripts" / "mcp_startup_probe.py"), "serve", "5",
                     "--job-state", str(TMP / "slow.state.json")]
            slow_cfg = od.build_config(tool_env={}, command=probe)
            slow_cfg["providers"] = apply_providers
            before = set((TMP / "fake_reqs").glob("req_*.json"))
            subprocess.run(od.build_command(binary, apply_model, "hello"), cwd=TMP,
                           env=od.process_environment(slow_cfg, TMP / "apply_cfg"), capture_output=True,
                           text=True, timeout=90)
            new = sorted(set((TMP / "fake_reqs").glob("req_*.json")) - before)
            # OpenCode also sends a title-writing request, which never has tools.
            agent = [b for b in (json.loads(f.read_text()) for f in new)
                     if "You name conversations" not in str((b.get("messages") or [{}])[0].get("content"))]
            names = [t.get("function", {}).get("name", "") for t in (agent[0].get("tools") or [] if agent else [])]
            check("real opencode: the first agent request carries the jobo tools (tool server imports take 5 s)",
                  "jobo_finish" in names and "jobo_view_page" in names, f"{len(names)} tools {names[:3]}")
            # Fresh OpenCode data dir: jobo must let OpenCode create its own full schema, never
            # a partial credential-only database (OpenCode refuses to start on one).
            xdg = TMP / "real_xdg"
            xdg.mkdir(parents=True, exist_ok=True)
            saved_db = os.environ.pop("JOBO_OPENCODE_DB_PATH", None)
            try:
                openkodo.reset_cache()
                with env(JOBO_OPENKODO_ENV_FILE=str(env_file), XDG_DATA_HOME=str(xdg),
                         JOBO_OPENCODE_BIN=binary):
                    prob = openkodo.sync_credential()
                fresh_db = xdg / "opencode" / "opencode.db"
                tables = set()
                if fresh_db.exists():
                    con = sqlite3.connect(fresh_db)
                    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    rows = con.execute("SELECT integration_id, active FROM credential").fetchall()
                    con.close()
                else:
                    rows = []
                proc = subprocess.run(
                    [binary, "--standalone", "auth", "list", "--format", "json"],
                    cwd=TMP, env={**os.environ, "XDG_DATA_HOME": str(xdg), "NO_COLOR": "1"},
                    capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
                check("real opencode: fresh data dir gets OpenCode's own full schema and the key; "
                      "`opencode auth list` still starts",
                      prob is None and fresh_db.exists() and {"session_v2", "credential"} <= tables
                      and rows == [("openkodo", 1)] and proc.returncode == 0,
                      f"prob={prob!r} tables={len(tables)} rows={rows} rc={proc.returncode}")
                # 8 concurrent first runs on another fresh data dir: the file lock serialises
                # store creation so nobody sees an unmigrated database.
                import threading
                xdg2 = TMP / "real_xdg_race"
                xdg2.mkdir(parents=True, exist_ok=True)
                probs: list[str | None] = []
                with env(JOBO_OPENKODO_ENV_FILE=str(env_file), XDG_DATA_HOME=str(xdg2),
                         JOBO_OPENCODE_BIN=binary):
                    openkodo.reset_cache()

                    def run_sync():
                        probs.append(openkodo.sync_credential())

                    threads = [threading.Thread(target=run_sync) for _ in range(8)]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join()
                race_db = xdg2 / "opencode" / "opencode.db"
                nrows = 0
                if race_db.exists():
                    con = sqlite3.connect(race_db)
                    nrows = con.execute("SELECT COUNT(*) FROM credential WHERE integration_id='openkodo'").fetchone()[0]
                    con.close()
                check("real opencode: 8 concurrent first runs create one store and one key row, no errors",
                      len(probs) == 8 and all(p is None for p in probs) and nrows == 1,
                      f"probs={[p for p in probs if p]} rows={nrows}")
            finally:
                if saved_db is not None:
                    os.environ["JOBO_OPENCODE_DB_PATH"] = saved_db
                openkodo.reset_cache()
    finally:
        opencode_triage.opencode_config = saved
        fake.close()
    return 0


def main() -> int:
    try:
        section_key()
        section_credential()
        section_config()
        section_models()
        section_events()
        section_triage_switch()
        skipped = section_real_thinking()
    finally:
        openkodo.reset_cache()
        shutil.rmtree(TMP, ignore_errors=True)
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} passed")
    if passed != len(results):
        print("Failures:")
        for label, ok, note in results:
            if not ok:
                print(f"  {label}: {note}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
