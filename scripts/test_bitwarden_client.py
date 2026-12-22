#!/usr/bin/env python
"""module4/bitwarden.py against the stub `bw` (scripts/fake_bw.py): never the real vault.

  [1] site_host normalisation
  [2] lookup: exact host only (shared ATS domains), www./port/case, several matches, ignored items
  [3] the standard item: exactly one
  [4] vault states and failures: locked, not logged in, wrong token, missing binary, bw exit 1,
      timeout, and errors that never carry bw's output
  [5] the session: file safety, env beats file, the key never in argv
  [6] writing: secrets only on stdin, item shape, password history, save failures
  [7] the cross-process lock (with a positive control: the stub does see overlap without it)
  [8] generate_password, child_session_file, child_environment, check_vault
  [9] the jobo folder: items outside it are invisible and never editable, a missing folder is not
      created by a read, the folder is created over stdin once, names match exactly
  [10] archived items: hidden from lookups, found with archived=True, still folder-scoped
  [11] the stub itself behaves like real bw 2026.11.2 (search rule, filters, password history)
  [12] --archived needs Premium (ignored without), two folders named jobo are refused, a nested jobo/sub
       is ignored, and a bw that ORs the folder filter cannot make jobo see items outside the folder

Offline: stub bw in a temp dir, no network, no browser, no model.
"""
from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import stat
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bw_test_support  # noqa: E402  (first: stub bw, tripwire on the real one)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bw_test_support import JOBO_FOLDER_ID, Vault, login_item  # noqa: E402
from module4 import bitwarden as bw  # noqa: E402

PASSED = FAILED = 0
SENTINEL = "Sentinel-Pw-91f2c7!Zq"
SENTINEL2 = "Sentinel-Other-44ab9e#Xv"
EMAIL = "candidate@example.test"


def check(name: str, cond: object) -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
    else:
        FAILED += 1
        print(f"FAIL: {name}")


def reason(fn, *args, **kwargs):
    """The BitwardenUnavailable reason fn raises, or None if it returns normally."""
    try:
        fn(*args, **kwargs)
    except bw.BitwardenUnavailable as e:
        return e.reason
    return None


def with_bin(vault: Vault, binary: str) -> dict:
    """The vault's env but with another binary (Vault.env refuses anything but the stub)."""
    env = vault.env()
    env["JOBO_BW_BIN"] = binary
    return env


def vault_with(items=None, **kw) -> Vault:
    return Vault(items or [], **kw)


