"""Bitwarden client for the apply stage: job-site passwords come from the user's vault only.

jobo's code fetches the password and types it (tool_server.fill_password); the model
only names the field and the purpose and is told "filled" or "refused: <plain reason>".
This module is the only place that talks to the `bw` command line tool. Stdlib only.

How it talks to `bw`
  * the binary is JOBO_BW_BIN (default `bw` on PATH); every call has a timeout, runs with
    --nointeraction and stdin closed unless data is sent;
  * the session key goes ONLY into the child's environment (BW_SESSION), never argv;
  * data sent to bw (create / edit) is base64 JSON on STDIN, never argv (argv shows in `ps`);
  * every call holds an fcntl lock file: parallel apply workers each run a tool server, and
    two bw processes writing its data file at once is not safe;
  * errors carry a FIXED plain reason (BitwardenUnavailable). bw's own stdout/stderr can hold
    item JSON, so it is never put into an exception or a log line; only the exit code is logged.

Where the session key comes from: BW_SESSION in the process environment, else the file
JOBO_BW_SESSION_FILE (default ~/.config/jobo/bw_session). A session file inside the repo, a
symlink, not owned by you, or readable by group/other (mode must be 0600) is refused.

Lookups for a site match the item's URI host EXACTLY (lowercased, `www.` stripped), in code:
Bitwarden's own domain matching would lump every tenant of a shared ATS domain
(*.myworkdayjobs.com) together.

Scope: jobo only ever reads, creates or edits login items in ONE Bitwarden folder (JOBO_BW_FOLDER,
default "jobo"). Items outside it are invisible to jobo: never typed, never edited. Every list is
filtered by folder id in code as well as by `--folderid` (bw ORs several filters together), and an
edit re-checks the item's folder first. The folder is created (over stdin, like items) the first
time something is saved.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import logging
import os
import re
import secrets
import stat
import string
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger("jobo.bitwarden")

REPO = Path(__file__).resolve().parents[1]

# The fixed reasons. These are the only texts that ever describe a Bitwarden problem.
LOCKED = "Bitwarden is locked"
NOT_LOGGED_IN = "Bitwarden is not logged in"
NOT_INSTALLED = "Bitwarden CLI is not installed"  # no parentheses: the stored needs-you status strips them
UNSAFE_SESSION = "Bitwarden session file is unsafe"
NO_ANSWER = "Bitwarden did not answer"
NO_STANDARD = "no job-site password item in the jobo folder"
AMBIGUOUS = "several Bitwarden items match this site"
SAVE_FAILED = "Bitwarden could not save the password"
ARCHIVED = "a matching Bitwarden item is archived"
FOLDER_AMBIGUOUS = "several Bitwarden folders have the jobo name"
# Every reason must stay short (<= 55 characters, no parentheses): module4/needs_you.py stores it as a
# 60-character hint in the needs-you status and recognises it again from there.
REASONS = (LOCKED, NOT_LOGGED_IN, NOT_INSTALLED, UNSAFE_SESSION, NO_ANSWER, NO_STANDARD, AMBIGUOUS, SAVE_FAILED,
           ARCHIVED, FOLDER_AMBIGUOUS)

BIN_ENV = "JOBO_BW_BIN"
SESSION_FILE_ENV = "JOBO_BW_SESSION_FILE"
STANDARD_ITEM_ENV = "JOBO_BW_STANDARD_ITEM"
LOCK_FILE_ENV = "JOBO_BW_LOCK_FILE"
TIMEOUT_ENV = "JOBO_BW_TIMEOUT_SEC"
FOLDER_ENV = "JOBO_BW_FOLDER"
SCOPE_ENV = "JOBO_BW_SCOPE"
DEFAULT_FOLDER = "jobo"
DEFAULT_STANDARD_ITEM = "jobo job-site password"
DEFAULT_TIMEOUT_SEC = 45.0
LOCK_WAIT_SEC = 120.0
LOGIN_TYPE = 1

# Names of the environment variables that carry vault access. Child processes that must not
# have it (the model's opencode process) are started without them.
SECRET_ENV_NAMES = ("BW_SESSION", "BW_PASSWORD", "BW_CLIENTID", "BW_CLIENTSECRET")


class BitwardenUnavailable(Exception):
    """Bitwarden cannot give or take a password right now. str(e) is a fixed plain reason."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def config_dir() -> Path:
    return Path.home() / ".config" / "jobo"


