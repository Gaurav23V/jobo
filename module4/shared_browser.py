"""One Chromium for every apply worker: find or start it, and give each worker its own view.

Until 2027-01-02 each worker had its own Chromium and profile, so every one of them had to sign in
to every site, and the LinkedIn worker took whatever answered on port 9333 for its own browser. On
that day another program's test browser answered there: jobo saw no LinkedIn cookie, decided the user
was signed out and left 14 jobs untried.

Now there is one browser, one profile and one set of sign-ins:

  * `ensure()` returns the real browser's address. A browser counts as jobo's only when its own
    command line names jobo's profile (`SystemInfo.getInfo`), never because a port answers. When a
    stranger holds the port, jobo's browser starts on a free one.
  * `View` is what a worker and its helpers talk to. It is a small HTTP endpoint on 127.0.0.1 that
    speaks the part of Chrome's `/json` interface jobo uses, and lists only the tabs of this worker:
    those it opened, and those opened from them. Every helper picks its tab from `/json/list`, so none
    of them can see, read or close another worker's tab, or one of another program using the browser.
    The websocket addresses in the list are the real browser's own.

The browser is shared, so jobo never closes it. A worker closes its own tabs when it is done; tabs
of a worker that died are closed by the next run (`close_leftovers`).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parents[1]
DEFAULT_PORT = 9333
PORT_ENV = "JOBO_BROWSER_CDP_PORT"
LAUNCH_CMD_ENV = "JOBO_BROWSER_LAUNCH_CMD"
STATE_DIR_ENV = "JOBO_BROWSER_STATE_DIR"
START_TIMEOUT_SEC = 45.0


class BrowserError(RuntimeError):
    """jobo's browser cannot be found or started. str(e) is a plain sentence."""


def configured_port() -> int:
    raw = os.environ.get(PORT_ENV, "").strip()
    return int(raw) if raw.isdigit() else DEFAULT_PORT


def state_dir() -> Path:
    raw = os.environ.get(STATE_DIR_ENV, "").strip()
    return Path(raw) if raw else REPO / "data" / "browser"


def _get(url: str, *, method: str = "GET", timeout: float = 5.0):
    with urllib.request.urlopen(urllib.request.Request(url, method=method), timeout=timeout) as r:
        body = r.read().decode("utf-8", "replace")
    try:
        return json.loads(body)
    except ValueError:
        return body


def _connect(ws_url: str, timeout: float = 10.0):
    import websocket  # websocket-client, already a repo dependency

    return websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)


def _call(ws, msg_id: int, method: str, params: dict | None = None) -> dict:
    ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
    while True:
        msg = json.loads(ws.recv())
        if msg.get("id") == msg_id:
            if "error" in msg:
                raise BrowserError(f"{method}: {msg['error'].get('message', msg['error'])}")
            return msg.get("result") or {}


# -- whose browser is it? ------------------------------------------------------------


def command_line(port: int, timeout: float = 5.0) -> str | None:
    """The command line of the browser on this port; None when nothing answers there."""
    try:
        info = _get(f"http://127.0.0.1:{port}/json/version", timeout=min(timeout, 2.0))
        ws = _connect(info["webSocketDebuggerUrl"], timeout)
    except Exception:
        return None
    try:
        return str(_call(ws, 1, "SystemInfo.getInfo").get("commandLine") or "")
    except Exception as e:
        logger.debug("port %d: no command line: %s", port, e)
        return ""
    finally:
        with contextlib.suppress(Exception):
            ws.close()


def uses_profile(cmdline: str | None, profile: Path) -> bool:
    """Does this command line run on `profile`? (A path that only starts the same does not count.)"""
    for path in {str(profile), str(profile.resolve())}:
        flag = f"--user-data-dir={path}"
        start = (cmdline or "").find(flag)
        if start >= 0 and (cmdline or "")[start + len(flag):][:1] in ("", " ", "/"):
            return True
    return False


def _port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _saved_port() -> int | None:
    try:
        return int((state_dir() / "port").read_text().strip())
    except (OSError, ValueError):
        return None


def find(profile: Path) -> str | None:
    """The address of jobo's running browser, or None."""
    for port in dict.fromkeys(p for p in (configured_port(), _saved_port()) if p):
        if uses_profile(command_line(port), profile):
            return f"http://127.0.0.1:{port}"
    return None


@contextlib.contextmanager
def _start_lock():
    """Workers start at the same moment; only one of them may start the browser."""
    path = state_dir() / "start.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield


def ensure(profile: Path, launch: Callable[[int], None], *, timeout: float = START_TIMEOUT_SEC) -> str:
    """The address of jobo's browser, started if it is not running.

    `launch(port)` starts Chromium on jobo's profile. JOBO_BROWSER_LAUNCH_CMD replaces it with a
    command that starts (or finds) the browser on the configured port, for a machine where something
    else, such as a service, owns it.
    """
    url = find(profile)
    if url:
        return url
    with _start_lock():
        url = find(profile)  # another worker may have started it while we waited
        if url:
            return url
        port, command = configured_port(), os.environ.get(LAUNCH_CMD_ENV, "").strip()
        if _port_busy(port):
            if command:
                raise BrowserError(f"another program is using port {port}, which jobo's browser needs")
            logger.warning("Port %d belongs to another program's browser; starting jobo's on a free port.", port)
            port = _free_port()
        if command:
            logger.info("Starting the shared browser: %s", command)
            try:
                subprocess.run(shlex.split(command), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=timeout, check=False)
            except (OSError, subprocess.SubprocessError, ValueError) as e:
                raise BrowserError(f"{LAUNCH_CMD_ENV} could not run ({type(e).__name__})") from None
        else:
            launch(port)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if uses_profile(command_line(port), profile):
                with contextlib.suppress(OSError):
                    (state_dir() / "port").write_text(str(port))
                logger.info("jobo's browser is ready on port %d.", port)
                return f"http://127.0.0.1:{port}"
            time.sleep(0.5)
    hint = "Check DISPLAY/XAUTHORITY are valid. " if sys.platform.startswith("linux") else ""
    raise BrowserError(f"jobo's browser did not open port {port} within {timeout:.0f}s. {hint}"
                       "Check the profile dir isn't locked by another Chrome instance.")


# -- a worker's own view ---------------------------------------------------------------


