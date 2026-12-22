#!/usr/bin/env python3
"""A stub of the Bitwarden CLI (`bw`) for tests. It never does anything real.

It works on a fake vault in the directory named by FAKE_BW_DIR (see scripts/bw_test_support.py
for the vault.json / argv.log schema). Without FAKE_BW_DIR it refuses to run (exit 99).

Supported: status, sync, list items [--search S] [--folderid ID|null] [--archived], list folders [--search S],
get item ID, create item [B64], create folder [B64], edit item ID [B64]. It mimics real bw 2026.11.2 (see the
comments at each rule); anything else is "unsupported by the stub".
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
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

GLOBAL_FLAGS = {"--nointeraction", "--raw", "--quiet", "--pretty", "--response", "--cleanexit"}


def die(code: int, message: str) -> None:
    sys.stderr.write(message + "\n")
    sys.exit(code)


def parse(argv: list[str]) -> tuple[list[str], str, dict]:
    """(positional words, session from --session, options: search / folderid (None if absent) / archived)"""
    words: list[str] = []
    session = ""
    opts: dict = {"search": "", "folderid": None, "archived": False}
    it = iter(argv)
    for arg in it:
        if arg in GLOBAL_FLAGS:
            continue
        if arg == "--session":
            session = next(it, "")
        elif arg.startswith("--session="):
            session = arg.split("=", 1)[1]
        elif arg == "--search":
            opts["search"] = next(it, "")
        elif arg.startswith("--search="):
            opts["search"] = arg.split("=", 1)[1]
        elif arg == "--folderid":
            opts["folderid"] = next(it, "")
        elif arg.startswith("--folderid="):
            opts["folderid"] = arg.split("=", 1)[1]
        elif arg == "--archived":
            opts["archived"] = True
        else:
            words.append(arg)
    return words, session, opts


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
    words, flag_session, opts = parse(argv)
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
            run(directory, command, words, opts, session, stdin_text)
    finally:
        try:
            marker.unlink()
        except FileNotFoundError:
            pass


HISTORY_MAX = 5  # sdk password_history.rs MAX_PASSWORD_HISTORY_ENTRIES


def fold(text: str) -> str:
    """bw's normalizeSearchQuery: lowercase, accents removed."""
    return "".join(c for c in unicodedata.normalize("NFD", str(text or "").lower()) if not unicodedata.combining(c))


def uri_host(uri: str) -> str:
    try:
        return (urlsplit(uri if "://" in uri else "http://" + uri).hostname or "").lower()
    except ValueError:
        return ""


def matches_search(item: dict, search: str) -> bool:
    """search.service.ts: every whitespace-separated term must match the name, an id prefix (term of 8+
    chars), the login username (a login's subtitle), the HOST of a URI (never its path or query), or the
    notes. An empty search matches everything."""
    terms = [t for t in fold(search.strip()).split() if t]
    login = item.get("login") if isinstance(item.get("login"), dict) else {}
    hosts = [uri_host(str(u.get("uri") or "")) for u in (login.get("uris") or []) if isinstance(u, dict)]
    subtitle = fold(login.get("username")) if item.get("type") == 1 else ""

    def term_hits(term: str) -> bool:
        return (term in fold(item.get("name")) or (len(term) >= 8 and str(item.get("id") or "").lower().startswith(term))
                or (bool(subtitle) and term in subtitle) or any(h and term in fold(h) for h in hosts)
                or term in fold(item.get("notes")))

    return all(term_hits(t) for t in terms)


