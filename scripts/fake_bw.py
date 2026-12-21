#!/usr/bin/env python3
"""A stub of the Bitwarden CLI (`bw`) for tests. It never does anything real.

It works on a fake vault in the directory named by FAKE_BW_DIR (see scripts/bw_test_support.py
for the vault.json / argv.log schema). Without FAKE_BW_DIR it refuses to run (exit 99).

Supported: status, sync, list items [--search S], get item ID, create item [B64], edit item ID [B64].
Global flags --nointeraction --raw --quiet --pretty --response --cleanexit and --session X are accepted.
The session comes from BW_SESSION or --session; the vault is "unlocked" only when it equals the
vault's session_token. Every invocation is logged (argv only, never the stdin payload) first.
"""

from __future__ import annotations

import base64
import binascii
import fcntl
import json
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

GLOBAL_FLAGS = {"--nointeraction", "--raw", "--quiet", "--pretty", "--response", "--cleanexit"}


def die(code: int, message: str) -> None:
    sys.stderr.write(message + "\n")
    sys.exit(code)


def parse(argv: list[str]) -> tuple[list[str], str, str]:
    """(positional words, session from --session, search text from --search)"""
    words: list[str] = []
    session = search = ""
    it = iter(argv)
    for arg in it:
        if arg in GLOBAL_FLAGS:
            continue
        if arg == "--session":
            session = next(it, "")
        elif arg.startswith("--session="):
            session = arg.split("=", 1)[1]
        elif arg == "--search":
            search = next(it, "")
        elif arg.startswith("--search="):
            search = arg.split("=", 1)[1]
        else:
            words.append(arg)
    return words, session, search


@contextmanager
def vault_lock(directory: Path):
    with open(directory / "vault.lock", "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load(directory: Path) -> dict:
    return json.loads((directory / "vault.json").read_text())


def save(directory: Path, data: dict) -> None:
    tmp = directory / "vault.json.tmp"
    tmp.write_text(json.dumps(data))
    os.replace(tmp, directory / "vault.json")


def decode_payload(b64: str) -> dict:
    try:
        item = json.loads(base64.b64decode(b64.strip(), validate=True).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeError):
        die(1, "Invalid input.")
    if not isinstance(item, dict):
        die(1, "Invalid input.")
    return item


def main() -> None:
    raw = os.environ.get("FAKE_BW_DIR", "")
    if not raw:
        sys.stderr.write("fake_bw: FAKE_BW_DIR not set\n")
        sys.exit(99)
    directory = Path(raw)
    argv = sys.argv[1:]
    words, flag_session, search = parse(argv)
    command = words[0] if words else ""
    session = flag_session or os.environ.get("BW_SESSION", "")

    # Concurrency probe: our marker first, then look for any other one.
    marker = directory / f"running.{os.getpid()}"
    marker.write_text("")
    try:
        overlap = any(p.name != marker.name for p in directory.glob("running.*"))

        # stdin is read only for create/edit without an argv payload; then log before anything else.
        stdin_bytes = 0
        stdin_text = ""
        need_payload = (command == "create" and len(words) < 3) or (command == "edit" and len(words) < 4)
        if command in ("create", "edit") and need_payload:
            stdin_text = sys.stdin.read()
            stdin_bytes = len(stdin_text.encode("utf-8"))
        with vault_lock(directory), open(directory / "argv.log", "a") as log:
            log.write(json.dumps({"argv": argv, "stdin_bytes": stdin_bytes, "has_session": bool(session),
                                  "overlap": overlap}) + "\n")

        config = load(directory)
        sleep_sec = float(config.get("sleep_sec") or 0)
        if sleep_sec > 0:
            time.sleep(sleep_sec)
        if command in (config.get("fail_commands") or []):
            die(1, "stub failure")

        with vault_lock(directory):
            run(directory, command, words, search, session, stdin_text)
    finally:
        try:
            marker.unlink()
        except FileNotFoundError:
            pass


def run(directory: Path, command: str, words: list[str], search: str, session: str, stdin_text: str) -> None:
    data = load(directory)
    state = data.get("state", "locked")
    unlocked = state == "unlocked" and bool(session) and session == data.get("session_token")
    items = data.setdefault("items", [])

    if command == "status":
        word = "unauthenticated" if state == "unauthenticated" else ("unlocked" if unlocked else "locked")
        print(json.dumps({"serverUrl": None, "lastSync": "2026-01-01T00:00:00.000Z",
                          "userEmail": "user@example.test", "userId": "00000000-0000-0000-0000-000000000000",
                          "status": word}))
        return
    if command not in ("sync", "list", "get", "create", "edit"):
        die(1, "unsupported by the stub")
    if not unlocked:
        die(1, "Vault is locked." if state != "unauthenticated" else "You are not logged in.")

    if command == "sync":
        sys.stdout.write("Syncing complete.")
        return
    if len(words) < 2 or words[1] != ("items" if command == "list" else "item"):
        die(1, "unsupported by the stub")

    if command == "list":
        needle = search.lower()
        hits = [i for i in items
                if not needle or needle in str(i.get("name") or "").lower()
                or any(needle in str(u.get("uri") or "").lower()
                       for u in ((i.get("login") or {}).get("uris") or []) if isinstance(u, dict))]
        print(json.dumps(hits))
    elif command == "get":
        found = next((i for i in items if len(words) > 2 and i.get("id") == words[2]), None)
        if found is None:
            die(1, "Not found.")
        print(json.dumps(found))
    elif command == "create":
        payload = words[2] if len(words) > 2 else stdin_text
        item = decode_payload(payload)
        n = int(data.get("next_id") or len(items) + 1)
        item["id"] = f"item-{n:03d}"
        data["next_id"] = n + 1
        item.setdefault("deletedDate", None)
        item["revisionDate"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        items.append(item)
        save(directory, data)
        print(json.dumps(item))
    elif command == "edit":
        if len(words) < 3:
            die(1, "Invalid input.")
        index = next((n for n, i in enumerate(items) if i.get("id") == words[2]), None)
        if index is None:
            die(1, "Not found.")
        item = decode_payload(words[3] if len(words) > 3 else stdin_text)
        item["id"] = words[2]
        items[index] = item
        save(directory, data)
        print(json.dumps(item))


if __name__ == "__main__":
    main()
