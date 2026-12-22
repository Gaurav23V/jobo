#!/usr/bin/env python
"""`jobo passwords import`: old secrets.json passwords -> Bitwarden, against the stub vault only.

  [1] nothing legacy -> says so, never touches bw
  [2] dry run (the default): exact output, hosts only, no value / length / hint; nothing written
  [3] --yes: the standard item and one login per host (username = candidate email, URI, notes)
  [4] skip what exists (exact host; the standard item), idempotent second run
  [5] Bitwarden unavailable (locked, not logged in, no bw): fixed reason, non-zero, nothing written
  [6] a failing save: reported by host, fixed reason, non-zero, no value
  [9] the jobo folder: items are created in it (the folder on --yes only, never on a dry run), "exists" is
      decided inside it, archived items count, same host outside the folder does not
  [7] (every section above also checks the sentinel passwords never reach output or argv)
  [8] end to end through `main.py passwords import` in a subprocess

Offline: stub bw (scripts/fake_bw.py), a temporary copy of personal.example, no network.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bw_test_support  # noqa: E402  (first: stub bw, tripwire on the real one)

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from bw_test_support import JOBO_FOLDER_ID, Vault, login_item  # noqa: E402

PERSONAL = Path(tempfile.mkdtemp(prefix="jobo-pwimport-"))
shutil.copytree(REPO / "personal.example", PERSONAL / "p")
os.environ["JOBO_PERSONAL_DIR"] = str(PERSONAL / "p")
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ.pop("JOBO_CHROME_BIN", None)

from module4 import bitwarden as bw  # noqa: E402
from module4 import passwords_import as importer  # noqa: E402
from policy import personal  # noqa: E402

PASSED = FAILED = 0
STD_PW = "Std-Sentinel-3391!aQ"
PW_A = "SiteA-Sentinel-7712#bR"
PW_B = "SiteB-Sentinel-5504$cS"
PW_C = "SiteC-Sentinel-8826%dT"
SENTINELS = (STD_PW, PW_A, PW_B, PW_C)
EMAIL = "alex.example@example.com"
STD_NAME = bw.DEFAULT_STANDARD_ITEM


def check(name: str, cond: object) -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
    else:
        FAILED += 1
        print(f"FAIL: {name}")


def set_secrets(data: dict) -> None:
    (PERSONAL / "p" / "secrets.json").write_text(json.dumps(data))
    personal.reload()


def secrets_all() -> dict:
    return {"account_password": STD_PW,
            "site_passwords": {"a.example": PW_A, "Jobs.B.Example": PW_B, "acme.myworkdayjobs.com": PW_C}}


def do(vault: Vault, *, yes: bool = False, env: dict | None = None) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = importer.run(yes=yes, client=bw.Client(env or vault.env()), echo=lines.append)
    return code, lines


def no_secret(*texts: str) -> bool:
    blob = "\n".join(texts)
    return not any(s in blob or s.lower() in blob.lower() for s in SENTINELS)


def calls(vault: Vault, word: str) -> list[dict]:
    return [e for e in vault.argv_log() if word in e["argv"]]


# --- [1] nothing legacy -----------------------------------------------------------------
set_secrets({})
v = Vault([])
code, out = do(v)
check("nothing legacy: exit 0", code == 0)
check("nothing legacy: says so", out == ["Nothing to import: secrets.json holds no old job-site passwords."])
check("nothing legacy: bw was never called", v.argv_log() == [])
set_secrets({"account_password": "", "site_passwords": {"nodot": "x", "empty.example": ""}})
check("empty / hostless entries count as nothing", do(v)[1][0].startswith("Nothing to import"))
check("the helper agrees: has_legacy_passwords is false", not personal.has_legacy_passwords())

# --- [2] dry run ------------------------------------------------------------------------
set_secrets(secrets_all())
v = Vault([])
before = v.read()
code, out = do(v)
want = [f"would create: {STD_NAME}", "would create: a.example", "would create: acme.myworkdayjobs.com",
        "would create: jobs.b.example",
        "4 to create, 0 already in Bitwarden.",
        "Dry run: nothing was written. Run `jobo passwords import --yes` to write."]
check("dry run: exit 0", code == 0)
check("dry run: exact output (hosts and item name only)", out == want)
check("dry run: vault file unchanged", v.read() == before)
check("dry run: no create/edit call", not calls(v, "create") and not calls(v, "edit"))
check("dry run: no sentinel in output", no_secret(*out))
check("dry run: no sentinel in argv log", no_secret(v.argv_text()))
check("dry run: output has no digit but the counts", not re.search(r"\d", "\n".join(out[:4])))
check("dry run: bw was only read (status/sync/list)",
      all(e["argv"][1] in ("status", "sync", "list") for e in v.argv_log()))

# --- [3] --yes --------------------------------------------------------------------------
code, out = do(v, yes=True)
items = v.items()
std = v.item_named(STD_NAME)
check("--yes: exit 0", code == 0)
check("--yes: 4 items created", len(items) == 4)
check("--yes: all four are in the jobo folder", len(v.items_in_folder("jobo")) == 4)
check("--yes: no folder was created (it existed)", len(v.folders()) == 1)
check("--yes: standard item holds the standard password", std is not None and std["login"]["password"] == STD_PW)
check("--yes: standard item has no URI", std["login"]["uris"] == [])
check("--yes: standard item is a login", std["type"] == 1)
for host, pw in (("a.example", PW_A), ("jobs.b.example", PW_B), ("acme.myworkdayjobs.com", PW_C)):
    it = v.item_named(host)
    check(f"--yes: item for {host} exists", it is not None)
    if it is None:
        continue
    check(f"--yes: {host} password", it["login"]["password"] == pw)
    check(f"--yes: {host} username is the candidate email", it["login"]["username"] == EMAIL)
    check(f"--yes: {host} URI", it["login"]["uris"] == [{"match": 1, "uri": f"https://{host}"}])
    check(f"--yes: {host} notes say imported by jobo", it["notes"].startswith("imported by jobo from secrets.json on 20"))
check("--yes: host names are lowercased (Jobs.B.Example -> jobs.b.example)", v.item_named("Jobs.B.Example") is None)
check("--yes: output lists what was created",
      [x for x in out if x.startswith("created: ")] ==
      [f"created: {STD_NAME}", "created: a.example", "created: acme.myworkdayjobs.com", "created: jobs.b.example"])
check("--yes: no 'would create' lines", not any(x.startswith("would create") for x in out))
check("--yes: summary line", "Created 4 item(s) in Bitwarden." in out)
check("--yes: reminder that secrets.json still has the old passwords",
      any("secrets.json still holds the old passwords" in x and "ignores them" in x for x in out))
check("--yes: no sentinel in output", no_secret(*out))
check("--yes: secrets only on stdin (argv log clean)", no_secret(v.argv_text()))
creates = calls(v, "create")
check("--yes: 4 `bw create item` calls with a stdin payload", len(creates) == 4 and all(e["stdin_bytes"] > 0 for e in creates))
check("--yes: the new items are found by the client again",
      [x.item_id for x in bw.Client(v.env()).site_logins("jobs.b.example")] == [v.item_named("jobs.b.example")["id"]]
      and bw.Client(v.env()).standard_login().password == STD_PW)
check("--yes: secrets.json itself is untouched",
      json.loads((PERSONAL / "p" / "secrets.json").read_text()) == secrets_all())

# --- [4] skip what exists; idempotent ---------------------------------------------------
snapshot = v.read()["items"]
n_creates = len(calls(v, "create"))
code, out = do(v, yes=True)
check("second run: exit 0", code == 0)
check("second run: all four skipped", [x for x in out if x.startswith("skip (exists)")] == [
    f"skip (exists): {STD_NAME}", "skip (exists): a.example", "skip (exists): acme.myworkdayjobs.com",
    "skip (exists): jobs.b.example"])
check("second run: says nothing to write", "0 to create, 4 already in Bitwarden." in out and "Nothing to write." in out)
check("second run: vault unchanged", v.read()["items"] == snapshot)
check("second run: no new create call", len(calls(v, "create")) == n_creates)
check("second run: no reminder (nothing was written)", not any("still holds" in x for x in out))
code, out = do(v)
check("second dry run: nothing would be created, exit 0", code == 0 and not any(x.startswith("would create") for x in out)
      and "Dry run" not in "\n".join(out))

# an item for another tenant, or a lookalike host, does not count as existing
v = Vault([login_item("other tenant", "other.myworkdayjobs.com", "x@x.test", "pw-o"),
           login_item("lookalike", "notacme.myworkdayjobs.com", "x@x.test", "pw-l"),
           login_item("www one", "www.a.example", "x@x.test", "pw-www")])
code, out = do(v, yes=True)
check("other tenant / lookalike host does not block the import",
      v.item_named("acme.myworkdayjobs.com") is not None and "created: acme.myworkdayjobs.com" in out)
check("an item for www.<host> counts as existing", "skip (exists): a.example" in out and v.item_named("a.example") is None)
check("existing item left alone (password kept)", v.item_named("www one")["login"]["password"] == "pw-www")

# the standard item already there (and another site item): only the rest is created
v = Vault([login_item(STD_NAME, None, "", "pw-have-it"), login_item("mine", "a.example", EMAIL, "pw-mine")])
code, out = do(v, yes=True)
check("standard item present: skipped, not replaced", f"skip (exists): {STD_NAME}" in out
      and v.item_named(STD_NAME)["login"]["password"] == "pw-have-it")
check("site item present: skipped", "skip (exists): a.example" in out and v.item_named("a.example") is None)
check("the others are created", v.item_named("jobs.b.example") is not None and len(v.items()) == 4)
check("standard item present: a single standard item remains", sum(1 for i in v.items() if i["name"] == STD_NAME) == 1)

# the standard item name follows JOBO_BW_STANDARD_ITEM
v = Vault([])
env = v.env(extra={"JOBO_BW_STANDARD_ITEM": "my own item"})
code, out = do(v, yes=True, env=env)
check("custom standard item name is used", v.item_named("my own item") is not None and v.item_named(STD_NAME) is None)

# only some keys present
set_secrets({"account_password": STD_PW})
v = Vault([])
code, out = do(v)
check("only account_password: just the standard item", out[0] == f"would create: {STD_NAME}" and out[1].startswith("1 to create"))
set_secrets({"site_passwords": {"only.example": PW_A}})
v = Vault([])
code, out = do(v, yes=True)
check("only site_passwords: no standard item created", v.item_named(STD_NAME) is None
      and v.item_named("only.example") is not None and len(v.items()) == 1)

# --- [5] Bitwarden unavailable ----------------------------------------------------------
set_secrets(secrets_all())
for label, kw, reason in (("locked", {"state": "locked"}, bw.LOCKED),
                          ("not logged in", {"state": "unauthenticated"}, bw.NOT_LOGGED_IN)):
    for yes in (False, True):
        v = Vault([], **kw)
        before = v.read()
        code, out = do(v, yes=yes)
        check(f"{label} (yes={yes}): non-zero exit", code != 0)
        check(f"{label} (yes={yes}): prints the fixed reason", out == [f"Cannot import: {reason}."])
        check(f"{label} (yes={yes}): vault untouched, no create", v.read() == before and not calls(v, "create"))
        check(f"{label} (yes={yes}): no secret in output or argv", no_secret(*out, v.argv_text()))
v = Vault([])
code, out = do(v, yes=True, env=v.env(session=False))
check("no session: non-zero, 'Bitwarden is locked'", code != 0 and out == [f"Cannot import: {bw.LOCKED}."])
env = v.env()
env["JOBO_BW_BIN"] = "/nonexistent/dir/bw"
code, out = do(v, yes=True, env=env)
check("no bw installed: non-zero, fixed reason", code != 0 and out == [f"Cannot import: {bw.NOT_INSTALLED}."])
sess = v.session_file(mode=0o644)
code, out = do(v, yes=True, env=v.env(session=False, extra={"JOBO_BW_SESSION_FILE": str(sess)}))
check("unsafe session file: non-zero, fixed reason", code != 0 and out == [f"Cannot import: {bw.UNSAFE_SESSION}."])
v = Vault([])
v.update(fail_commands=["list"])
code, out = do(v, yes=True)
check("bw not answering: non-zero, fixed reason", code != 0 and out == [f"Cannot import: {bw.NO_ANSWER}."])

# --- [6] a failing save -----------------------------------------------------------------
v = Vault([])
v.update(fail_commands=["create"])
code, out = do(v, yes=True)
check("save failure: non-zero", code != 0)
check("save failure: one failed line per item, fixed reason",
      [x for x in out if x.startswith("failed:")] == [
          f"failed: {STD_NAME} ({bw.SAVE_FAILED})", f"failed: a.example ({bw.SAVE_FAILED})",
          f"failed: acme.myworkdayjobs.com ({bw.SAVE_FAILED})", f"failed: jobs.b.example ({bw.SAVE_FAILED})"])
check("save failure: nothing created, no reminder", v.items() == [] and not any("still holds" in x for x in out))
check("save failure: no secret anywhere", no_secret(*out, v.argv_text()))
v.update(fail_commands=[])
code, out = do(v, yes=True)
check("after the failure is fixed a re-run creates everything", code == 0 and len(v.items()) == 4)

v = Vault([])  # the vault locks after the second site item is written
real_create = bw.Client.create_login
state = {"n": 0}


def flaky(self, host, username, password, notes=""):
    state["n"] += 1
    if state["n"] == 2:
        raise bw.BitwardenUnavailable(bw.LOCKED)
    return real_create(self, host, username, password, notes)


bw.Client.create_login = flaky
try:
    code, out = do(v, yes=True)
finally:
    bw.Client.create_login = real_create
check("vault locks mid-way: non-zero, says why, stops (the next host is not tried)",
      code != 0 and f"failed: acme.myworkdayjobs.com ({bw.LOCKED})" in out and not any("jobs.b.example" in x for x in out))
check("vault locks mid-way: the first two items were created", v.item_named(STD_NAME) is not None
      and v.item_named("a.example") is not None)

# --- [9] the jobo folder ----------------------------------------------------------------
set_secrets(secrets_all())
OUT_FOLDER = {"object": "folder", "id": "folder-other", "name": "other"}
# a dry run with no folder: prints the same lines and creates nothing (no folder either)
v = Vault([], folder_exists=False)
before = v.read()
code, out = do(v)
check("no folder, dry run: same lines as with a folder", out == want and code == 0)
check("no folder, dry run: no folder and no item created", v.folders() == [] and v.items() == [] and v.read() == before)
check("no folder, dry run: no `create` call", not calls(v, "create"))
check("no folder, dry run: no 'would create folder' line", not any("folder" in x for x in out))
# --yes creates the folder once, then all four items in it
code, out = do(v, yes=True)
check("no folder, --yes: exit 0 and four created lines", code == 0 and len([x for x in out if x.startswith("created: ")]) == 4)
check("no folder, --yes: exactly one folder, named jobo", [f["name"] for f in v.folders()] == ["jobo"])
fid = v.folders()[0]["id"]
check("no folder, --yes: every item is in the new folder", len(v.items()) == 4 and all(i["folderId"] == fid for i in v.items()))
check("no folder, --yes: `bw create folder` ran once, before the items, payload on stdin",
      [e["argv"][2] for e in calls(v, "create")] == ["folder", "item", "item", "item", "item"]
      and calls(v, "create")[0]["argv"] == ["--nointeraction", "create", "folder"] and calls(v, "create")[0]["stdin_bytes"] > 0)
check("no folder, --yes: no output line mentions the folder", not any("folder" in x for x in out))
check("no folder, --yes: no sentinel anywhere", no_secret(*out, v.argv_text()))
# idempotent: the second run, with the folder now there
n_before = len(calls(v, "create"))
code, out = do(v, yes=True)
check("no folder, second --yes: four skips, nothing created, still one folder",
      code == 0 and out.count("skip (exists): " + "a.example") == 1 and len([x for x in out if x.startswith("skip (exists)")]) == 4
      and len(calls(v, "create")) == n_before and len(v.folders()) == 1 and len(v.items()) == 4)

# the same hosts OUTSIDE the folder (no folder / another folder) do not make the import skip
v = Vault([login_item(STD_NAME, None, "", "pw-out-std", item_id="o-std", folder_id=None),
           login_item("a", "a.example", EMAIL, "pw-out-a", item_id="o-a", folder_id=None),
           login_item("b", "jobs.b.example", EMAIL, "pw-out-b", item_id="o-b", folder_id="folder-other"),
           login_item("c", "acme.myworkdayjobs.com", EMAIL, "pw-out-c", item_id="o-c", folder_id="folder-other")],
          folders=[{"object": "folder", "id": JOBO_FOLDER_ID, "name": "jobo"}, OUT_FOLDER])
code, out = do(v)
check("outside the folder, dry run: all four would be created", out[:4] == [f"would create: {STD_NAME}", "would create: a.example",
      "would create: acme.myworkdayjobs.com", "would create: jobs.b.example"] and "4 to create, 0 already in Bitwarden." in out)
code, out = do(v, yes=True)
check("outside the folder, --yes: four created, none skipped",
      code == 0 and len([x for x in out if x.startswith("created: ")]) == 4 and not any(x.startswith("skip") for x in out))
check("outside the folder: the four new items are in the jobo folder", len(v.items_in_folder("jobo")) == 4)
check("outside the folder: the outside items are untouched",
      {i["id"]: (i["folderId"], i["login"]["password"]) for i in v.items() if i["id"].startswith("o-")}
      == {"o-std": (None, "pw-out-std"), "o-a": (None, "pw-out-a"), "o-b": ("folder-other", "pw-out-b"),
          "o-c": ("folder-other", "pw-out-c")})
check("outside the folder: no edit call", not calls(v, "edit"))
check("outside the folder: the standard item is the new one in the folder",
      bw.Client(v.env()).standard_login().password == STD_PW)
code, out = do(v, yes=True)
check("outside the folder: a second run skips all four (idempotent)",
      len([x for x in out if x.startswith("skip (exists): ")]) == 4 and len(v.items()) == 8)

# archived items in the folder count as existing (bw hides them from a normal list)
v = Vault([login_item(STD_NAME, None, "", "pw-arch-std", item_id="x-std", archived=True),
           login_item("a", "a.example", EMAIL, "pw-arch-a", item_id="x-a", archived=True),
           login_item("b", "jobs.b.example", EMAIL, "pw-live-b", item_id="x-b"),
           login_item("c-out", "acme.myworkdayjobs.com", EMAIL, "pw-arch-c", item_id="x-c", archived=True, folder_id=None)])
code, out = do(v)
check("archived, dry run: archived items are 'skip (exists, archived)', live ones 'skip (exists)', the rest created",
      out[:4] == [f"skip (exists, archived): {STD_NAME}", "skip (exists, archived): a.example",
                  "would create: acme.myworkdayjobs.com", "skip (exists): jobs.b.example"]
      and "1 to create, 3 already in Bitwarden." in out)
snap = v.read()["items"]
code, out = do(v, yes=True)
check("archived, --yes: only the host whose archived item is outside the folder is created",
      code == 0 and [x for x in out if x.startswith("created: ")] == ["created: acme.myworkdayjobs.com"] and len(v.items()) == 5)
check("archived, --yes: archived and live items untouched", v.read()["items"][:4] == snap)
code, out = do(v, yes=True)
check("archived: a second run creates nothing", code == 0 and not any(x.startswith("created") for x in out)
      and len(v.items()) == 5 and "0 to create, 4 already in Bitwarden." in out)
check("archived: only the standard/site lookups asked for archived items", any("--archived" in e["argv"] for e in v.argv_log()))
check("archived: no sentinel in output or argv", no_secret(*out, v.argv_text()))

# only the standard item is archived
set_secrets({"account_password": STD_PW})
v = Vault([login_item(STD_NAME, None, "", "pw-arch-std", item_id="x-std", archived=True)])
code, out = do(v, yes=True)
check("archived standard item: skipped, nothing created", out[0] == f"skip (exists, archived): {STD_NAME}" and v.items() and len(v.items()) == 1
      and not calls(v, "create"))
set_secrets(secrets_all())

# JOBO_BW_FOLDER: the import follows the custom folder
v = Vault([login_item("a", "a.example", EMAIL, "pw-in-jobo")])
code, out = do(v, yes=True, env=v.env(extra={"JOBO_BW_FOLDER": "Applications"}))
apps = [f for f in v.folders() if f["name"] == "Applications"]
check("custom folder: created, the import does not see a.example in the jobo folder, all four go into it",
      code == 0 and len(apps) == 1 and "created: a.example" in out
      and len([i for i in v.items() if i["folderId"] == apps[0]["id"]]) == 4)

# --- [8] end to end through main.py -----------------------------------------------------
set_secrets(secrets_all())
v = Vault([])
base_env = v.env(extra={"JOBO_PERSONAL_DIR": str(PERSONAL / "p"), "PYTHON_DOTENV_DISABLED": "1",
                        "JOBO_ATTACH_CANARY": "0"})
base_env.pop("JOBO_CHROME_BIN", None)


def cli(*args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(REPO / "main.py"), *args], cwd=REPO, env=env or base_env,
                          capture_output=True, text=True, timeout=120)


r = cli("passwords", "import")
check("main.py dry run: exit 0", r.returncode == 0)
check("main.py dry run: lists the four would-create lines", r.stdout.count("would create: ") == 4)
check("main.py dry run: vault empty", v.items() == [])
check("main.py dry run: no sentinel on stdout/stderr/argv", no_secret(r.stdout, r.stderr, v.argv_text()))
r = cli("passwords", "import", "--yes")
check("main.py --yes: exit 0", r.returncode == 0)
check("main.py --yes: 4 created lines", r.stdout.count("created: ") == 4)
check("main.py --yes: items exist with the right usernames",
      {i["name"]: i["login"]["username"] for i in v.items()} ==
      {STD_NAME: "", "a.example": EMAIL, "acme.myworkdayjobs.com": EMAIL, "jobs.b.example": EMAIL})
check("main.py --yes: passwords landed in the vault",
      {i["login"]["password"] for i in v.items()} == set(SENTINELS))
check("main.py --yes: no sentinel on stdout/stderr/argv", no_secret(r.stdout, r.stderr, v.argv_text()))
r = cli("passwords", "import", "--yes")
check("main.py again: exit 0, four skips, nothing new", r.returncode == 0 and r.stdout.count("skip (exists): ") == 4
      and len(v.items()) == 4)
v.update(state="locked")
r = cli("passwords", "import", "--yes")
check("main.py locked: non-zero exit", r.returncode != 0)
check("main.py locked: fixed reason on stdout", f"Cannot import: {bw.LOCKED}." in r.stdout)
check("main.py locked: no sentinel on stdout/stderr/argv", no_secret(r.stdout, r.stderr, v.argv_text()))
set_secrets({})
r = cli("passwords", "import")
check("main.py no legacy: exit 0 and says so", r.returncode == 0 and "Nothing to import" in r.stdout)
r = cli("passwords", "--help")
check("main.py passwords --help works and lists import", r.returncode == 0 and "import" in r.stdout)
set_secrets(secrets_all())
v = Vault([], folder_exists=False)
base_env = v.env(extra={"JOBO_PERSONAL_DIR": str(PERSONAL / "p"), "PYTHON_DOTENV_DISABLED": "1", "JOBO_ATTACH_CANARY": "0"})
base_env.pop("JOBO_CHROME_BIN", None)
r = cli("passwords", "import")
check("main.py, no folder, dry run: exit 0, nothing created (not even the folder)",
      r.returncode == 0 and v.folders() == [] and v.items() == [] and r.stdout.count("would create: ") == 4)
r = cli("passwords", "import", "--yes")
check("main.py, no folder, --yes: the folder is created and holds the four items",
      r.returncode == 0 and [f["name"] for f in v.folders()] == ["jobo"] and len(v.items_in_folder("jobo")) == 4
      and len(v.items()) == 4)
r = cli("passwords", "import", "--yes")
check("main.py, no folder, again: idempotent", r.returncode == 0 and len(v.items()) == 4 and len(v.folders()) == 1
      and r.stdout.count("skip (exists): ") == 4)
check("main.py, no folder: no sentinel on stdout/stderr/argv", no_secret(r.stdout, r.stderr, v.argv_text()))
set_secrets({})
r = cli("passwords", "import", "--help")
check("main.py import --help mentions --yes and the dry run", r.returncode == 0 and "--yes" in r.stdout
      and "dry run" in r.stdout.lower())

# two folders named jobo: refuse, with the fixed reason, and create nothing (not even a third folder)
set_secrets(secrets_all())
v = Vault([], folders=[{"object": "folder", "id": "folder-a", "name": "jobo"},
                       {"object": "folder", "id": "folder-b", "name": "jobo"}])
for yes in (False, True):
    code, out = do(v, yes=yes)
    check(f"two jobo folders (yes={yes}): non-zero and the fixed reason", code != 0 and out == [f"Cannot import: {bw.FOLDER_AMBIGUOUS}."])
check("two jobo folders: nothing was created", not calls(v, "create") and v.items() == [] and len(v.folders()) == 2)
check("two jobo folders: no sentinel anywhere", no_secret(v.argv_text(), *out))

# no Premium: bw cannot list archived items, so an archived item of the folder is not seen (documented limit):
# the import plans a new item for it, exactly like a site jobo has never met
v = Vault([login_item("a", "a.example", EMAIL, "pw-arch-a", item_id="x-a", archived=True)], premium=False)
code, out = do(v)
check("no Premium: an archived item in the folder is not seen, the host is planned as new",
      code == 0 and "would create: a.example" in out and "skip (exists, archived): a.example" not in out)
v = Vault([login_item("a", "a.example", EMAIL, "pw-arch-a", item_id="x-a", archived=True)])
check("Premium: the same archived item is seen and skipped", "skip (exists, archived): a.example" in do(v)[1])
set_secrets({})

shutil.rmtree(PERSONAL, ignore_errors=True)
bw_test_support.cleanup()
print(f"{PASSED}/{PASSED + FAILED} passed")
sys.exit(1 if FAILED else 0)