def session_file_path(env: Mapping | None = None) -> Path:
    raw = str((os.environ if env is None else env).get(SESSION_FILE_ENV, "") or "").strip()
    return Path(raw).expanduser() if raw else config_dir() / "bw_session"


def lock_file_path(env: Mapping | None = None) -> Path:
    raw = str((os.environ if env is None else env).get(LOCK_FILE_ENV, "") or "").strip()
    return Path(raw).expanduser() if raw else config_dir() / "bw.lock"


def standard_item_name(env: Mapping | None = None) -> str:
    raw = str((os.environ if env is None else env).get(STANDARD_ITEM_ENV, "") or "").strip()
    return raw or DEFAULT_STANDARD_ITEM


def folder_name(env: Mapping | None = None) -> str:
    raw = str((os.environ if env is None else env).get(FOLDER_ENV, "") or "").strip()
    return raw or DEFAULT_FOLDER


def whole_vault(env: Mapping | None = None) -> bool:
    """JOBO_BW_SCOPE=vault: signing in may use any login of the vault, not only those in jobo's folder,
    and the apply agent may sign in to Google. New and changed items still go to the folder only."""
    raw = str((os.environ if env is None else env).get(SCOPE_ENV, "") or "").strip().lower()
    return raw in ("vault", "all")


_NON_WEB_SCHEME = re.compile(r"^(about|data|blob|javascript|file|chrome|chrome-extension|chrome-error|view-source|devtools):", re.I)


def site_host(value: str) -> str:
    """The host of a URL or a bare host, lowercased, `www.` stripped, no port. "" if none."""
    text = str(value or "").strip()
    if not text or _NON_WEB_SCHEME.match(text):  # about:blank, data:..., blob:... have no site: never "about"
        return ""
    try:
        host = urlsplit(text if "://" in text else "https://" + text).hostname or ""
    except ValueError:
        return ""
    host = host.lower().strip(".")
    return host[4:] if host.startswith("www.") else host


# --- session --------------------------------------------------------------------------


def _inside_repo(path: Path) -> bool:
    try:
        path.resolve().relative_to(REPO)
        return True
    except (ValueError, OSError):
        return False