class LogCatcher(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@contextlib.contextmanager
def catch_logs():
    handler = LogCatcher()
    log = logging.getLogger("jobo.bitwarden")
    old = log.level
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        log.removeHandler(handler)
        log.setLevel(old)


# --- [1] site_host ----------------------------------------------------------------------
for raw, want in [
    ("https://www.Example.com/login?x=1", "example.com"),
    ("example.com", "example.com"),
    ("WWW.EXAMPLE.COM", "example.com"),
    ("https://acme.myworkdayjobs.com:8443/en-US/x", "acme.myworkdayjobs.com"),
    ("http://user:pw@host.example/", "host.example"),
    ("https://host.example./", "host.example"),
    ("", ""),
    ("   ", ""),
    (None, ""),
    ("https://[::1", ""),
]:
    check(f"site_host({raw!r}) == {want!r}", bw.site_host(raw) == want)

# --- [2] lookup -------------------------------------------------------------------------
v = vault_with([
    login_item("acme", "acme.myworkdayjobs.com", "a@x.test", "pw-acme", item_id="i-acme"),
    login_item("other", "other.myworkdayjobs.com", "a@x.test", "pw-other", item_id="i-other"),
    login_item("wwwsite", "www.site.example", "a@x.test", "pw-www", item_id="i-www"),
    login_item("ported", None, "a@x.test", "pw-port", item_id="i-port"),
    login_item("upper", "UPPER.Example", "a@x.test", "pw-upper", item_id="i-upper"),
    login_item("deep", "login.example.com", "a@x.test", "pw-deep", item_id="i-deep"),
    login_item("nopw", "nopw.example", "a@x.test", "", item_id="i-nopw"),
    login_item("deleted", "gone.example", "a@x.test", "pw-gone", item_id="i-gone"),
])
data = v.read()
by_id = {i["id"]: i for i in data["items"]}
by_id["i-port"]["login"]["uris"] = [{"match": 1, "uri": "https://ported.example:8443/login"}]
by_id["i-gone"]["deletedDate"] = "2026-01-01T00:00:00.000Z"
by_id["i-note"] = {"id": "i-note", "type": 2, "name": "note.example", "notes": "x", "secureNote": {"type": 0},
                   "login": {"password": "pw-note", "uris": [{"uri": "https://note.example"}]}}
by_id["i-multi"] = login_item("multi", "m1.example", "a@x.test", "pw-multi", item_id="i-multi")
by_id["i-multi"]["login"]["uris"].append({"match": 1, "uri": "https://m2.example/signin"})
data["items"] = list(by_id.values())
v.write(data)
c = bw.Client(v.env())

check("tenant acme matches only acme", [x.item_id for x in c.site_logins("acme.myworkdayjobs.com")] == ["i-acme"])
check("tenant other matches only other", [x.item_id for x in c.site_logins("other.myworkdayjobs.com")] == ["i-other"])
check("bare shared domain matches no tenant", c.site_logins("myworkdayjobs.com") == [])
check("unknown tenant matches nothing", c.site_logins("third.myworkdayjobs.com") == [])
check("search superset is filtered: example.com does not pick login.example.com", c.site_logins("example.com") == [])
check("login.example.com matches its own item", [x.item_id for x in c.site_logins("login.example.com")] == ["i-deep"])
check("www. stripped from the item URI", [x.item_id for x in c.site_logins("site.example")] == ["i-www"])
check("www. stripped from the asked host", [x.item_id for x in c.site_logins("www.site.example")] == ["i-www"])
check("uppercase host matches", [x.item_id for x in c.site_logins("Upper.EXAMPLE")] == ["i-upper"])
check("port in the item URI ignored", [x.item_id for x in c.site_logins("ported.example")] == ["i-port"])
check("port in the asked host ignored", [x.item_id for x in c.site_logins("ported.example:8443")] == ["i-port"])
check("URL given as host works", [x.item_id for x in c.site_logins("https://acme.myworkdayjobs.com/x")] == ["i-acme"])
check("any of several URIs matches (first)", [x.item_id for x in c.site_logins("m1.example")] == ["i-multi"])
check("any of several URIs matches (second)", [x.item_id for x in c.site_logins("m2.example")] == ["i-multi"])
check("item with an empty password ignored", c.site_logins("nopw.example") == [])
check("deleted item ignored", c.site_logins("gone.example") == [])
check("non-login item ignored", c.site_logins("note.example") == [])
check("empty host -> nothing", c.site_logins("") == [])
check("find_site_login none -> None", c.find_site_login("nothing.example", EMAIL) is None)
one = c.find_site_login("acme.myworkdayjobs.com", EMAIL)
check("find_site_login returns the Login", one is not None and one.password == "pw-acme" and one.username == "a@x.test")
check("Login repr hides the password", "pw-acme" not in repr(one) and "pw-acme" not in str(one))
check("Login keeps item id and hosts", one.item_id == "i-acme" and one.hosts == ("acme.myworkdayjobs.com",))
check("sync ran once per client, not per lookup",
      sum(1 for e in v.argv_log() if e["argv"][1:2] == ["sync"] or "sync" in e["argv"]) == 1)
check("every call starts with --nointeraction", all(e["argv"][0] == "--nointeraction" for e in v.argv_log()))
check("list uses --search with the host", any(e["argv"][1:3] == ["list", "items"] and "--search" in e["argv"]
                                              for e in v.argv_log()))

# several matches
v2 = vault_with([
    login_item("one", "dup.example", "first@x.test", "pw-1", item_id="d1"),
    login_item("two", "dup.example", EMAIL.upper(), "pw-2", item_id="d2"),
    login_item("three", "dup3.example", "x@x.test", "pw-3", item_id="d3"),
    login_item("four", "dup3.example", "y@x.test", "pw-4", item_id="d4"),
    login_item("five", "dup5.example", EMAIL, "pw-5", item_id="d5"),
    login_item("six", "dup5.example", EMAIL, "pw-6", item_id="d6"),
])
c2 = bw.Client(v2.env())
pick = c2.find_site_login("dup.example", EMAIL)
check("several: the item whose username is the candidate email wins (case-insensitive)",
      pick is not None and pick.item_id == "d2")
check("several, no email given -> AMBIGUOUS", reason(c2.find_site_login, "dup.example", "") == bw.AMBIGUOUS)
check("several, none is the email -> AMBIGUOUS", reason(c2.find_site_login, "dup3.example", EMAIL) == bw.AMBIGUOUS)
check("several, two with the email -> AMBIGUOUS", reason(c2.find_site_login, "dup5.example", EMAIL) == bw.AMBIGUOUS)
check("site_logins still lists all of them", len(c2.site_logins("dup3.example")) == 2)

# --- [3] the standard item --------------------------------------------------------------
v3 = vault_with([login_item(bw.DEFAULT_STANDARD_ITEM, None, "", "pw-standard", item_id="std")])
c3 = bw.Client(v3.env())
std = c3.standard_login()
check("standard item found by default name", std.item_id == "std" and std.password == "pw-standard")
check("standard_logins lists one", len(c3.standard_logins()) == 1)

v3b = vault_with([login_item("JOBO Job-Site PASSWORD", None, "", "pw-s", item_id="std")])
check("standard item name matches case-insensitively", bw.Client(v3b.env()).standard_login().item_id == "std")

v3c = vault_with([login_item("jobo job-site password (old)", None, "", "pw-s", item_id="std")])
check("a longer name is not the standard item", reason(bw.Client(v3c.env()).standard_login) == bw.NO_STANDARD)

v3d = vault_with([])
check("no standard item -> NO_STANDARD", reason(bw.Client(v3d.env()).standard_login) == bw.NO_STANDARD)

v3e = vault_with([login_item(bw.DEFAULT_STANDARD_ITEM, None, "", "pw-a", item_id="s1"),
                  login_item(bw.DEFAULT_STANDARD_ITEM, None, "", "pw-b", item_id="s2")])
check("two standard items -> NO_STANDARD", reason(bw.Client(v3e.env()).standard_login) == bw.NO_STANDARD)

v3f = vault_with([login_item("my own name", None, "", "pw-own", item_id="own"),
                  login_item(bw.DEFAULT_STANDARD_ITEM, None, "", "pw-def", item_id="def")])
check("JOBO_BW_STANDARD_ITEM overrides the name",
      bw.Client(v3f.env(extra={"JOBO_BW_STANDARD_ITEM": "my own name"})).standard_login().item_id == "own")
check("override name is also used by create_standard",
      bw.Client(v3f.env(extra={"JOBO_BW_STANDARD_ITEM": "x name"})).standard_name == "x name")
check("standard item without a password does not count",
      reason(bw.Client(vault_with([login_item(bw.DEFAULT_STANDARD_ITEM, None, "", "")]).env()).standard_login)
      == bw.NO_STANDARD)

# --- [4] vault states and failures ------------------------------------------------------
vl = vault_with([login_item("a", "a.example", "u", "pw")], state="locked")
cl = bw.Client(vl.env())
check("locked: status() == locked", cl.status() == "locked")
check("locked: site_logins -> LOCKED", reason(cl.site_logins, "a.example") == bw.LOCKED)
check("locked: require_unlocked -> LOCKED", reason(cl.require_unlocked) == bw.LOCKED)
check("locked: standard_login -> LOCKED", reason(cl.standard_login) == bw.LOCKED)
check("locked: create_login -> LOCKED", reason(cl.create_login, "b.example", "u", "pw") == bw.LOCKED)

vu = vault_with([], state="unauthenticated")
cu = bw.Client(vu.env())
check("unauthenticated: status()", cu.status() == "unauthenticated")
check("unauthenticated: site_logins -> NOT_LOGGED_IN", reason(cu.site_logins, "a.example") == bw.NOT_LOGGED_IN)
check("unauthenticated without a session -> NOT_LOGGED_IN", reason(bw.Client(vu.env(session=False)).standard_login)
      == bw.NOT_LOGGED_IN)

vw = vault_with([login_item("a", "a.example", "u", "pw")])
cw = bw.Client(vw.env(extra={"BW_SESSION": "not-the-token"}))
check("wrong token: status() == locked", cw.status() == "locked")
check("wrong token -> LOCKED", reason(cw.site_logins, "a.example") == bw.LOCKED)
cn = bw.Client(vw.env(session=False))
check("no session at all: status() == locked", cn.status() == "locked")
check("no session at all -> LOCKED", reason(cn.site_logins, "a.example") == bw.LOCKED)
check("unlocked: status() == unlocked", bw.Client(vw.env()).status() == "unlocked")
check("unlocked: require_unlocked returns the key", bw.Client(vw.env()).require_unlocked() == vw.token)

cm = bw.Client(with_bin(vw, "/nonexistent/dir/bw"))
check("missing binary: status() raises NOT_INSTALLED", reason(cm.status) == bw.NOT_INSTALLED)
check("missing binary: site_logins -> NOT_INSTALLED", reason(cm.site_logins, "a.example") == bw.NOT_INSTALLED)
check("missing binary: create -> NOT_INSTALLED (not SAVE_FAILED)",
      reason(cm.create_login, "b.example", "u", "pw") == bw.NOT_INSTALLED)
notexec = Path(vw.tmp) / "not-executable-bw"
notexec.write_text("#!/bin/sh\n")
check("a bw that is not executable -> NOT_INSTALLED",
      reason(bw.Client(with_bin(vw, str(notexec))).status) == bw.NOT_INSTALLED)

# bw exits 1, and what it printed never shows up
leaky = Path(vw.tmp) / "leaky_bw"
leaky.write_text(f"#!{sys.executable}\n"
                 "import json, sys\n"
                 "args = [a for a in sys.argv[1:] if a != '--nointeraction']\n"
                 "if args[:1] == ['status']:\n"
                 "    print(json.dumps({'status': 'unlocked'})); sys.exit(0)\n"
                 "if args[:2] == ['list', 'folders']:\n"
                 "    print(json.dumps([{'object': 'folder', 'id': 'folder-jobo', 'name': 'jobo'}])); sys.exit(0)\n"
                 f"sys.stdout.write('{{\"login\": {{\"password\": \"{SENTINEL}\"}}}}')\n"
                 f"sys.stderr.write('bad things {SENTINEL}')\n"
                 "sys.exit(1)\n")
leaky.chmod(0o755)
leak_env = with_bin(vw, str(leaky))
with catch_logs() as logs:
    cleak = bw.Client(leak_env)
    errs = []
    for fn, args in [(cleak.site_logins, ("a.example",)), (cleak.standard_login, ()),
                     (cleak.create_login, ("b.example", "u", "pw")), (cleak.update_password, ("i1", "pw2"))]:
        try:
            fn(*args)
        except bw.BitwardenUnavailable as e:
            errs.append(e)
check("bw exit 1 on list -> NO_ANSWER", errs and errs[0].reason == bw.NO_ANSWER)
check("bw exit 1 on create -> SAVE_FAILED", len(errs) == 4 and errs[2].reason == bw.SAVE_FAILED)
check("bw exit 1 on update -> SAVE_FAILED", len(errs) == 4 and errs[3].reason == bw.SAVE_FAILED)
check("errors are always a fixed reason", all(e.reason in bw.REASONS for e in errs))
check("no error text/repr carries bw output", all(SENTINEL not in str(e) and SENTINEL not in repr(e)
                                                  and "bad things" not in str(e) for e in errs))
check("error has no chained bw output", all(e.__cause__ is None for e in errs))
check("nothing logged carries bw output", logs.lines and all(SENTINEL not in x and "bad things" not in x
                                                              for x in logs.lines))
check("the log says the exit code", any("exit code 1" in x for x in logs.lines))

garbage = Path(vw.tmp) / "garbage_bw"
garbage.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.write('not json {SENTINEL}')\n")
garbage.chmod(0o755)
eg = []
try:
    bw.Client(with_bin(vw, str(garbage))).status()
except bw.BitwardenUnavailable as e:
    eg.append(e)
check("unreadable bw output -> NO_ANSWER without the text",
      eg and eg[0].reason == bw.NO_ANSWER and SENTINEL not in str(eg[0]) and "not json" not in str(eg[0]))

vf = vault_with([login_item("a", "a.example", "u", "pw")])
vf.update(fail_commands=["list"])
check("stub 'list' fails -> NO_ANSWER", reason(bw.Client(vf.env()).site_logins, "a.example") == bw.NO_ANSWER)
vf.update(fail_commands=["status"])
check("stub 'status' fails -> NO_ANSWER", reason(bw.Client(vf.env()).status) == bw.NO_ANSWER)
vf.update(fail_commands=["sync"])
offline = bw.Client(vf.env()).site_logins("a.example")
check("sync failing is tolerated (offline copy used)", [x.item_id for x in offline] == ["item-001"])

vs = vault_with([login_item("a", "a.example", "u", "pw")])
vs.update(sleep_sec=3.0)
with catch_logs() as tlogs:
    tc = bw.Client(vs.env(extra={"JOBO_BW_TIMEOUT_SEC": "1"}))
    check("timeout value read from env", tc.timeout == 1.0)
    check("timeout -> NO_ANSWER", reason(tc.status) == bw.NO_ANSWER)
check("timeout is logged without output", any("timed out" in x for x in tlogs.lines))
check("bad timeout value falls back to the default",
      bw.Client(vw.env(extra={"JOBO_BW_TIMEOUT_SEC": "soon"})).timeout == bw.DEFAULT_TIMEOUT_SEC)

# --- [5] the session --------------------------------------------------------------------
vs5 = vault_with([login_item("a", "a.example", "u", "pw")])
tok = vs5.token
envf = lambda path, **x: vs5.env(session=False, extra={"JOBO_BW_SESSION_FILE": str(path), **x})  # noqa: E731

good = vs5.session_file()
check("a 0600 session file works", [x.item_id for x in bw.Client(envf(good)).site_logins("a.example")] == ["item-001"])
good.write_text(tok + "\n")
os.chmod(good, 0o600)
check("a trailing newline in the file is fine", bw.Client(envf(good)).status() == "unlocked")
check("read_session_file returns the key", bw.read_session_file(good) == tok)
check("read_session_file: missing file -> ''", bw.read_session_file(Path(vs5.tmp) / "nope") == "")

loose = vs5.session_file(mode=0o644)
check("0644 session file -> UNSAFE_SESSION", reason(bw.Client(envf(loose)).status) == bw.UNSAFE_SESSION)
check("0644 session file: lookups refuse too", reason(bw.Client(envf(loose)).site_logins, "a.example") == bw.UNSAFE_SESSION)
os.chmod(loose, 0o640)
check("0640 -> UNSAFE_SESSION", reason(bw.read_session_file, loose) == bw.UNSAFE_SESSION)
os.chmod(loose, 0o604)
check("0604 -> UNSAFE_SESSION", reason(bw.read_session_file, loose) == bw.UNSAFE_SESSION)
os.chmod(loose, 0o700)
check("0700 (group/other clear, owner may execute) is accepted", bw.read_session_file(loose) == tok)
os.chmod(loose, 0o600)

link = Path(vs5.tmp) / "bw_session_link"
if link.is_symlink() or link.exists():
    link.unlink()
link.symlink_to(good)
check("symlinked session file -> UNSAFE_SESSION", reason(bw.Client(envf(link)).status) == bw.UNSAFE_SESSION)

adir = Path(vs5.tmp) / "a_directory"
adir.mkdir(mode=0o700, exist_ok=True)
check("a directory as session file -> UNSAFE_SESSION", reason(bw.Client(envf(adir)).status) == bw.UNSAFE_SESSION)

# "inside the repo" is decided against bw.REPO: point it at a fake repo under the suite's temp dir (the isolated
# runner refuses writes into the real checkout, and a test should not write there anyway), then put it back.
real_repo = bw.REPO
repo_dir = (Path(vs5.tmp) / "fake-repo").resolve()
repo_dir.mkdir(exist_ok=True)
bw.REPO = repo_dir
try:
    inrepo = repo_dir / "bw_session"
    inrepo.write_text(tok)
    os.chmod(inrepo, 0o600)
    check("session file inside the repo -> UNSAFE_SESSION", reason(bw.Client(envf(inrepo)).status) == bw.UNSAFE_SESSION)
    check("check_vault says unsafe_session", bw.check_vault(envf(inrepo)).state == "unsafe_session")
finally:
    bw.REPO = real_repo

check("env BW_SESSION beats the session file (wrong env key, right file -> locked)",
      bw.Client(vs5.env(extra={"BW_SESSION": "wrong", "JOBO_BW_SESSION_FILE": str(good)})).status() == "locked")
os.chmod(loose, 0o644)
check("env BW_SESSION used even if the file is unsafe",
      bw.Client(vs5.env(extra={"JOBO_BW_SESSION_FILE": str(loose)})).status() == "unlocked")
os.chmod(loose, 0o600)
check("resolve_session: env", bw.resolve_session({"BW_SESSION": " k1 "}) == ("k1", "env"))
check("resolve_session: file", bw.resolve_session({"JOBO_BW_SESSION_FILE": str(good)}) == (tok, "file"))
check("resolve_session: none", bw.resolve_session({"JOBO_BW_SESSION_FILE": str(Path(vs5.tmp) / "none")}) == ("", ""))
check("default session file lives in ~/.config/jobo",
      bw.session_file_path({}) == Path.home() / ".config" / "jobo" / "bw_session")
check("default lock file lives in ~/.config/jobo", bw.lock_file_path({}) == Path.home() / ".config" / "jobo" / "bw.lock")

# the key is never in argv while the child still gets it
vk = vault_with([login_item("a", "a.example", "u", "pw", item_id="i1"),
                 login_item(bw.DEFAULT_STANDARD_ITEM, None, "", "pw-std", item_id="std")])
ck = bw.Client(vk.env())
ck.site_logins("a.example")
ck.standard_login()
ck.create_login("new.example", "u", SENTINEL)
ck.update_password("i1", SENTINEL2)
log = vk.argv_log()
check("session key never in any argv", vk.token not in vk.argv_text())
check("--session flag never used", not any("--session" in e["argv"] for e in log))
check("the child still got the session (has_session)", any(e["has_session"] for e in log))
check("every non-first status call carried the session", sum(1 for e in log if e["has_session"]) >= 4)
check("the first status call carries no session", log[0]["argv"][1] == "status" and not log[0]["has_session"])


def argv_leaks(vault: Vault, secret: str) -> bool:
    return secret in vault.argv_text()


# positive control: the check does see a key placed in argv
import subprocess  # noqa: E402

subprocess.run([str(bw_test_support.FAKE_BW), "--session", vk.token, "status"], env=vk.env(session=False),
               capture_output=True)
check("positive control: a --session flag would be caught", argv_leaks(vk, vk.token))

# --- [6] writing ------------------------------------------------------------------------
vwr = vault_with([login_item("old", "old.example", "u@x.test", "OldPw-1", item_id="old1")])
cw6 = bw.Client(vwr.env())
new_id = cw6.create_login("WWW.Fresh.Example", EMAIL, SENTINEL, "created by test")
stored = vwr.item_named("fresh.example")
check("create_login returns the new id", new_id == "item-002" and stored["id"] == new_id)
check("create_login: name is the host", stored is not None and stored["name"] == "fresh.example")
check("create_login: type login", stored["type"] == 1)
check("create_login: uri https://host", stored["login"]["uris"] == [{"match": 1, "uri": "https://fresh.example"}])
check("create_login: username", stored["login"]["username"] == EMAIL)
check("create_login: password stored", stored["login"]["password"] == SENTINEL)
check("create_login: notes stored", stored["notes"] == "created by test")
check("created item is found by exact host again", [x.item_id for x in cw6.site_logins("fresh.example")] == [new_id])
clog = vwr.argv_log()
creates = [e for e in clog if "create" in e["argv"]]
check("create went through bw create item", len(creates) == 1 and creates[0]["argv"][-2:] == ["create", "item"])
check("create payload came on stdin", creates[0]["stdin_bytes"] > 0)
check("secret never in argv (create)", not argv_leaks(vwr, SENTINEL))
check("no argv element is a base64 JSON payload",
      all(len(a) < 60 for e in clog for a in e["argv"]))
payload_len = len(base64.b64encode(json.dumps(stored).encode()))
check("stdin carried about a whole item", creates[0]["stdin_bytes"] > 100 and creates[0]["stdin_bytes"] < payload_len + 400)

sid = cw6.create_standard(SENTINEL2)
std_item = vwr.item_named(bw.DEFAULT_STANDARD_ITEM)
check("create_standard: item named like the standard item", std_item is not None and std_item["id"] == sid)
check("create_standard: no URI, password stored", std_item["login"]["uris"] == [] and std_item["login"]["password"] == SENTINEL2)
check("create_standard: found as the standard login", bw.Client(vwr.env()).standard_login().item_id == sid)
check("create_standard: secret never in argv", not argv_leaks(vwr, SENTINEL2))
check("create_standard: has a default note", bool(std_item["notes"]))

check("create_login with an empty password -> SAVE_FAILED", reason(cw6.create_login, "e.example", "u", "") == bw.SAVE_FAILED)
check("create_login with no host -> SAVE_FAILED", reason(cw6.create_login, "", "u", "pw") == bw.SAVE_FAILED)
check("create_standard with an empty password -> SAVE_FAILED", reason(cw6.create_standard, "") == bw.SAVE_FAILED)
check("update_password with an empty password -> SAVE_FAILED", reason(cw6.update_password, "old1", "") == bw.SAVE_FAILED)
check("update_password with no id -> SAVE_FAILED", reason(cw6.update_password, "", "x") == bw.SAVE_FAILED)

NEW1, NEW2 = "NewPw-One-5518#a", "NewPw-Two-7741#b"
cw6.update_password("old1", NEW1)
item = vwr.item_named("old")
check("update_password: new password set", item["login"]["password"] == NEW1)
check("update_password: old password in passwordHistory", [h["password"] for h in item.get("passwordHistory") or []] == ["OldPw-1"])
check("update_password: history entry has a date", bool((item.get("passwordHistory") or [{}])[0].get("lastUsedDate")))
check("update_password: id and name kept", item["id"] == "old1" and item["name"] == "old")
check("update_password: username and uris kept", item["login"]["username"] == "u@x.test"
      and item["login"]["uris"][0]["uri"] == "https://old.example/login")
cw6.update_password("old1", NEW1)
check("same new password twice: history not duplicated",
      [h["password"] for h in vwr.item_named("old").get("passwordHistory") or []] == ["OldPw-1"])
cw6.update_password("old1", NEW2)
check("a further change stacks (newest first)",
      [h["password"] for h in vwr.item_named("old").get("passwordHistory") or []] == [NEW1, "OldPw-1"])
check("update_password: secrets never in argv", not any(argv_leaks(vwr, s) for s in (NEW1, NEW2, "OldPw-1")))
check("history: the old password was appended exactly once per change (3 edits, 2 changes)",
      len(vwr.item_named("old")["passwordHistory"]) == 2)
vh = vault_with([login_item("hist", "hist.example", "u", "P-0", item_id="h1")])
ch = bw.Client(vh.env())
for n in range(1, 8):
    ch.update_password("h1", f"P-{n}")
hist = [h["password"] for h in vh.item_named("hist")["passwordHistory"]]
check("history: capped at five, newest first, oldest dropped", hist == ["P-6", "P-5", "P-4", "P-3", "P-2"])
check("history: the current password is not in its own history", vh.item_named("hist")["login"]["password"] == "P-7"
      and "P-7" not in hist)
vh2 = vault_with([login_item("hist2", "hist2.example", "u", "Cur-1", item_id="h2",
                             history=[{"lastUsedDate": "2025-01-01T00:00:00.000Z", "password": f"Old-{n}"} for n in range(5)])])
bw.Client(vh2.env()).update_password("h2", "Cur-2")
hist2 = [h["password"] for h in vh2.item_named("hist2")["passwordHistory"]]
check("history: an item with five entries keeps five, the old password in front", hist2 == ["Cur-1", "Old-0", "Old-1", "Old-2", "Old-3"])
edits = [e for e in vwr.argv_log() if "edit" in e["argv"]]
check("edit payload came on stdin", len(edits) == 3 and all(e["stdin_bytes"] > 0 for e in edits))
check("edit argv is only the id", edits[0]["argv"][-3:] == ["edit", "item", "old1"])
check("update_password of a missing item -> SAVE_FAILED", reason(cw6.update_password, "nope", "x-pw") == bw.SAVE_FAILED)

before = vwr.read()
vwr.update(fail_commands=["create"])
check("create fails -> SAVE_FAILED", reason(cw6.create_login, "z.example", "u", SENTINEL) == bw.SAVE_FAILED)
check("create_standard fails -> SAVE_FAILED", reason(cw6.create_standard, SENTINEL) == bw.SAVE_FAILED)
vwr.update(fail_commands=["edit"])
check("edit fails -> SAVE_FAILED", reason(cw6.update_password, "old1", "Fail-Pw-1") == bw.SAVE_FAILED)
after = vwr.read()
check("failed saves changed nothing", after["items"] == before["items"])
vwr.update(fail_commands=[])

# --- [7] the lock -----------------------------------------------------------------------
vc = vault_with([login_item("a", "a.example", "u", "pw")])
vc.update(sleep_sec=0.3)


def hammer(vault: Vault, n: int) -> None:
    def work():
        bw.Client(vault.env()).site_logins("a.example")

    threads = [threading.Thread(target=work) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


hammer(vc, 6)
lines = vc.argv_log()
check("lock: 6 parallel clients each ran their calls", len(lines) >= 6 * 4)
check("lock: no stub invocation overlapped another", lines and not any(e["overlap"] for e in lines))
check("lock: all six lookups completed", sum(1 for e in lines if e["argv"][1:3] == ["list", "items"]) == 6)

vc2 = vault_with([login_item("a", "a.example", "u", "pw")])
vc2.update(sleep_sec=0.3)


@contextlib.contextmanager
def no_lock(self):
    yield


real_serialized = bw.Client.serialized
bw.Client.serialized = no_lock
try:
    hammer(vc2, 4)
finally:
    bw.Client.serialized = real_serialized
check("lock positive control: without the lock the stub sees overlap", any(e["overlap"] for e in vc2.argv_log()))
check("the lock is restored after the control", bw.Client.serialized is real_serialized)

lock_path = Path(vc.tmp) / "bw.lock"
check("the lock file exists, mode 0600", lock_path.exists() and stat.S_IMODE(lock_path.stat().st_mode) == 0o600)
cr = bw.Client(vc.env())
with cr.serialized():
    with cr.serialized():
        nested = True
check("the lock is re-entrant within a client", nested and cr._lock_depth == 0 and cr._lock_fh is None)

# --- [8] helpers ------------------------------------------------------------------------
pws = [bw.generate_password() for _ in range(200)]
check("generate: all distinct", len(set(pws)) == 200)
check("generate: at least 16 chars", all(len(p) >= 16 for p in pws))
check("generate: default 22 chars", all(len(p) == 22 for p in pws))
check("generate: short length is raised to 16", len(bw.generate_password(4)) == 16)
check("generate: starts with a letter", all(p[0].isalpha() for p in pws))
check("generate: has upper", all(any(ch.isupper() for ch in p) for p in pws))
check("generate: has lower", all(any(ch.islower() for ch in p) for p in pws))
check("generate: has digit", all(any(ch.isdigit() for ch in p) for p in pws))
check("generate: has symbol", all(any(not ch.isalnum() for ch in p) for p in pws))
check("generate: no quotes/backslash/space/angle brackets",
      all(not set(p) & set("\"'`\\ <>&") for p in pws))
check("generate: ASCII only", all(p.isascii() and p.isprintable() for p in pws))

with tempfile.TemporaryDirectory(prefix="bwtest-child-") as td:
    d = Path(td) / "private" / "sub"
    path = bw.child_session_file(d, {"BW_SESSION": "key-from-env"})
    check("child_session_file: env key written to a file", path == str(d / "bw_session") and Path(path).read_text() == "key-from-env")
    check("child_session_file: file is 0600", stat.S_IMODE(os.stat(path).st_mode) == 0o600)
    check("child_session_file: the dir was created", d.is_dir())
    safe_path = vs5.session_file()
    check("child_session_file: key from a file -> that file's path",
          bw.child_session_file(d, {"JOBO_BW_SESSION_FILE": str(safe_path)}) == str(safe_path))
    check("child_session_file: no session -> ''",
          bw.child_session_file(d / "none", {"JOBO_BW_SESSION_FILE": str(Path(td) / "absent")}) == ""
          and not (d / "none").exists())
    check("child_session_file: unsafe session file raises UNSAFE_SESSION",
          reason(bw.child_session_file, d, {"JOBO_BW_SESSION_FILE": str(vs5.session_file(mode=0o644))}) == bw.UNSAFE_SESSION)
    check("child_session_file: env beats an unsafe file",
          Path(bw.child_session_file(d, {"BW_SESSION": "k2", "JOBO_BW_SESSION_FILE": str(vs5.session_file(mode=0o644))})).read_text() == "k2")
    again = bw.child_session_file(d, {"BW_SESSION": "k3"})
    check("child_session_file: rewriting replaces the key", Path(again).read_text() == "k3"
          and stat.S_IMODE(os.stat(again).st_mode) == 0o600)

source_env = {"BW_SESSION": "s", "BW_PASSWORD": "p", "BW_CLIENTID": "i", "BW_CLIENTSECRET": "c",
              "JOBO_BW_SESSION_FILE": "/x", "JOBO_BW_BIN": "/bin/bw", "HOME": "/h", "PATH": "/usr/bin"}
kept = bw.child_environment(source_env)
check("child_environment drops every secret name", not any(k in kept for k in bw.SECRET_ENV_NAMES))
check("child_environment drops the session file path", "JOBO_BW_SESSION_FILE" not in kept)
check("child_environment keeps the rest", kept == {"JOBO_BW_BIN": "/bin/bw", "HOME": "/h", "PATH": "/usr/bin"})
check("child_environment does not change its input", source_env["BW_SESSION"] == "s" and len(source_env) == 8)
check("SECRET_ENV_NAMES lists the four", set(bw.SECRET_ENV_NAMES) == {"BW_SESSION", "BW_PASSWORD", "BW_CLIENTID", "BW_CLIENTSECRET"})

# check_vault states
vr = vault_with([login_item(bw.DEFAULT_STANDARD_ITEM, None, "", "pw-std")])
res = bw.check_vault(vr.env())
check("check_vault ready", res.ok and res.state == "ready")
check("check_vault ready detail has no value", "pw-std" not in res.detail)
vr.update(state="locked")
res = bw.check_vault(vr.env())
check("check_vault locked", not res.ok and res.state == "locked" and res.detail == bw.LOCKED)
vr.update(state="unauthenticated")
res = bw.check_vault(vr.env())
check("check_vault not_logged_in", not res.ok and res.state == "not_logged_in" and res.detail == bw.NOT_LOGGED_IN)
vr.update(state="unlocked")
res = bw.check_vault(with_bin(vr, "/nonexistent/bw"))
check("check_vault not_installed", not res.ok and res.state == "not_installed" and res.detail == bw.NOT_INSTALLED)
check("check_vault no session -> locked", bw.check_vault(vr.env(session=False)).state == "locked")
vr.update(items=[])
res = bw.check_vault(vr.env())
check("check_vault no_standard_item", not res.ok and res.state == "no_standard_item" and res.detail == bw.NO_STANDARD)
vr.update(fail_commands=["status"])
check("check_vault no_answer", bw.check_vault(vr.env()).state == "no_answer")
try:
    res.ok = True  # type: ignore[misc]
    frozen = False
except Exception:
    frozen = True
check("check_vault returns a frozen value", frozen)

# --- reasons -----------------------------------------------------------------------------
check("NOT_INSTALLED text is 'Bitwarden CLI is not installed' (no parentheses)",
      bw.NOT_INSTALLED == "Bitwarden CLI is not installed" and "(" not in bw.NOT_INSTALLED and ")" not in bw.NOT_INSTALLED)
check("no reason contains parentheses (the stored needs-you status strips them)",
      all("(" not in r and ")" not in r for r in bw.REASONS))
# needs_you.status_for stores a reason as a hint cut at 60 characters; a longer one loses its advice there
check("every reason is <= 55 characters (the stored needs-you hint is cut at 60)", all(len(r) <= 55 for r in bw.REASONS))
check("ARCHIVED is a reason", bw.ARCHIVED in bw.REASONS and bw.ARCHIVED == "a matching Bitwarden item is archived")
check("NO_STANDARD names the jobo folder", "jobo folder" in bw.NO_STANDARD)
check("FOLDER_AMBIGUOUS is a reason with a fixed text", bw.FOLDER_AMBIGUOUS in bw.REASONS
      and bw.FOLDER_AMBIGUOUS == "several Bitwarden folders have the jobo name")
check("the reasons have their final texts", bw.REASONS == (
    "Bitwarden is locked", "Bitwarden is not logged in", "Bitwarden CLI is not installed",
    "Bitwarden session file is unsafe", "Bitwarden did not answer", "no job-site password item in the jobo folder",
    "several Bitwarden items match this site", "Bitwarden could not save the password",
    "a matching Bitwarden item is archived", "several Bitwarden folders have the jobo name"))
check("reasons are distinct", len(set(bw.REASONS)) == len(bw.REASONS))

# --- [9] the jobo folder ----------------------------------------------------------------
check("default folder name is jobo", bw.folder_name({}) == "jobo" and bw.DEFAULT_FOLDER == "jobo")
check("JOBO_BW_FOLDER overrides the folder name", bw.folder_name({"JOBO_BW_FOLDER": " Applications "}) == "Applications")
check("a blank JOBO_BW_FOLDER falls back to jobo", bw.folder_name({"JOBO_BW_FOLDER": "  "}) == "jobo")
check("Client.folder is the folder name", bw.Client({}).folder == "jobo")

OTHER = "folder-other"
vf9 = vault_with([
    login_item("inside", "scoped.example", "in@x.test", "pw-in", item_id="in1"),
    login_item("outside", "scoped.example", "out@x.test", "pw-out", item_id="out1", folder_id=None),
    login_item("elsewhere", "scoped.example", "else@x.test", "pw-else", item_id="else1", folder_id=OTHER),
    login_item("only-out", "onlyout.example", "out@x.test", "pw-only-out", item_id="out2", folder_id=None),
    login_item("only-else", "onlyelse.example", "out@x.test", "pw-only-else", item_id="else2", folder_id=OTHER),
    login_item(bw.DEFAULT_STANDARD_ITEM, None, "", "pw-std-out", item_id="std-out", folder_id=None),
], folders=[{"object": "folder", "id": JOBO_FOLDER_ID, "name": "jobo"}, {"object": "folder", "id": OTHER, "name": "other"}])
c9 = bw.Client(vf9.env())
check("folder: only the item in the jobo folder is returned for a host used outside too",
      [x.item_id for x in c9.site_logins("scoped.example")] == ["in1"])
check("folder: Login carries its folder id", c9.site_logins("scoped.example")[0].folder_id == JOBO_FOLDER_ID)
check("folder: a login with no folder and the exact host is invisible", c9.site_logins("onlyout.example") == [])
check("folder: a login in another folder and the exact host is invisible", c9.site_logins("onlyelse.example") == [])
check("folder: find_site_login does not see items outside", c9.find_site_login("onlyout.example", "out@x.test") is None)
check("folder: find_site_login does not become ambiguous because of outside items",
      c9.find_site_login("scoped.example", "out@x.test").item_id == "in1")
check("folder: the standard item outside the folder is not the standard item",
      c9.standard_logins() == [] and reason(c9.standard_login) == bw.NO_STANDARD)
log9 = [e["argv"] for e in vf9.argv_log() if e["argv"][1:3] == ["list", "items"]]
check("folder: every items list is asked for the jobo folder id", log9 and all(a[a.index("--folderid") + 1] == JOBO_FOLDER_ID
                                                                               for a in log9))
check("folder: the folder is looked up by name", any(e["argv"][1:5] == ["list", "folders", "--search", "jobo"]
                                                      for e in vf9.argv_log()))
check("folder: nothing was created by the reads", not any("create" in e["argv"] for e in vf9.argv_log()))

before9 = vf9.read()["items"]
for victim in ("out1", "else1", "out2", "std-out", "missing-id"):
    check(f"folder: update_password on {victim} (not in the folder) -> SAVE_FAILED",
          reason(c9.update_password, victim, SENTINEL) == bw.SAVE_FAILED)
check("folder: the vault items outside the folder are unchanged", vf9.read()["items"] == before9)
check("folder: no `edit` ever reached bw for them", not any("edit" in e["argv"] for e in vf9.argv_log()))
check("folder: the refused password was never in argv", not argv_leaks(vf9, SENTINEL))
c9.update_password("in1", SENTINEL2)
check("folder: an item in the folder is editable", vf9.items_in_folder("jobo")[0]["login"]["password"] == SENTINEL2)
check("folder: items_in_folder lists only that folder", {i["id"] for i in vf9.items_in_folder("jobo")} == {"in1"})

# the folder is missing: reads find nothing and create nothing
vm = vault_with([login_item("outside", "missing.example", "u", "pw", item_id="m1", folder_id=None)], folder_exists=False)
cm9 = bw.Client(vm.env())
check("missing folder: vault has no folder", vm.folders() == [])
check("missing folder: site_logins -> []", cm9.site_logins("missing.example") == [])
check("missing folder: archived lookup -> []", cm9.site_logins("missing.example", archived=True) == [])
check("missing folder: standard_logins -> []", cm9.standard_logins() == [] and cm9.standard_logins(archived=True) == [])
check("missing folder: find_site_login -> None", cm9.find_site_login("missing.example", EMAIL) is None)
check("missing folder: standard_login -> NO_STANDARD", reason(cm9.standard_login) == bw.NO_STANDARD)
check("missing folder: check_vault -> no_standard_item", bw.check_vault(vm.env()).state == "no_standard_item")
check("missing folder: update_password -> SAVE_FAILED", reason(cm9.update_password, "m1", "x-pw") == bw.SAVE_FAILED)
check("missing folder: reading created no folder and no item",
      vm.folders() == [] and len(vm.items()) == 1 and not any("create" in e["argv"] for e in vm.argv_log()))
check("missing folder: no items list was even sent", not any(e["argv"][1:3] == ["list", "items"] for e in vm.argv_log()))
check("missing folder: no edit was sent", not any("edit" in e["argv"] for e in vm.argv_log()))

# first create_login creates the folder over stdin, then the item inside it
cnew = bw.Client(vm.env())
first = cnew.create_login("first.example", EMAIL, SENTINEL, "note")
fl = vm.folders()
check("create: the folder was created, named jobo", len(fl) == 1 and fl[0]["name"] == "jobo")
check("create: the item is in the new folder", vm.item_named("first.example")["folderId"] == fl[0]["id"])
all_log = vm.argv_log()
fcreate = [e for e in all_log if e["argv"][1:3] == ["create", "folder"]]
check("create: `bw create folder` ran once, payload on stdin, nothing after `folder` in argv",
      len(fcreate) == 1 and fcreate[0]["argv"] == ["--nointeraction", "create", "folder"] and fcreate[0]["stdin_bytes"] > 0)
check("create: the folder is created before the item",
      [e["argv"][2] for e in all_log if e["argv"][1] == "create"] == ["folder", "item"])
check("create: the new item is found afterwards in the folder",
      [x.item_id for x in bw.Client(vm.env()).site_logins("first.example")] == [first])
cnew.create_login("second.example", EMAIL, SENTINEL2)
check("create: the same client reuses the folder (still one)", len(vm.folders()) == 1
      and vm.item_named("second.example")["folderId"] == fl[0]["id"])
bw.Client(vm.env()).create_login("third.example", EMAIL, SENTINEL2)
check("create: a new client finds and reuses the folder (still one)", len(vm.folders()) == 1
      and vm.item_named("third.example")["folderId"] == fl[0]["id"])
check("create: exactly one folder create over the whole run",
      sum(1 for e in vm.argv_log() if e["argv"][1:3] == ["create", "folder"]) == 1)
check("create: the folder id is the stub's folder-NNN", fl[0]["id"] == "folder-001")
check("create: secrets never in argv", not argv_leaks(vm, SENTINEL) and not argv_leaks(vm, SENTINEL2))
sid9 = bw.Client(vm.env()).create_standard(SENTINEL)
check("create_standard: the standard item is in the jobo folder",
      vm.item_named(bw.DEFAULT_STANDARD_ITEM)["folderId"] == fl[0]["id"] and sid9 == vm.item_named(bw.DEFAULT_STANDARD_ITEM)["id"])
check("create_standard: found by standard_login afterwards", bw.Client(vm.env()).standard_login().item_id == sid9)

# create fails for the folder -> SAVE_FAILED and no item
vm2 = vault_with([], folder_exists=False)
vm2.update(fail_commands=["create"])
check("folder create fails -> SAVE_FAILED", reason(bw.Client(vm2.env()).create_login, "x.example", "u", "pw") == bw.SAVE_FAILED)
check("folder create fails: nothing stored", vm2.folders() == [] and vm2.items() == [])

# a same-named folder in another case is not jobo's folder
vcs = vault_with([login_item("upper", "case.example", "u", "pw-case", item_id="c1", folder_id="folder-up"),
                  login_item(bw.DEFAULT_STANDARD_ITEM, None, "", "pw-std-case", item_id="c2", folder_id="folder-up")],
                 folders=[{"object": "folder", "id": "folder-up", "name": "JOBO"},
                          {"object": "folder", "id": "folder-part", "name": "jobo archive"},
                          {"object": "folder", "id": "folder-part2", "name": "my jobo"}])
ccs = bw.Client(vcs.env())
check("case: the stub's folder search does find JOBO (so only the code can reject it)",
      any(f["id"] == "folder-up" for f in json.loads(subprocess.run(
          [str(bw_test_support.FAKE_BW), "list", "folders", "--search", "jobo"], env=vcs.env(), capture_output=True,
          text=True).stdout)))
check("case: folder_id() does not accept JOBO / 'jobo archive' / 'my jobo'", ccs.folder_id() == "")
check("case: an item in the JOBO folder is invisible", ccs.site_logins("case.example") == [])
check("case: the standard item in the JOBO folder is invisible", ccs.standard_logins() == [])
cnew2 = bw.Client(vcs.env())
cnew2.create_login("fresh-case.example", EMAIL, SENTINEL)
names = [f["name"] for f in vcs.folders()]
check("case: a separate folder jobo was created", names.count("jobo") == 1 and len(names) == 4)
new_folder = next(f["id"] for f in vcs.folders() if f["name"] == "jobo")
check("case: the new item is in it, not in JOBO", vcs.item_named("fresh-case.example")["folderId"] == new_folder
      and new_folder != "folder-up")
check("case: the JOBO item was not touched", vcs.item_named("upper")["login"]["password"] == "pw-case")

# JOBO_BW_FOLDER
vcu = vault_with([login_item("in-jobo", "custom.example", "u", "pw-jobo", item_id="k1")],
                 folders=[{"object": "folder", "id": JOBO_FOLDER_ID, "name": "jobo"}])
ccu = bw.Client(vcu.env(extra={"JOBO_BW_FOLDER": "Applications"}))
check("custom folder: the jobo folder is not scanned", ccu.folder == "Applications" and ccu.site_logins("custom.example") == [])
ccu.create_login("made.example", EMAIL, SENTINEL)
made = next(f for f in vcu.folders() if f["name"] == "Applications")
check("custom folder: created with that name and the item is in it",
      vcu.item_named("made.example")["folderId"] == made["id"] and len(vcu.folders()) == 2)
check("custom folder: the new item is found by a custom-folder client, not by a default one",
      [x.item_id for x in ccu.site_logins("made.example")] == ["item-002"]
      and bw.Client(vcu.env()).site_logins("made.example") == [])

# --- [10] archived items -----------------------------------------------------------------
va = vault_with([
    login_item("live", "live.example", "u", "pw-live", item_id="a-live"),
    login_item("old", "arch.example", "u", "pw-arch", item_id="a-arch", archived=True),
    login_item("old-out", "archout.example", "u", "pw-archout", item_id="a-out", archived=True, folder_id=None),
    login_item("old-else", "archelse.example", "u", "pw-archelse", item_id="a-else", archived=True, folder_id=OTHER),
    login_item(bw.DEFAULT_STANDARD_ITEM, None, "", "pw-std-arch", item_id="a-std", archived=True),
], folders=[{"object": "folder", "id": JOBO_FOLDER_ID, "name": "jobo"}, {"object": "folder", "id": OTHER, "name": "other"}])
ca = bw.Client(va.env())
check("archived: a normal lookup does not return an archived item", ca.site_logins("arch.example") == [])
check("archived: ... nor the archived standard item", ca.standard_logins() == [] and reason(ca.standard_login) == bw.NO_STANDARD)
found_a = ca.site_logins("arch.example", archived=True)
check("archived: archived=True returns it, flagged archived", [x.item_id for x in found_a] == ["a-arch"] and found_a[0].archived)
check("archived: a live item is not archived", ca.site_logins("live.example")[0].archived is False)
check("archived: archived=True does not return a live item", ca.site_logins("live.example", archived=True) == [])
check("archived: archived=True is still scoped to the folder (no folder / other folder)",
      ca.site_logins("archout.example", archived=True) == [] and ca.site_logins("archelse.example", archived=True) == [])
check("archived: standard_logins(archived=True) finds the archived standard item in the folder",
      [x.item_id for x in ca.standard_logins(archived=True)] == ["a-std"])
check("archived: find_site_login ignores archived items", ca.find_site_login("arch.example", EMAIL) is None)
list_calls = [e["argv"] for e in va.argv_log() if e["argv"][1:3] == ["list", "items"]]
arch_calls = [a for a in list_calls if "--archived" in a]
norm_calls = [a for a in list_calls if "--archived" not in a]
check("archived: the archived call is combined with --folderid (bw ANDs the state filter with the folder)",
      arch_calls and all("--folderid" in a and a[a.index("--folderid") + 1] == JOBO_FOLDER_ID for a in arch_calls))
check("archived: the normal call uses --folderid and no --archived", norm_calls and all("--folderid" in a for a in norm_calls))
check("archived: every archived call still has a --search", all("--search" in a for a in arch_calls))

# --- [11] the stub itself is like real bw -----------------------------------------------
def stub(vault: Vault, *args: str, session: bool = True):
    done = subprocess.run([str(bw_test_support.FAKE_BW), "--nointeraction", *args], env=vault.env(session=session),
                          capture_output=True, text=True)
    return done.returncode, done.stdout, done.stderr


def stub_ids(vault: Vault, *args: str) -> list[str]:
    code, out, _ = stub(vault, "list", "items", *args)
    return sorted(i["id"] for i in json.loads(out)) if code == 0 else ["ERR"]


vs11 = vault_with([
    login_item("Alpha", "alpha.example", "Pat.User@x.test", "pw-1", item_id="s-alpha"),
    login_item("beta", "beta.example", "u", "pw-2", item_id="s-beta", folder_id=None),
    login_item("gamma", "gamma.example", "u", "pw-3", item_id="s-gamma", archived=True),
    login_item("delta", "delta.example", "u", "pw-4", item_id="s-delta", archived=True, folder_id=None),
    login_item("epsilon", "epsilon.example", "u", "pw-5", item_id="s-eps", folder_id=OTHER),
], folders=[{"object": "folder", "id": JOBO_FOLDER_ID, "name": "jobo"}, {"object": "folder", "id": OTHER, "name": "other"}])
d11 = vs11.read()
byid = {i["id"]: i for i in d11["items"]}
byid["s-alpha"]["login"]["uris"] = [{"match": 1, "uri": "https://alpha.example/careers/pathword?q=queryword"}]
byid["s-alpha"]["notes"] = "Remember the NOTEWORD"
d11["items"] = list(byid.values())
vs11.write(d11)
check("stub: a search matches the item name (case-insensitive)", stub_ids(vs11, "--search", "ALPHA") == ["s-alpha"])
check("stub: a search matches the URI host", stub_ids(vs11, "--search", "alpha.example") == ["s-alpha"])
check("stub: a search does NOT match the URI path", stub_ids(vs11, "--search", "pathword") == [])
check("stub: a search does NOT match the URI query", stub_ids(vs11, "--search", "queryword") == [])
check("stub: a search does NOT match the scheme", stub_ids(vs11, "--search", "https") == [])
check("stub: a search matches the username (a login's subtitle)", stub_ids(vs11, "--search", "pat.user") == ["s-alpha"])
check("stub: a search matches the notes", stub_ids(vs11, "--search", "noteword") == ["s-alpha"])
check("stub: every term must match (AND)", stub_ids(vs11, "--search", "alpha nothing") == []
      and stub_ids(vs11, "--search", "alpha pat.user") == ["s-alpha"])
check("stub: an empty search lists all non-archived items", stub_ids(vs11, "--search", "") == ["s-alpha", "s-beta", "s-eps"])
check("stub: a normal list hides archived items", "s-gamma" not in stub_ids(vs11) and "s-delta" not in stub_ids(vs11))
check("stub: --archived shows only archived items", stub_ids(vs11, "--archived") == ["s-delta", "s-gamma"])
check("stub: --archived + --search narrows", stub_ids(vs11, "--archived", "--search", "gamma") == ["s-gamma"])
check("stub: --folderid filters by folder", stub_ids(vs11, "--folderid", JOBO_FOLDER_ID) == ["s-alpha"])
check("stub: --folderid null is the items without a folder", stub_ids(vs11, "--folderid", "null") == ["s-beta"])
check("stub: --search AND --folderid", stub_ids(vs11, "--search", "beta", "--folderid", JOBO_FOLDER_ID) == []
      and stub_ids(vs11, "--search", "alpha", "--folderid", JOBO_FOLDER_ID) == ["s-alpha"])
check("stub: --archived with --folderid is the archived items OF that folder (state filter ANDed, real bw)",
      stub_ids(vs11, "--archived", "--folderid", JOBO_FOLDER_ID) == ["s-gamma"]
      and stub_ids(vs11, "--archived", "--folderid", "null") == ["s-delta"]
      and stub_ids(vs11, "--archived", "--folderid", OTHER) == [])
check("stub: get item returns an archived item", json.loads(stub(vs11, "get", "item", "s-gamma")[1])["id"] == "s-gamma")
code_nf, _, err_nf = stub(vs11, "get", "item", "s-none")
check("stub: get item of an unknown id fails", code_nf == 1 and "Not found" in err_nf)
folders_out = json.loads(stub(vs11, "list", "folders")[1])
check("stub: list folders includes real bw's 'No Folder' entry", any(f["name"] == "No Folder" and f["id"] is None for f in folders_out)
      and {f["name"] for f in folders_out} >= {"jobo", "other"})
check("stub: list folders --search is a case-insensitive contains",
      [f["name"] for f in json.loads(stub(vs11, "list", "folders", "--search", "JOB")[1])] == ["jobo"])
check("stub: locked vault -> list folders fails", stub(vault_with([], state="locked"), "list", "folders")[0] == 1)
check("stub: no session -> list items fails", stub(vs11, "list", "items", session=False)[0] == 1)

# edit item: history is the stub's own, whatever is sent
forged = {"object": "item", "type": 1, "name": "Alpha", "folderId": JOBO_FOLDER_ID,
          "login": {"username": "u", "password": "pw-new", "uris": []},
          "passwordHistory": [{"lastUsedDate": "2000-01-01T00:00:00.000Z", "password": "FORGED"}]}
payload = base64.b64encode(json.dumps(forged).encode()).decode()
code_e, out_e, _ = stub(vs11, "edit", "item", "s-alpha", payload)
hist_e = json.loads(out_e).get("passwordHistory") or []
check("stub edit: a sent passwordHistory is ignored, the old password is appended instead",
      code_e == 0 and [h["password"] for h in hist_e] == ["pw-1"] and "FORGED" not in out_e)
forged["login"]["password"] = "pw-newer"
hist_e = json.loads(stub(vs11, "edit", "item", "s-alpha", base64.b64encode(json.dumps(forged).encode()).decode())[1])["passwordHistory"]
check("stub edit: a second change gives two entries, newest first", [h["password"] for h in hist_e] == ["pw-new", "pw-1"])
forged["login"]["password"] = "pw-newer"
hist_e = json.loads(stub(vs11, "edit", "item", "s-alpha", base64.b64encode(json.dumps(forged).encode()).decode())[1])["passwordHistory"]
check("stub edit: an unchanged password adds nothing", [h["password"] for h in hist_e] == ["pw-new", "pw-1"])
forged_create = dict(forged, passwordHistory=[{"lastUsedDate": "2000-01-01T00:00:00.000Z", "password": "FORGED"}])
forged_create.pop("id", None)
out_c = stub(vs11, "create", "item", base64.b64encode(json.dumps(forged_create).encode()).decode())[1]
check("stub create: a sent passwordHistory is ignored", "FORGED" not in out_c and "passwordHistory" not in json.loads(out_c))
check("stub create folder: stdin payload, folder-NNN id", json.loads(subprocess.run(
    [str(bw_test_support.FAKE_BW), "create", "folder"], env=vs11.env(), input=base64.b64encode(b'{"name": "x"}').decode(),
    capture_output=True, text=True).stdout)["id"] == "folder-001")

# --- [12] --archived needs Premium; two folders named jobo; a bw that ORs the folder filter ---------------
# [12a] real bw: `options.archived = userCanArchive && options.archived`. Without Premium --archived is ignored and
# the NORMAL items are listed; the client's archivedDate check in code must then leave nothing.
ARCH_ITEMS = [
    login_item("old", "arch.example", "u", "pw-arch", item_id="p-arch", archived=True),
    login_item("live", "live.example", "u", "pw-live", item_id="p-live"),
    login_item(bw.DEFAULT_STANDARD_ITEM, None, "", "pw-std-arch", item_id="p-std", archived=True),
]
vpf = vault_with(ARCH_ITEMS, premium=False)
check("stub premium=False: --archived is ignored, the normal items come back",
      stub_ids(vpf, "--archived") == ["p-live"] and stub_ids(vpf, "--archived", "--search", "arch.example") == [])
check("stub premium=False: a normal list is the same as always", stub_ids(vpf) == ["p-live"])
vpt = vault_with(ARCH_ITEMS)  # premium defaults to True
check("stub premium=True (default): --archived lists the archived items", stub_ids(vpt, "--archived") == ["p-arch", "p-std"])
check("the vault.json premium key defaults to true and is written", vpt.read()["premium"] is True and vpf.read()["premium"] is False)

cpf = bw.Client(vpf.env())
check("no Premium: an archived item cannot be found (archived lookup -> [])", cpf.site_logins("arch.example", archived=True) == [])
check("no Premium: ... and a normal lookup does not show it either", cpf.site_logins("arch.example") == [])
check("no Premium: the archived listing never returns a LIVE item bw listed instead (code filters on archivedDate)",
      cpf.site_logins("live.example", archived=True) == [])
check("no Premium: standard_logins(archived=True) -> [] and the archived standard item is not usable",
      cpf.standard_logins(archived=True) == [] and cpf.standard_logins() == [] and reason(cpf.standard_login) == bw.NO_STANDARD)
check("no Premium: a live item is still found", [x.item_id for x in cpf.site_logins("live.example")] == ["p-live"])
check("no Premium: the client did send --archived (it cannot know)",
      any("--archived" in e["argv"] for e in vpf.argv_log() if e["argv"][1:3] == ["list", "items"]))
cpt = bw.Client(vpt.env())
check("Premium: the archived item is found, flagged archived",
      [(x.item_id, x.archived) for x in cpt.site_logins("arch.example", archived=True)] == [("p-arch", True)])
check("Premium: a live item is not returned by the archived lookup", cpt.site_logins("live.example", archived=True) == [])
check("Premium: the archived standard item is listed by standard_logins(archived=True)",
      [x.item_id for x in cpt.standard_logins(archived=True)] == ["p-std"])

# [12b] two folders called jobo: refuse everything, create nothing; a nested folder is another name
TWO = [{"object": "folder", "id": "folder-a", "name": "jobo"}, {"object": "folder", "id": "folder-b", "name": "jobo"}]
vtw = vault_with([login_item("a", "twice.example", "u", "pw-a", item_id="t-a", folder_id="folder-a"),
                  login_item("b", "twice.example", "u", "pw-b", item_id="t-b", folder_id="folder-b"),
                  login_item(bw.DEFAULT_STANDARD_ITEM, None, "", "pw-std-two", item_id="t-std", folder_id="folder-a")],
                 folders=TWO)
before_tw = (vtw.read()["items"], vtw.folders())
ctw = bw.Client(vtw.env())
for label, fn, args in [
        ("site_logins", ctw.site_logins, ("twice.example",)),
        ("site_logins(archived)", lambda h: ctw.site_logins(h, archived=True), ("twice.example",)),
        ("find_site_login", ctw.find_site_login, ("twice.example", EMAIL)),
        ("standard_logins", ctw.standard_logins, ()),
        ("standard_login", ctw.standard_login, ()),
        ("folder_id", ctw.folder_id, ()),
        ("update_password", ctw.update_password, ("t-a", SENTINEL))]:
    check(f"two jobo folders: {label} -> FOLDER_AMBIGUOUS", reason(fn, *args) == bw.FOLDER_AMBIGUOUS)
check("two jobo folders: folder_id(create=True) -> FOLDER_AMBIGUOUS, never a third folder",
      reason(ctw.folder_id, create=True) == bw.FOLDER_AMBIGUOUS)
check("two jobo folders: create_login -> FOLDER_AMBIGUOUS", reason(ctw.create_login, "new.example", EMAIL, SENTINEL) == bw.FOLDER_AMBIGUOUS)
check("two jobo folders: create_standard -> FOLDER_AMBIGUOUS", reason(ctw.create_standard, SENTINEL) == bw.FOLDER_AMBIGUOUS)
check("two jobo folders: a fresh client says the same", reason(bw.Client(vtw.env()).site_logins, "twice.example") == bw.FOLDER_AMBIGUOUS)
check("two jobo folders: check_vault says folder_ambiguous with the plain reason",
      bw.check_vault(vtw.env()).state == "folder_ambiguous" and bw.check_vault(vtw.env()).detail == bw.FOLDER_AMBIGUOUS)
log_tw = vtw.argv_log()
check("two jobo folders: no create and no edit was ever sent",
      not any(e["argv"][1] in ("create", "edit") for e in log_tw if len(e["argv"]) > 1))
check("two jobo folders: no items were listed (nothing is read from a guessed folder)",
      not any(e["argv"][1:3] == ["list", "items"] for e in log_tw))
check("two jobo folders: the vault is unchanged", (vtw.read()["items"], vtw.folders()) == before_tw)
check("two jobo folders: no password reached argv", not argv_leaks(vtw, SENTINEL))

# nested jobo/sub is a different name: not used, not an error
VNEST = [{"object": "folder", "id": JOBO_FOLDER_ID, "name": "jobo"}, {"object": "folder", "id": "folder-sub", "name": "jobo/sub"}]
vne = vault_with([login_item("top", "nest.example", "u", "pw-top", item_id="n-top"),
                  login_item("sub", "subonly.example", "u", "pw-sub", item_id="n-sub", folder_id="folder-sub"),
                  login_item("sub2", "nest.example", "u2", "pw-sub2", item_id="n-sub2", folder_id="folder-sub")], folders=VNEST)
cne = bw.Client(vne.env())
check("nested folder: only the item in `jobo` is returned, the one in `jobo/sub` is invisible",
      [x.item_id for x in cne.site_logins("nest.example")] == ["n-top"] and cne.site_logins("subonly.example") == [])
check("nested folder: the folder is the exact jobo one", cne.folder_id() == JOBO_FOLDER_ID)
check("nested folder: a subfolder item is not editable", reason(cne.update_password, "n-sub", SENTINEL) == bw.SAVE_FAILED)
vns = vault_with([login_item("sub", "subonly.example", "u", "pw-sub", item_id="s1", folder_id="folder-sub")],
                 folders=[{"object": "folder", "id": "folder-sub", "name": "jobo/sub"}])
cns = bw.Client(vns.env())
check("only jobo/sub exists: reads find nothing and are not an ambiguity",
      cns.site_logins("subonly.example") == [] and cns.folder_id() == "")
cns.create_login("made-sub.example", EMAIL, SENTINEL)
check("only jobo/sub exists: a real folder named jobo is created and used, not the subfolder",
      sorted(f["name"] for f in vns.folders()) == ["jobo", "jobo/sub"]
      and (vns.item_named("made-sub.example") or {}).get("folderId") not in ("folder-sub", None))

# [12c] a bw that ORs --folderid with another filter returns items from everywhere: the code filter must hold
OUT = "folder-out"
IGN_ITEMS = [
    login_item("inside", "ign-in.example", "u", "pw-in", item_id="g-in"),
    login_item("outside", "ign-out.example", "u", "pw-out", item_id="g-out", folder_id=OUT),
    login_item("nofolder", "ign-out.example", "u2", "pw-nf", item_id="g-nf", folder_id=None),
    login_item("outside-old", "ign-arch.example", "u", "pw-oa", item_id="g-oa", folder_id=OUT, archived=True),
    login_item(bw.DEFAULT_STANDARD_ITEM, None, "", "pw-std-out", item_id="g-std", folder_id=OUT),
]
vig = vault_with(IGN_ITEMS, ignore_filters=True,
                 folders=[{"object": "folder", "id": JOBO_FOLDER_ID, "name": "jobo"}, {"object": "folder", "id": OUT, "name": "out"}])
check("stub ignore_filters: --folderid no longer narrows the list (positive control for the client test below)",
      stub_ids(vig, "--search", "ign-out.example", "--folderid", JOBO_FOLDER_ID) == ["g-nf", "g-out"]
      and stub_ids(vig, "--search", "ign-arch.example", "--archived", "--folderid", JOBO_FOLDER_ID) == ["g-oa"])
check("stub ignore_filters: off by default", stub_ids(vault_with(IGN_ITEMS), "--search", "ign-out.example", "--folderid", JOBO_FOLDER_ID) == [])
cig = bw.Client(vig.env())
check("ignore_filters: an item OUTSIDE the folder with the exact host is not returned",
      cig.site_logins("ign-out.example") == [] and cig.find_site_login("ign-out.example", "u") is None)
check("ignore_filters: nor an archived one outside the folder", cig.site_logins("ign-arch.example", archived=True) == [])
check("ignore_filters: nor the standard item outside the folder",
      cig.standard_logins() == [] and reason(cig.standard_login) == bw.NO_STANDARD)
check("ignore_filters: an item inside the folder is still returned", [x.item_id for x in cig.site_logins("ign-in.example")] == ["g-in"])
before_ig = vig.read()["items"]
check("ignore_filters: update_password on the item outside the folder -> SAVE_FAILED",
      reason(cig.update_password, "g-out", SENTINEL) == bw.SAVE_FAILED)
check("ignore_filters: the outside item is unchanged and no edit was sent",
      vig.read()["items"] == before_ig and not any("edit" in e["argv"] for e in vig.argv_log()))

bw_test_support.cleanup()
print(f"{PASSED}/{PASSED + FAILED} passed")
sys.exit(1 if FAILED else 0)
