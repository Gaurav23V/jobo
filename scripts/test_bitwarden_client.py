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
from bw_test_support import Vault, login_item  # noqa: E402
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

repo_dir = Path(tempfile.mkdtemp(prefix="bwtest-", dir=bw.REPO))
try:
    inrepo = repo_dir / "bw_session"
    inrepo.write_text(tok)
    os.chmod(inrepo, 0o600)
    check("session file inside the repo -> UNSAFE_SESSION", reason(bw.Client(envf(inrepo)).status) == bw.UNSAFE_SESSION)
    check("check_vault says unsafe_session", bw.check_vault(envf(inrepo)).state == "unsafe_session")
finally:
    import shutil
    shutil.rmtree(repo_dir, ignore_errors=True)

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
check("lock: all six lookups completed", sum(1 for e in lines if "list" in e["argv"]) == 6)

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

bw_test_support.cleanup()
print(f"{PASSED}/{PASSED + FAILED} passed")
sys.exit(1 if FAILED else 0)