def read_session_file(path: Path) -> str:
    """The session key in `path`, "" if the file does not exist. Raises BitwardenUnavailable
    (UNSAFE_SESSION) for a symlink, a file in the repo, one not owned by this user, or one
    readable by group/other."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return ""
    except OSError:
        raise BitwardenUnavailable(UNSAFE_SESSION) from None
    if (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077
            or st.st_uid != os.getuid() or _inside_repo(path)):
        raise BitwardenUnavailable(UNSAFE_SESSION)
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise BitwardenUnavailable(UNSAFE_SESSION) from None


def resolve_session(env: Mapping | None = None) -> tuple[str, str]:
    """(session key, where it came from: 'env' | 'file' | ''). Raises BitwardenUnavailable
    for an unsafe session file; returns ("", "") when there is none."""
    env = os.environ if env is None else env
    key = str(env.get("BW_SESSION", "") or "").strip()
    if key:
        return key, "env"
    key = read_session_file(session_file_path(env))
    return (key, "file") if key else ("", "")


def child_session_file(directory: Path, env: Mapping | None = None) -> str:
    """The path to give a child (the tool server) in JOBO_BW_SESSION_FILE, or "".

    A key that came from BW_SESSION is written to a 0600 file in `directory` (a private temp
    dir the caller deletes); a key that came from a session file is passed on as that file."""
    env = os.environ if env is None else env
    key, source = resolve_session(env)
    if not key:
        return ""
    if source == "file":
        return str(session_file_path(env))
    return str(write_session_file(key, directory))


def write_session_file(key: str, directory: Path, name: str = "bw_session") -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, key.encode("utf-8"))
    finally:
        os.close(fd)
    return path


def child_environment(env: Mapping | None = None) -> dict:
    """`env` (default: ours) without the variables that carry vault access."""
    return {k: v for k, v in (os.environ if env is None else env).items()
            if k not in SECRET_ENV_NAMES and k != SESSION_FILE_ENV}


# --- data shapes ---------------------------------------------------------------------


@dataclass(frozen=True)
class Login:
    """A vault login. The password is never part of repr()/str()."""

    item_id: str
    name: str
    username: str
    password: str = field(repr=False)
    hosts: tuple[str, ...] = ()
    folder_id: str = ""
    archived: bool = False
    revised: str = ""
    has_totp: bool = False


def _uri_hosts(item: dict) -> tuple[str, ...]:
    uris = ((item.get("login") or {}).get("uris")) or []
    return tuple(h for h in (site_host(str(u.get("uri") or "")) for u in uris if isinstance(u, dict)) if h)


def _login_of(item: dict) -> Login | None:
    if not isinstance(item, dict) or item.get("type") != LOGIN_TYPE or item.get("deletedDate"):
        return None
    login = item.get("login") or {}
    password = login.get("password")
    if not isinstance(password, str) or not password:
        return None
    return Login(item_id=str(item.get("id") or ""), name=str(item.get("name") or ""),
                 username=str(login.get("username") or ""), password=password, hosts=_uri_hosts(item),
                 folder_id=str(item.get("folderId") or ""), archived=bool(item.get("archivedDate")),
                 revised=str(login.get("passwordRevisionDate") or item.get("revisionDate") or ""),
                 has_totp=bool(login.get("totp")))


GENERATED_LENGTH = 22


def generate_password(length: int = GENERATED_LENGTH) -> str:
    """A new site password: long, upper + lower + digit + symbol, starts with a letter, and only
    characters every ATS accepts in a password box (no quotes, backslash, angle brackets, space)."""
    upper, lower, digits, symbols = string.ascii_uppercase, string.ascii_lowercase, string.digits, "!@#$%^*-_=+"
    length = max(16, int(length))
    chars = [secrets.choice(upper), secrets.choice(lower), secrets.choice(digits), secrets.choice(symbols),
             secrets.choice(upper), secrets.choice(lower), secrets.choice(digits), secrets.choice(symbols)]
    pool = upper + lower + digits + symbols
    chars += [secrets.choice(pool) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    if not chars[0].isalpha():
        i = next(i for i, c in enumerate(chars) if c.isalpha())
        chars[0], chars[i] = chars[i], chars[0]
    return "".join(chars)


def _encode(obj: dict) -> str:
    return base64.b64encode(json.dumps(obj).encode("utf-8")).decode("ascii")


# --- the client -------------------------------------------------------------------------


class Client:
    """One process's access to the vault. Cheap to build; every operation checks the vault is
    unlocked first (one `bw status`)."""

    def __init__(self, env: Mapping | None = None):
        self.env = dict(os.environ if env is None else env)
        self.bin = str(self.env.get(BIN_ENV, "") or "").strip() or "bw"
        try:
            self.timeout = float(self.env.get(TIMEOUT_ENV, "") or DEFAULT_TIMEOUT_SEC)
        except ValueError:
            self.timeout = DEFAULT_TIMEOUT_SEC
        self.standard_name = standard_item_name(self.env)
        self.folder = folder_name(self.env)
        self.whole_vault = whole_vault(self.env)
        self._folder_id: str | None = None
        self._lock_fh = None
        self._lock_depth = 0
        self._synced = False

    # -- the process lock -------------------------------------------------------------

    @contextlib.contextmanager
    def serialized(self):
        """Hold the cross-process bw lock (re-entrant within this client)."""
        if self._lock_depth == 0:
            path = lock_file_path(self.env)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            except OSError:
                raise BitwardenUnavailable(NO_ANSWER) from None
            fh = os.fdopen(fd, "r+")
            deadline = time.monotonic() + LOCK_WAIT_SEC
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        fh.close()
                        raise BitwardenUnavailable(NO_ANSWER) from None
                    time.sleep(0.05)
            self._lock_fh = fh
        self._lock_depth += 1
        try:
            yield
        finally:
            self._lock_depth -= 1
            if self._lock_depth == 0 and self._lock_fh is not None:
                try:
                    fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
                finally:
                    self._lock_fh.close()
                    self._lock_fh = None

    # -- one bw call ------------------------------------------------------------------

    def _run(self, args: list[str], *, session: str = "", stdin_text: str | None = None) -> str:
        """stdout of `bw --nointeraction <args>`. Raises BitwardenUnavailable with a fixed reason;
        bw's output and error text are never kept."""
        child_env = {k: v for k, v in self.env.items() if k not in SECRET_ENV_NAMES}
        child_env["NO_COLOR"] = "1"
        if session:
            child_env["BW_SESSION"] = session
        cmd = [self.bin, "--nointeraction", *args]
        with self.serialized():
            try:
                proc = subprocess.run(
                    cmd, input=stdin_text, capture_output=True, text=True, timeout=self.timeout, env=child_env,
                    stdin=None if stdin_text is not None else subprocess.DEVNULL)
            except (FileNotFoundError, PermissionError):
                raise BitwardenUnavailable(NOT_INSTALLED) from None
            except subprocess.TimeoutExpired:
                logger.warning("bw %s timed out", args[0])
                raise BitwardenUnavailable(NO_ANSWER) from None
            except (OSError, subprocess.SubprocessError):
                raise BitwardenUnavailable(NO_ANSWER) from None
        if proc.returncode != 0:
            logger.warning("bw %s failed (exit code %s)", args[0], proc.returncode)
            raise BitwardenUnavailable(NO_ANSWER)
        return proc.stdout or ""

    def _json(self, args: list[str], *, session: str = "", stdin_text: str | None = None):
        try:
            return json.loads(self._run(args, session=session, stdin_text=stdin_text))
        except ValueError:
            raise BitwardenUnavailable(NO_ANSWER) from None

    # -- status -----------------------------------------------------------------------

    def _status_word(self, session: str = "") -> str:
        data = self._json(["status"], session=session)
        word = str(data.get("status") or "") if isinstance(data, dict) else ""
        if word not in ("unlocked", "locked", "unauthenticated"):
            raise BitwardenUnavailable(NO_ANSWER)
        return word

    def session_key(self) -> str:
        """The session key (never logged). Raises BitwardenUnavailable(LOCKED) when there is none."""
        key, _ = resolve_session(self.env)
        if not key:
            raise BitwardenUnavailable(LOCKED)
        return key

    def require_unlocked(self) -> str:
        """The session key, once `bw status` says the vault is unlocked with it."""
        with self.serialized():
            if self._status_word() == "unauthenticated":
                raise BitwardenUnavailable(NOT_LOGGED_IN)
            key = self.session_key()
            word = self._status_word(key)
        if word == "unauthenticated":
            raise BitwardenUnavailable(NOT_LOGGED_IN)
        if word != "unlocked":
            raise BitwardenUnavailable(LOCKED)
        return key

    def status(self) -> str:
        """'unlocked' | 'locked' | 'unauthenticated'. Raises for a missing binary, an unsafe session
        file or a bw that does not answer."""
        with self.serialized():
            if self._status_word() == "unauthenticated":
                return "unauthenticated"
            key, _ = resolve_session(self.env)
            return self._status_word(key) if key else "locked"

    # -- reading ----------------------------------------------------------------------

    def _sync_once(self, key: str) -> None:
        if self._synced:
            return
        self._synced = True
        try:
            self._run(["sync"], session=key)
        except BitwardenUnavailable:
            pass  # offline: the local copy is what there is

    def folder_id(self, *, create: bool = False) -> str:
        """The id of jobo's folder ("" when it does not exist and `create` is false). Exact name match."""
        if self._folder_id:
            return self._folder_id
        key = self.require_unlocked()
        with self.serialized():
            found = self._json(["list", "folders", "--search", self.folder], session=key)
            same = [str(f["id"]) for f in (found if isinstance(found, list) else [])
                    if isinstance(f, dict) and f.get("id") and str(f.get("name") or "") == self.folder]
            if len(same) > 1:
                # two folders with this exact name: which one is meant is the user's call, and a third
                # must never be created. (`jobo/sub` is another name: --search finds it, the exact
                # match drops it, so items in a subfolder stay invisible.)
                raise BitwardenUnavailable(FOLDER_AMBIGUOUS)
            if same:
                self._folder_id = same[0]
                return self._folder_id
            if not create:
                return ""
            try:
                made = self._json(["create", "folder"], session=key, stdin_text=_encode({"name": self.folder}))
            except BitwardenUnavailable:
                raise BitwardenUnavailable(SAVE_FAILED) from None
        if not isinstance(made, dict) or not made.get("id"):
            raise BitwardenUnavailable(SAVE_FAILED)
        self._folder_id = str(made["id"])
        return self._folder_id

    def _search(self, text: str, *, archived: bool = False, anywhere: bool = False) -> list[dict]:
        """Items matching `text` that are IN jobo's folder (filtered in code too). Nothing if the folder is missing.
        anywhere=True: the whole vault."""
        key = self.require_unlocked()
        with self.serialized():
            self._sync_once(key)
            if anywhere:
                items = self._json(["list", "items", "--search", text] + (["--archived"] if archived else []), session=key)
                return [i for i in items if isinstance(i, dict) and bool(i.get("archivedDate")) == archived] \
                    if isinstance(items, list) else []
            folder = self.folder_id()
            if not folder:
                return []
            # bw 2026.11.2 (list.command.ts): the state filter (archived or not, never deleted) applies
            # to every list and is ANDed with --folderid and with --search; only the folder / organization
            # / collection filters are ORed with each other. So --archived --folderid = archived items of
            # the folder. On an account without Premium bw ignores --archived and lists the normal
            # items: the archivedDate check in code then leaves nothing, so an archived item cannot be
            # seen at all there (README, Job-site passwords: Limits). The folder is enforced in code too.
            args = ["list", "items", "--search", text, "--folderid", folder] + (["--archived"] if archived else [])
            items = self._json(args, session=key)
        return [i for i in items if isinstance(i, dict) and i.get("folderId") == folder
                and bool(i.get("archivedDate")) == archived] if isinstance(items, list) else []

    def site_logins(self, host: str, *, archived: bool = False) -> list[Login]:
        """Login items in jobo's folder with a URI whose host equals `host` exactly (and a password).
        archived=True looks at archived items instead (bw hides them from a normal list)."""
        host = site_host(host)
        if not host:
            return []
        def matching(items: list[dict], same) -> list[Login]:
            return [lg for lg in (_login_of(i) for i in items) if lg and any(same(h) for h in lg.hosts)]

        out = matching(self._search(host, archived=archived), lambda h: h == host)
        if out or not self.whole_vault:
            return out
        out = matching(self._search(host, archived=archived, anywhere=True), lambda h: h == host)
        if out:
            return out
        # A personal login is often saved for a neighbour of the sign-in page (google.com for
        # accounts.google.com). Never on a hiring platform, where each subdomain is another employer.
        from module4 import apply_queue

        domain = apply_queue.registrable_domain(host)
        if not domain or apply_queue.family_for_host(host) in set(apply_queue.VENDOR_FAMILIES) - {"google", "linkedin"}:
            return []
        return matching(self._search(domain, archived=archived, anywhere=True),
                        lambda h: apply_queue.registrable_domain(h) == domain)

    def find_site_login(self, host: str, email: str = "") -> Login | None:
        """The item for this site, None if there is none. Several: the one whose username is the
        candidate's email, else BitwardenUnavailable(AMBIGUOUS)."""
        found = self.site_logins(host)
        if len(found) <= 1:
            return found[0] if found else None
        mine = [x for x in found if email and x.username.strip().lower() == email.strip().lower()]
        if len(mine) == 1:
            return mine[0]
        if mine and self.whole_vault:
            return max(mine, key=lambda x: x.revised)  # the same account saved twice: the newest password
        raise BitwardenUnavailable(AMBIGUOUS)

    def totp(self, item_id: str) -> str:
        """The current two-factor code of an item."""
        key = self.require_unlocked()
        code = self._run(["get", "totp", item_id], session=key).strip()
        if not re.fullmatch(r"[0-9A-Za-z]{5,10}", code):
            raise BitwardenUnavailable(NO_ANSWER)
        return code

    def standard_logins(self, *, archived: bool = False) -> list[Login]:
        want = self.standard_name.strip().lower()
        return [lg for lg in (_login_of(i) for i in self._search(self.standard_name, archived=archived))
                if lg and lg.name.strip().lower() == want]

    def standard_login(self) -> Login:
        found = self.standard_logins()
        if len(found) != 1:
            raise BitwardenUnavailable(NO_STANDARD)
        return found[0]

    # -- writing ----------------------------------------------------------------------

    def _item_template(self, name: str, username: str, password: str, notes: str, host: str = "") -> dict:
        login = {"username": username, "password": password, "totp": None,
                 "uris": [{"match": 1, "uri": f"https://{host}"}] if host else []}
        return {"type": LOGIN_TYPE, "name": name, "notes": notes, "favorite": False, "organizationId": None,
                "folderId": None, "reprompt": 0, "fields": [], "login": login,
                "secureNote": None, "card": None, "identity": None}

    def _create(self, item: dict) -> str:
        key = self.require_unlocked()
        try:
            item["folderId"] = self.folder_id(create=True)
        except BitwardenUnavailable as e:
            if e.reason in (LOCKED, NOT_LOGGED_IN, NOT_INSTALLED, UNSAFE_SESSION, FOLDER_AMBIGUOUS):
                raise
            raise BitwardenUnavailable(SAVE_FAILED) from None
        try:
            data = self._json(["create", "item"], session=key, stdin_text=_encode(item))
        except BitwardenUnavailable:
            raise BitwardenUnavailable(SAVE_FAILED) from None
        item_id = str(data.get("id") or "") if isinstance(data, dict) else ""
        if not item_id:
            raise BitwardenUnavailable(SAVE_FAILED)
        return item_id

    def create_login(self, host: str, username: str, password: str, notes: str = "") -> str:
        """Create a login item for `host` (name = host, URI https://host). Returns the item id."""
        host = site_host(host)
        if not host or not password:
            raise BitwardenUnavailable(SAVE_FAILED)
        return self._create(self._item_template(host, username, password, notes, host))

    def create_standard(self, password: str, notes: str = "") -> str:
        """Create the standard job-site password item (no URI)."""
        if not password:
            raise BitwardenUnavailable(SAVE_FAILED)
        return self._create(self._item_template(
            self.standard_name, "", password,
            notes or "created by jobo: the one password jobo uses for job-site accounts it creates"))

    def update_password(self, item_id: str, new_password: str) -> None:
        """Set the item's password. Only an item in jobo's folder is touched. The old password goes into
        the item's history by bw itself (its edit appends it once, keeps five); nothing is sent for that."""
        if not item_id or not new_password:
            raise BitwardenUnavailable(SAVE_FAILED)
        key = self.require_unlocked()
        try:
            with self.serialized():
                folder = self.folder_id()
                item = self._json(["get", "item", item_id], session=key)
                if (not folder or not isinstance(item, dict) or item.get("folderId") != folder
                        or not isinstance(item.get("login"), dict) or item.get("deletedDate")):
                    raise BitwardenUnavailable(SAVE_FAILED)
                item["login"]["password"] = new_password
                done = self._json(["edit", "item", item_id], session=key, stdin_text=_encode(item))
        except BitwardenUnavailable as e:
            if e.reason == FOLDER_AMBIGUOUS:
                raise
            raise BitwardenUnavailable(SAVE_FAILED) from None
        if not isinstance(done, dict) or not done.get("id"):
            raise BitwardenUnavailable(SAVE_FAILED)


