"""Test support for everything that touches Bitwarden: a stub vault and a hard guard.

The real `bw` is never run by any test. Importing this module:
  * points JOBO_BW_BIN at scripts/fake_bw.py, clears BW_SESSION, and points the session file and
    the lock file at nonexistent / throwaway paths;
  * installs a tripwire on subprocess: any attempt to start the real `bw` binary (found on PATH
    or anywhere that resolves to it) aborts the test process at once.

`Vault` is a stub vault in a temp dir (vault.json + argv.log) for scripts/fake_bw.py:

    vault.json  {"state": "unlocked" | "locked" | "unauthenticated",
                 "session_token": "<token BW_SESSION must equal>",
                 "items": [<bw item JSON>...], "next_id": 1,
                 "folders": [{"object": "folder", "id": "folder-jobo", "name": "jobo"}], "next_folder_id": 1,
                 "sleep_sec": 0.0,            # every invocation sleeps this long (concurrency tests)
                 "fail_commands": ["edit"],   # these commands exit 1 (save-fails tests)
                 "premium": true,             # false: `list --archived` is silently ignored (bw: no Premium)
                 "ignore_filters": false}     # true: `--folderid` selects everything (bw ORs it with other filters)
    argv.log    one JSON object per invocation: {"argv": [...], "stdin_bytes": N, "has_session": bool,
                                                  "overlap": bool}  (overlap: another invocation was running)

The stub follows real bw 2026.11.2 where jobo depends on it: `--search` matches name / username / URI host /
notes / id prefix (never the URI path), a search plus a filter is AND, the state filter (archived or not) applies to
every list and is ANDed with --folderid (two of folderid/organizationid/collectionid would be OR), `--archived` is
ignored when the account has no Premium, and `edit item` ignores any sent passwordHistory and
appends the old password itself (keeping five). Items live in the folder "jobo" (JOBO_FOLDER_ID) by default.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
JOBO_FOLDER_ID = "folder-jobo"
ARCHIVED_DATE = "2026-01-02T03:04:05.000Z"
FAKE_BW = REPO / "scripts" / "fake_bw.py"
_REAL = shutil.which("bw")
REAL_BW = os.path.realpath(_REAL) if _REAL else ""
_STATE: dict = {"tmp": None, "armed": False}


def _is_real_bw(arg0) -> bool:
    if not REAL_BW or not isinstance(arg0, (str, os.PathLike)):
        return False
    text = os.fspath(arg0)
    found = text if os.sep in text else (shutil.which(text) or "")
    return bool(found) and os.path.realpath(found) == REAL_BW


def assert_stub(binary: str | os.PathLike) -> None:
    """Abort unless `binary` is the stub (and in particular not the real bw)."""
    if _is_real_bw(binary) or os.path.realpath(str(binary)) != os.path.realpath(str(FAKE_BW)):
        sys.stderr.write(f"ABORT: {binary!r} is not the stub bw ({FAKE_BW}); tests never touch the real vault\n")
        os._exit(97)


def _install_tripwire() -> None:
    if _STATE["armed"]:
        return
    _STATE["armed"] = True
    real_run, real_init = subprocess.run, subprocess.Popen.__init__

    def check(args) -> None:
        first = args if isinstance(args, (str, os.PathLike)) else (args[0] if args else "")
        if _is_real_bw(first):
            sys.stderr.write("ABORT: a test tried to run the REAL Bitwarden CLI\n")
            os._exit(97)

    def run(args, *a, **kw):
        check(args)
        return real_run(args, *a, **kw)

    def init(self, args, *a, **kw):
        check(args)
        return real_init(self, args, *a, **kw)

    subprocess.run = run  # type: ignore[assignment]
    subprocess.Popen.__init__ = init  # type: ignore[assignment,method-assign]


def guard_environment() -> Path:
    """Make this process safe: stub bw, no session, throwaway lock. Returns the scratch dir."""
    if _STATE["tmp"] is None:
        _STATE["tmp"] = Path(tempfile.mkdtemp(prefix="jobo-bwtest-"))
    tmp = _STATE["tmp"]
    for name in ("BW_SESSION", "BW_PASSWORD", "BW_CLIENTID", "BW_CLIENTSECRET", "JOBO_ACCOUNT_PASSWORD"):
        os.environ.pop(name, None)
    os.environ["JOBO_BW_BIN"] = str(FAKE_BW)
    os.environ["JOBO_BW_SESSION_FILE"] = str(tmp / "no-session-file")
    os.environ["JOBO_BW_LOCK_FILE"] = str(tmp / "bw.lock")
    os.environ.pop("FAKE_BW_DIR", None)
    assert_stub(os.environ["JOBO_BW_BIN"])
    _install_tripwire()
    return tmp


def cleanup() -> None:
    tmp = _STATE["tmp"]
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)
        _STATE["tmp"] = None


def login_item(name: str, host: str | None, username: str, password: str, *, item_id: str = "", history=None,
               match: int = 1, folder_id: str | None = JOBO_FOLDER_ID, archived: bool = False) -> dict:
    """A bw login item (type 1). It is in the jobo folder unless folder_id is None (no folder) or another id;
    archived=True sets archivedDate."""
    uris = [{"match": match, "uri": f"https://{host}/login"}] if host else []
    item = {"type": 1, "name": name, "notes": "", "favorite": False, "organizationId": None, "folderId": folder_id,
            "reprompt": 0, "fields": [], "deletedDate": None, "archivedDate": ARCHIVED_DATE if archived else None,
            "login": {"username": username, "password": password, "totp": None, "uris": uris}}
    if item_id:
        item["id"] = item_id
    if history:
        item["passwordHistory"] = history
    return item


class Vault:
    """A stub vault in its own temp dir. `env()` is what a Client / tool server must run with."""

    def __init__(self, items=None, *, state: str = "unlocked", token: str = "stub-session-token-0001",
                 folders=None, folder_exists: bool = True, premium: bool = True, ignore_filters: bool = False):
        """folders: explicit folder list (wins); else the jobo folder, or none at all if folder_exists is False.
        premium=False: the account cannot archive, so `--archived` is ignored by bw. ignore_filters=True: `--folderid`
        does not narrow the list (bw ORs it with other filters)."""
        self.tmp = guard_environment()
        self.dir = Path(tempfile.mkdtemp(prefix="vault-", dir=self.tmp))
        self.token = token
        items = [dict(i) for i in (items or [])]
        for n, item in enumerate(items, start=1):
            item.setdefault("id", f"item-{n:03d}")
        self.path = self.dir / "vault.json"
        self.argv_path = self.dir / "argv.log"
        if folders is None:
            folders = [{"object": "folder", "id": JOBO_FOLDER_ID, "name": "jobo"}] if folder_exists else []
        self.write({"state": state, "session_token": token, "items": items, "next_id": len(items) + 1,
                    "folders": [dict(f) for f in folders], "next_folder_id": 1,
                    "sleep_sec": 0.0, "fail_commands": [], "premium": premium, "ignore_filters": ignore_filters})
        self.argv_path.write_text("")

    # -- file access
    def read(self) -> dict:
        return json.loads(self.path.read_text())

    def write(self, data: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.path)

    def update(self, **changes) -> None:
        data = self.read()
        data.update(changes)
        self.write(data)

    def items(self) -> list[dict]:
        return self.read()["items"]

    def folders(self) -> list[dict]:
        return self.read().get("folders") or []

    def items_in_folder(self, name: str) -> list[dict]:
        """Items whose folderId is the id of a folder called exactly `name`."""
        ids = {f.get("id") for f in self.folders() if f.get("name") == name}
        return [i for i in self.items() if i.get("folderId") in ids and i.get("folderId") is not None]

    def item_named(self, name: str) -> dict | None:
        return next((i for i in self.items() if i.get("name") == name), None)

    def argv_log(self) -> list[dict]:
        text = self.argv_path.read_text()
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def argv_text(self) -> str:
        return self.argv_path.read_text()

    # -- how a process reaches it
    def env(self, *, session: bool = True, extra: dict | None = None) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in ("BW_SESSION",)}
        env.update({"JOBO_BW_BIN": str(FAKE_BW), "FAKE_BW_DIR": str(self.dir),
                    "JOBO_BW_SESSION_FILE": str(self.tmp / "no-session-file"),
                    "JOBO_BW_LOCK_FILE": str(self.tmp / "bw.lock")})
        if session:
            env["BW_SESSION"] = self.token
        env.update(extra or {})
        assert_stub(env["JOBO_BW_BIN"])
        return env

    def session_file(self, *, mode: int = 0o600, token: str | None = None, directory: Path | None = None) -> Path:
        d = directory or self.tmp
        path = d / "bw_session"
        path.write_text(token if token is not None else self.token)
        os.chmod(path, mode)
        return path


# Importing this module is what makes a test process safe.
import atexit  # noqa: E402

guard_environment()
atexit.register(cleanup)
