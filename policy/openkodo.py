"""OpenKodo's API key and OpenCode's own sign-in store, shared by triage, apply and doctor.

The key lives outside the repo in a private env file: ``OPENKODO_API_KEY=...`` in
``~/.hermes/.env`` by default (override the file with ``JOBO_OPENKODO_ENV_FILE``). It is read
in Python only: never printed, never logged, never put on a command line or in a config, and
stripped from the environment of every process jobo starts for the model.

OpenCode (2.6+) keeps its sign-ins in a SQLite table ``credential`` inside
``$XDG_DATA_HOME/opencode/opencode.db`` (default ``~/.local/share/opencode/opencode.db``;
override for tests with ``JOBO_OPENCODE_DB_PATH``). Before an OpenKodo model runs, jobo makes
sure that store holds the key as the ``openkodo`` integration (one row, inserted once or
updated when the key changed), so OpenCode itself resolves the credential and jobo never has
to hand it over on the command line or in the process environment.

The custom provider is described with OpenCode's v2 top-level ``providers`` block. It carries
no key: the stored credential is the only place OpenCode reads it from.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

PROVIDER_ID = "openkodo"
DEFAULT_MODEL_SLUG = "deepseek-v4.1-flash-1214"
ENV_KEY = "OPENKODO_API_KEY"
ENV_FILE_OVERRIDE = "JOBO_OPENKODO_ENV_FILE"
DB_PATH_OVERRIDE = "JOBO_OPENCODE_DB_PATH"
DEFAULT_ENV_FILE = ("~/.hermes/.env",)

# The verified v2 provider block for OpenKodo's OpenAI-compatible chat completions endpoint.
# Variants become `-m openkodo/<model>#high|max`; no secret goes in here.
_PROVIDER = {
    "name": "OpenKodo",
    "package": "@opencode/ai/providers/openai-compatible",
    "settings": {"baseURL": "https://api.openkodo.ai/v1"},
    "models": {
        DEFAULT_MODEL_SLUG: {
            "name": "DeepSeek V4.1 Flash 1214",
            "tool_call": True,
            "capabilities": {
                "tools": True,
                "input": ["text", "image"],
                "output": ["text"],
                "reasoning": {"supported": True, "effort": ["high", "max"]},
            },
            "variants": [
                {"id": "high", "settings": {"reasoningEffort": "high"}},
                {"id": "max", "settings": {"reasoningEffort": "max"}},
            ],
        }
    },
}


def provider_config() -> dict:
    """The top-level ``providers`` block for OPENCODE_CONFIG_CONTENT (a fresh copy)."""
    return {"providers": {PROVIDER_ID: json.loads(json.dumps(_PROVIDER))}}


def cli_config() -> dict:
    """A minimal OpenCode config for `opencode auth list` / `opencode models`: the provider
    block only, so the custom provider (and its stored credential) is listed."""
    return {"$schema": "https://opencode.ai/config.json", **provider_config()}


def env_file_path() -> Path:
    raw = os.environ.get(ENV_FILE_OVERRIDE, "").strip()
    return Path(raw).expanduser() if raw else Path(DEFAULT_ENV_FILE[0]).expanduser()


def db_path() -> Path:
    raw = os.environ.get(DB_PATH_OVERRIDE, "").strip()
    if raw:
        return Path(raw).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "opencode" / "opencode.db"


def parse_env_text(text: str) -> dict[str, str]:
    """KEY=VALUE lines of a dotenv-style file (comments and blank lines skipped; a leading
    `export ` and matching quotes around a value are accepted)."""
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, value = s.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            out[key] = value
    return out


def read_key() -> str | None:
    """The OpenKodo API key from the env file, or None when the file or the line is missing."""
    try:
        text = env_file_path().read_text(encoding="utf-8")
    except OSError:
        return None
    key = parse_env_text(text).get(ENV_KEY, "").strip()
    return key or None


def key_problem() -> str | None:
    """Why there is no usable key (never the key itself), or None."""
    path = env_file_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        return f"cannot read {path} ({e.strerror or 'unreadable'}); put {ENV_KEY}=... in it"
    key = parse_env_text(text).get(ENV_KEY, "").strip()
    if not key:
        return f"no {ENV_KEY} in {path}; add {ENV_KEY}=... there"
    return None


# key + db path -> the key already stored successfully. One sync per process (and again only
# when the key is rotated). The key stays in memory only; it is never logged or returned.
_synced: dict[tuple[str, str], str] = {}


def reset_cache() -> None:
    """Forget which keys were stored (tests switch temp stores and keys)."""
    _synced.clear()


def _value_for(key: str) -> str:
    return json.dumps({"type": "key", "key": key}, separators=(",", ":"))


def _same_key(value: str | None, key: str) -> bool:
    try:
        data = json.loads(value or "")
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("type") == "key" and data.get("key") == key


def _now_ms() -> int:
    return int(time.time() * 1000)


def _opencode_binary() -> str | None:
    explicit = os.environ.get("JOBO_OPENCODE_BIN", "").strip()
    if explicit:
        return explicit if Path(explicit).exists() else None
    found = shutil.which("opencode")
    if found:
        return found
    home = Path.home() / ".opencode" / "bin" / "opencode"
    return str(home) if home.exists() else None


def _init_store(db: Path) -> str | None:
    """Let OpenCode create its own sign-in database and schema, never creating a partial one.

    OpenCode refuses to start on a database that has only a credential table (it says the
    database is not empty and has no session table), so when the store is missing we run
    `opencode --standalone auth list` once with XDG_DATA_HOME pointed at the store's parent
    and let OpenCode migrate it. A plain error string (never the key) or None.
    """
    binary = _opencode_binary()
    if not binary:
        return (f"OpenCode's sign-in store is missing at {db} and the opencode binary was not found; "
                "install OpenCode (or set JOBO_OPENCODE_BIN) and run `opencode auth list` once")
    if not (db.name == "opencode.db" and db.parent.name == "opencode"):
        return (f"OpenCode's sign-in store is missing at {db}; it can only be created by OpenCode "
                "itself (run `opencode auth list` once, or point JOBO_OPENCODE_DB_PATH at "
                "XDG_DATA_HOME/opencode/opencode.db)")
    try:
        db.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return f"cannot create OpenCode's data directory {db.parent}: {e.strerror or e}"
    env = dict(os.environ)
    for name in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_CONTENT", "OPENCODE_CONFIG_DIR",
                 ENV_KEY, "JOBO_OPENCODE_DB_PATH"):
        env.pop(name, None)
    env["XDG_DATA_HOME"] = str(db.parent.parent)
    env["NO_COLOR"] = "1"
    try:
        with tempfile.TemporaryDirectory(prefix="jobo-opencode-init-") as cwd:
            proc = subprocess.run(
                [binary, "--standalone", "auth", "list", "--format", "json"],
                cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
            )
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"cannot initialize OpenCode's sign-in store at {db}: {e}"
    if not db.exists():
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        tail = detail[-1][:160] if detail else f"exit {proc.returncode}"
        return f"OpenCode did not create its sign-in store at {db} ({tail})"
    try:
        os.chmod(db, 0o600)
    except OSError:
        pass
    return None


def sync_credential() -> str | None:
    """Make sure OpenCode's sign-in store holds the OpenKodo key; a plain error string or None.

    Never includes the key. If the store does not exist, OpenCode is run once to create its own
    database and schema (jobo never creates a partial database or table). Inserts a row when the
    integration is missing, updates the stored value (and active flag) when the key changed, in
    one transaction with a busy timeout.
    """
    problem = key_problem()
    if problem:
        return problem
    key = read_key() or ""
    db = db_path()
    cache_key = (str(env_file_path()), str(db))
    if _synced.get(cache_key) == key:
        return None
    # One process at a time may create/migrate the store or write the row: concurrent first
    # runs otherwise see an empty database OpenCode has not migrated yet.
    try:
        db.parent.mkdir(parents=True, exist_ok=True)
        lock_fh = open(f"{db}.lock", "a+", encoding="utf-8")
    except OSError as e:
        return f"cannot create OpenCode's sign-in store at {db}: {e.strerror or e}"
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        if _synced.get(cache_key) == key:
            return None
        if not db.exists():
            problem = _init_store(db)
            if problem:
                return problem
        try:
            con = sqlite3.connect(str(db), timeout=10)
            try:
                con.execute("PRAGMA busy_timeout = 10000")
                with con:
                    row = con.execute(
                        "SELECT id, value, active FROM `credential` WHERE integration_id = ? "
                        "ORDER BY active DESC, time_updated DESC LIMIT 1",
                        (PROVIDER_ID,),
                    ).fetchone()
                    now = _now_ms()
                    if row is None:
                        con.execute(
                            "INSERT INTO `credential` (id, integration_id, label, value, connector_id, "
                            "method_id, active, time_created, time_updated) VALUES (?, ?, ?, ?, NULL, NULL, 1, ?, ?)",
                            (f"cred_{secrets.token_urlsafe(16)}", PROVIDER_ID, "OpenKodo", _value_for(key), now, now),
                        )
                    elif not (_same_key(row[1], key) and int(row[2] or 0) == 1):
                        con.execute(
                            "UPDATE `credential` SET value = ?, active = 1, label = ?, time_updated = ? "
                            "WHERE id = ?",
                            (_value_for(key), "OpenKodo", now, row[0]),
                        )
            finally:
                con.close()
        except sqlite3.Error as e:
            return f"cannot update OpenCode's sign-in store at {db}: {e}"
        except OSError as e:
            return f"cannot create OpenCode's sign-in store at {db}: {e.strerror or e}"
        _synced[cache_key] = key
        return None
    finally:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
        finally:
            lock_fh.close()