# --- readiness check for doctor / preflight -----------------------------------------------


@dataclass(frozen=True)
class VaultCheck:
    ok: bool
    state: str  # ready | locked | not_logged_in | not_installed | unsafe_session | no_answer | no_standard_item | folder_ambiguous
    detail: str  # a plain sentence; never a value


def check_vault(env: Mapping | None = None, *, standard_item: bool = True) -> VaultCheck:
    """Is Bitwarden usable for the apply stage: bw installed, logged in, unlocked (env session or
    session file), and (standard_item) the standard item present. Never returns a password.
    standard_item=False asks `bw status` only (the apply preflight: read-only, no vault listing)."""
    client = Client(env)
    try:
        client.require_unlocked()
        if standard_item:
            client.standard_login()
    except BitwardenUnavailable as e:
        state = {LOCKED: "locked", NOT_LOGGED_IN: "not_logged_in", NOT_INSTALLED: "not_installed",
                 UNSAFE_SESSION: "unsafe_session", NO_STANDARD: "no_standard_item",
                 FOLDER_AMBIGUOUS: "folder_ambiguous"}.get(e.reason, "no_answer")
        return VaultCheck(False, state, e.reason)
    return VaultCheck(True, "ready", "Bitwarden is unlocked" + (" and the standard job-site password item exists" if standard_item else ""))