class View:
    """One worker's private endpoint onto the shared browser."""

    def __init__(self, real_url: str, *, find_again: Callable[[], str | None] | None = None, background: bool = True):
        self.real = real_url.rstrip("/")
        self._find_again = find_again
        self.background = background  # False: for a window the user is asked to work in
        self._lock = threading.RLock()
        self._ws = None
        self._n = 0
        self.own: set[str] = set()
        self._foreign: set[str] = set()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._server.serve_forever, name="jobo-browser-view", daemon=True).start()

    # -- the browser behind it ------------------------------------------------

    def _browser(self, method: str, **params) -> dict:
        """A browser-level call, on one connection kept open. A dropped one is replaced once."""
        with self._lock:
            for attempt in (1, 2):
                try:
                    if self._ws is None:
                        self._ws = _connect(_get(f"{self.real}/json/version")["webSocketDebuggerUrl"])
                    self._n += 1
                    return _call(self._ws, self._n, method, params)
                except BrowserError:
                    raise
                except Exception:
                    ws, self._ws = self._ws, None
                    with contextlib.suppress(Exception):
                        ws.close()
                    if attempt == 2:
                        raise
        raise AssertionError("unreachable")

    def attach(self, real_url: str) -> None:
        """Point at a browser that was started again. Nothing of the old one is left in it."""
        with self._lock:
            if self._ws is not None:
                with contextlib.suppress(Exception):
                    self._ws.close()
            self._ws, self.real = None, real_url.rstrip("/")
            self.own.clear()
            self._foreign.clear()

    def alive(self) -> bool:
        try:
            _get(f"{self.real}/json/version", timeout=2.0)
            return True
        except Exception:
            return False

    def _heal(self) -> bool:
        """The browser went away. If it is running again (any worker may have started it), follow it."""
        if self.alive() or self._find_again is None:
            return False
        url = self._find_again()
        if not url:
            return False
        logger.warning("jobo's browser was started again; this worker carries on in a new tab.")
        self.attach(url)
        return True

    def open(self, url: str = "about:blank") -> str:
        """Open a tab of this worker, in a window of its own, without taking the focus."""
        tab = str(self._browser("Target.createTarget", url=url, newWindow=True, background=self.background)["targetId"])
        with self._lock:
            self.own.add(tab)
            self._save()
        return tab

    def tabs(self) -> list[dict]:
        """This worker's pages, as /json/list shows them (newest first)."""
        pages = [t for t in _get(f"{self.real}/json/list") if isinstance(t, dict) and t.get("type") == "page"]
        with self._lock:
            unknown = [t["id"] for t in pages if t.get("id") not in self.own and t.get("id") not in self._foreign]
            if unknown:
                targets = {t["targetId"]: t for t in self._browser("Target.getTargets").get("targetInfos") or []}
                before = len(self.own)
                # A tab can come from a tab that is itself new: go round until nothing changes.
                for _ in range(len(unknown) + 1):
                    found = [i for i in unknown if i not in self.own and self._mine(targets.get(i), targets)]
                    if not found:
                        break
                    self.own.update(found)
                # Only a tab Chrome already describes can be judged for good.
                self._foreign.update(i for i in unknown if i in targets and i not in self.own)
                if len(self.own) != before:
                    self._save()
            return [t for t in pages if t.get("id") in self.own]

    def _mine(self, info: dict | None, targets: dict[str, dict]) -> bool:
        opener = str((info or {}).get("openerId") or "")
        if not opener:
            return False  # opened by hand or by another program
        if opener in self.own:
            return True
        if (targets.get(opener) or {}).get("type") == "page" or opener in self._foreign:
            return False
        # Opened from inside an embedded frame of some page: the window tells whose page it was.
        try:
            window = self._browser("Browser.getWindowForTarget", targetId=info["targetId"])["windowId"]
            return any(self._window(t) == window for t in self.own if t in targets)
        except BrowserError:
            return False

    def _window(self, tab: str):
        try:
            return self._browser("Browser.getWindowForTarget", targetId=tab)["windowId"]
        except BrowserError:
            return None

    def close_tab(self, tab: str) -> bool:
        if tab not in self.own:
            return False
        if not self._other_pages({tab}):
            _get(f"{self.real}/json/new?about:blank", method="PUT")  # Chromium exits with its last page
        _get(f"{self.real}/json/close/{tab}")
        return True

    def _other_pages(self, closing: set[str]) -> bool:
        return any(t.get("type") == "page" and t.get("id") not in closing for t in _get(f"{self.real}/json/list"))

    # -- the endpoint -----------------------------------------------------------

    def _handler(self):
        view = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D102 - silence the default stderr log
                pass

            def _answer(self):
                path, _, query = self.path.partition("?")
                try:
                    try:
                        status, body = view._route(path, query)
                    except Exception:
                        if not view._heal():
                            raise
                        status, body = view._route(path, query)
                except Exception as e:
                    status, body = 502, f"the shared browser did not answer ({type(e).__name__})"
                raw = (body if isinstance(body, str) else json.dumps(body)).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=UTF-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_PUT = _answer

        return Handler

    def _route(self, path: str, query: str) -> tuple[int, object]:
        if path == "/json/version":
            return 200, _get(f"{self.real}/json/version")
        if path in ("/json", "/json/list"):
            return 200, self.tabs()
        if path == "/json/new":
            tab = self.open(query or "about:blank")
            found = next((t for t in _get(f"{self.real}/json/list") if t.get("id") == tab), None)
            return 200, found or {"id": tab, "type": "page", "url": query or "about:blank"}
        action, _, tab = path.removeprefix("/json/").partition("/")
        if action == "close" and tab:
            return (200, "Target is closing") if self.close_tab(tab) else (404, f"No such target id: {tab}")
        if action == "activate" and tab in self.own:
            _get(f"{self.real}/json/activate/{tab}")
            return 200, "Target activated"
        return 404, "not found"

    # -- the end ------------------------------------------------------------------

    def _save(self) -> None:
        """Remember this worker's tabs, so a run that dies leaves a list of what to close."""
        try:
            path = state_dir() / f"tabs-{os.getpid()}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(sorted(self.own)))
        except OSError as e:
            logger.debug("could not save the tab list: %s", e)

    def close(self) -> None:
        """Close this worker's tabs (never the browser) and the endpoint."""
        try:
            mine = {t["id"] for t in self.tabs()}
            _close_tabs(self.real, mine)
        except Exception as e:
            logger.debug("could not close this worker's tabs: %s", e)
        with contextlib.suppress(OSError):
            (state_dir() / f"tabs-{os.getpid()}.json").unlink()
        self._server.shutdown()
        self._server.server_close()
        with self._lock:
            if self._ws is not None:
                with contextlib.suppress(Exception):
                    self._ws.close()
            self._ws = None


def _close_tabs(real_url: str, ids: set[str]) -> int:
    live = {t.get("id") for t in _get(f"{real_url}/json/list") if t.get("type") == "page"}
    ids = ids & live
    if ids and not live - ids:
        _get(f"{real_url}/json/new?about:blank", method="PUT")
    for tab in ids:
        with contextlib.suppress(Exception):
            _get(f"{real_url}/json/close/{tab}")
    return len(ids)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def close_leftovers(real_url: str) -> int:
    """Close the tabs of workers that are gone. Returns how many."""
    closed = 0
    for path in state_dir().glob("tabs-*.json"):
        pid = path.stem.removeprefix("tabs-")
        if not pid.isdigit() or _pid_alive(int(pid)):
            continue
        try:
            closed += _close_tabs(real_url, set(json.loads(path.read_text())))
            path.unlink()
        except (OSError, ValueError) as e:
            logger.debug("could not close the tabs in %s: %s", path.name, e)
    return closed