def list_items(items: list[dict], opts: dict, config: dict | None = None) -> list[dict]:
    """list.command.ts (bw 2026.11.2): the state filter applies to EVERY list: archived items only with --archived,
    otherwise only non-archived ones (the client drops deleted items itself; trash is not modelled). --archived counts
    only when the account can archive (Premium; vault.json "premium", default true): else bw ignores it and lists
    the normal items.
    The state filter is ANDed with --folderid and with --search; several of folderid/organizationid/collectionid
    would be ORed with each other (the stub only has --folderid). vault.json "ignore_filters": true models a bw
    that ORs the folder filter with another one (e.g. an organizationid): --folderid then selects everything that
    matches the state and the search."""
    config = config or {}
    folderid = opts["folderid"]
    archived = bool(opts["archived"]) and bool(config.get("premium", True))
    pool = [i for i in items if bool(i.get("archivedDate")) == archived]
    if folderid is not None and not config.get("ignore_filters"):
        pool = [i for i in pool if ((i.get("folderId") is None) if folderid == "null" else i.get("folderId") == folderid)]
    return [i for i in pool if matches_search(i, opts["search"])]


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def with_history(sent: dict, original: dict | None) -> dict:
    """The stub, like bw's SDK, ignores any passwordHistory sent: it keeps the stored history and, when the
    password changed, puts the old one at the front (five entries at most)."""
    sent.pop("passwordHistory", None)
    history = list((original or {}).get("passwordHistory") or [])
    old = str(((original or {}).get("login") or {}).get("password") or "")
    new = str((sent.get("login") or {}).get("password") or "") if isinstance(sent.get("login"), dict) else ""
    if original is not None and old and old != new:
        history.insert(0, {"lastUsedDate": now_iso(), "password": old})
    history = history[:HISTORY_MAX]
    if history:
        sent["passwordHistory"] = history
    return sent


def run(directory: Path, command: str, words: list[str], opts: dict, session: str, stdin_text: str) -> None:
    data = load(directory)
    state = data.get("state", "locked")
    unlocked = state == "unlocked" and bool(session) and session == data.get("session_token")
    items = data.setdefault("items", [])
    folders = data.setdefault("folders", [])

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
    kinds = {"list": ("items", "folders"), "create": ("item", "folder"), "get": ("item",), "edit": ("item",)}[command]
    if len(words) < 2 or words[1] not in kinds:
        die(1, "unsupported by the stub")
    kind = words[1]

    if command == "list" and kind == "folders":
        needle = fold(opts["search"].strip())
        everything = [{"object": "folder", "id": None, "name": "No Folder"}] + folders  # real bw lists this too
        print(json.dumps([f for f in everything if not needle or needle in fold(f.get("name"))]))
    elif command == "list":
        print(json.dumps(list_items(items, opts, data)))
    elif command == "get":
        found = next((i for i in items if len(words) > 2 and i.get("id") == words[2]), None)  # archived or not
        if found is None:
            die(1, "Not found.")
        print(json.dumps(found))
    elif command == "create" and kind == "folder":
        body = decode_payload(words[2] if len(words) > 2 else stdin_text)
        name = body.get("name")
        if not isinstance(name, str) or not name:
            die(1, "Invalid input.")
        n = int(data.get("next_folder_id") or 1)
        folder = {"object": "folder", "id": f"folder-{n:03d}", "name": name}
        data["next_folder_id"] = n + 1
        folders.append(folder)
        save(directory, data)
        print(json.dumps(folder))
    elif command == "create":
        item = with_history(decode_payload(words[2] if len(words) > 2 else stdin_text), None)
        n = int(data.get("next_id") or len(items) + 1)
        item["id"] = f"item-{n:03d}"
        data["next_id"] = n + 1
        item.setdefault("deletedDate", None)
        item.setdefault("archivedDate", None)
        item["revisionDate"] = now_iso()
        items.append(item)
        save(directory, data)
        print(json.dumps(item))
    elif command == "edit":
        if len(words) < 3:
            die(1, "Invalid input.")
        index = next((n for n, i in enumerate(items) if i.get("id") == words[2]), None)
        if index is None:
            die(1, "Not found.")
        item = with_history(decode_payload(words[3] if len(words) > 3 else stdin_text), items[index])
        item["id"] = words[2]
        item["revisionDate"] = now_iso()
        items[index] = item
        save(directory, data)
        print(json.dumps(item))


if __name__ == "__main__":
    main()
