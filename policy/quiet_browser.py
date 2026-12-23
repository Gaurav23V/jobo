"""Keep the browsers jobo starts on macOS from holding the keyboard focus.

Chrome brings itself to the front when it starts, opens a window or is asked to
activate a tab, and what the user is typing then goes into it. A small thread in
the jobo process watches the frontmost app and hands the focus straight back.
The enrich browser is also kept hidden; the apply browser stays visible (a
hidden page stops drawing, which some forms need) but is not left active. It is
never hidden and shown again: showing it takes the focus.

An app pinned to another desktop takes the screen there when it is launched,
however it is launched, and the focus can then land on whatever else is on that
desktop. So for a few seconds after a launch the focus is handed back from any
app the user did not switch to; activating their app brings the screen back.

Only Process Manager, AppKit and CoreGraphics calls through ctypes: no
dependency and no permission prompt. Anything that fails here leaves the browser
behaving as it did before; it never fails a run. JOBO_QUIET_BROWSER=0 turns it
off. Linux is never touched.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.request
from typing import Callable
from urllib.parse import urlsplit

from policy import host

logger = logging.getLogger(__name__)

SETTING = "JOBO_QUIET_BROWSER"
# Chrome ignores a switch it does not know; this one marks a browser jobo started.
MARKER = "--jobo-browser"
ENRICH = "enrich"  # kept hidden
APPLY = "apply"  # visible, never left active

TICK_SEC = 0.02
TARGET_POLL_SEC = 0.15
PID_SCAN_SEC = 0.5
# How long after the focus moved it can still be handed back (a new tab may be
# noticed a moment after its window already has the focus).
PENDING_SEC = 2.0
ARM_SEC = 3.0  # after a new tab or window
LAUNCH_SEC = 60.0  # a launch that has not answered yet
LAUNCH_SETTLE_SEC = 8.0  # after a new browser answers, for its own late activation
LAUNCH_SPILL_SEC = 3.0  # after it answers, for focus landing on some other app
# Another app is taken for the user's once it has been in front this long (at
# once after a click). While macOS slides between desktops, the apps on the way
# are in front for a moment each.
SETTLE_SEC = 1.5
# A click or Command press this recent means the user switched to the browser.
USER_INPUT_SEC = 0.6

_MARKED = re.compile(re.escape(MARKER) + r"=(\w+)(?=\s|$)")


def enabled(platform: str | None = None) -> bool:
    value = os.environ.get(SETTING, "").strip().lower()
    return host.is_macos(platform) and value not in ("0", "false", "no", "off")


def launch_args(kind: str) -> list[str]:
    """What to add to the command line of a browser jobo starts."""
    return [f"{MARKER}={kind}"] if enabled() else []


def marked_kind(command: str) -> str:
    """The kind of jobo browser process this command line is, '' for anything else."""
    if " --type=" in command:  # a renderer or GPU helper, not the app
        return ""
    found = _MARKED.search(command)
    return found.group(1) if found else ""


class MacDesk:
    """The few macOS calls the guard needs."""

    def __init__(self) -> None:
        self._objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
        self._app_services = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        self._objc.objc_getClass.restype = ctypes.c_void_p
        self._objc.objc_getClass.argtypes = [ctypes.c_char_p]
        self._objc.sel_registerName.restype = ctypes.c_void_p
        self._objc.sel_registerName.argtypes = [ctypes.c_char_p]
        self._objc.objc_autoreleasePoolPush.restype = ctypes.c_void_p
        self._objc.objc_autoreleasePoolPop.argtypes = [ctypes.c_void_p]
        self._since = cg.CGEventSourceSecondsSinceLastEventType
        self._since.restype = ctypes.c_double
        self._since.argtypes = [ctypes.c_int32, ctypes.c_uint32]
        self._flags = cg.CGEventSourceFlagsState
        self._flags.restype = ctypes.c_uint64
        self._flags.argtypes = [ctypes.c_int32]

    def front_pid(self) -> int:
        """Process Manager answers live; NSWorkspace's value is stale without a run loop."""
        psn = (ctypes.c_uint32 * 2)()
        pid = ctypes.c_int(0)
        if self._app_services.GetFrontProcess(ctypes.byref(psn)):
            return 0
        if self._app_services.GetProcessPID(ctypes.byref(psn), ctypes.byref(pid)):
            return 0
        return pid.value

    def _send(self, target, selector: bytes, restype, argtypes=(), *args):
        send = ctypes.CFUNCTYPE(restype, ctypes.c_void_p, ctypes.c_void_p, *argtypes)(
            ("objc_msgSend", self._objc)
        )
        return send(target, self._objc.sel_registerName(selector), *args)

    def _on_app(self, pid: int, selector: bytes, argtypes=(), *args) -> bool | None:
        """A BOOL message to the running app with this pid; None when there is no such app."""
        pool = self._objc.objc_autoreleasePoolPush()
        try:
            app = self._send(
                self._objc.objc_getClass(b"NSRunningApplication"),
                b"runningApplicationWithProcessIdentifier:",
                ctypes.c_void_p, (ctypes.c_int,), pid,
            )
            if not app:
                return None
            return bool(self._send(app, selector, ctypes.c_bool, argtypes, *args))
        finally:
            self._objc.objc_autoreleasePoolPop(pool)

    def hidden(self, pid: int) -> bool | None:
        return self._on_app(pid, b"isHidden")

    def hide(self, pid: int) -> None:
        self._on_app(pid, b"hide")

    def activate(self, pid: int) -> bool:
        # 2 = NSApplicationActivateIgnoringOtherApps
        return bool(self._on_app(pid, b"activateWithOptions:", (ctypes.c_ulong,), 2))

    def clicked(self) -> bool:
        """Did the user press or release the mouse button just now? (CDP input does not count.)"""
        # 1 = HID system state; 1 / 2 = left mouse down / up
        return min(self._since(1, 1), self._since(1, 2)) < USER_INPUT_SEC

    def command_down(self) -> bool:
        return bool(self._flags(1) & 0x00100000)

    def command(self, pid: int) -> str:
        return subprocess.run(
            ["/bin/ps", "-ww", "-o", "command=", "-p", str(pid)],
            capture_output=True, text=True, errors="replace", timeout=5,
        ).stdout.strip()

    def browser_pids(self, kind: str) -> list[int]:
        out = subprocess.run(
            ["/bin/ps", "-axww", "-o", "pid=,command="],
            capture_output=True, text=True, errors="replace", timeout=5,
        ).stdout
        rows = (line.strip().partition(" ") for line in out.splitlines())
        return [int(pid) for pid, _, command in rows if marked_kind(command) == kind]


def _page_ids(cdp_url: str) -> set[str]:
    with urllib.request.urlopen(cdp_url + "/json/list", timeout=0.5) as r:
        return {t.get("id") for t in json.loads(r.read()) if t.get("type") == "page"}


class Guard:
    """Sends the focus back when a jobo browser of `kind` takes it.

    The enrich browser is kept hidden all the time. The apply browser is sent
    back only while the guard is armed (its launch, a new tab or window, jobo's
    own tab activation), so that the user can still go to it, for instance by
    swiping to the desktop it is on.
    """

    def __init__(
        self,
        desk,
        kind: str,
        *,
        cdp_url: str = "",
        clock: Callable[[], float] = time.monotonic,
        page_ids: Callable[[str], set[str]] = _page_ids,
    ) -> None:
        self.desk, self.kind, self.cdp_url = desk, kind, cdp_url
        self.hidden_app = kind == ENRICH
        self.clock, self.page_ids = clock, page_ids
        self.prior = 0  # the last app in front that was not a jobo browser
        self._last = 0
        self._kinds: dict[int, str] = {}
        # The browser this guard watches counts as jobo's even without the mark (one
        # an earlier run left open).
        port = urlsplit(cdp_url).port
        self._port_arg = re.compile(rf"--remote-debugging-port={port}(?=\s|$)") if port else None
        self._own: set[int] = set()
        self._armed_until = 0.0
        self._launch_until = 0.0
        self._taken: float | None = None  # when the focus last moved
        self._grabbed: float | None = None  # when our browser last took it by itself
        self._chosen = True  # the user moved it (also: it was there before us)
        self._command_at: float | None = None
        self._targets: set[str] | None = None
        self._next_poll = 0.0
        self._next_scan = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- what jobo tells it ------------------------------------------------

    def arm(self, seconds: float = ARM_SEC) -> None:
        self._armed_until = max(self._armed_until, self.clock() + seconds)

    def launching(self, seconds: float = LAUNCH_SEC) -> None:
        """A browser is about to be started."""
        self.arm(seconds)
        self._launch_until = self.clock() + seconds

    def launched(self) -> None:
        """The browser just started answers: its launch is nearly over."""
        now = self.clock()
        self._armed_until = now + LAUNCH_SETTLE_SEC
        self._launch_until = min(self._launch_until, now + LAUNCH_SPILL_SEC)

    # -- one look ----------------------------------------------------------

    def _kind_of(self, pid: int) -> str | None:
        """'' for another app, None when it cannot be told."""
        if pid not in self._kinds:
            command = self.desk.command(pid)
            if not command:
                return None
            unmarked_own = bool(self._port_arg and self._port_arg.search(command)) and " --type=" not in command
            self._kinds[pid] = self.kind if unmarked_own else marked_kind(command)
        return self._kinds[pid]

    def look_first(self) -> None:
        """Remember who has the focus, before the browser is started."""
        front = self.desk.front_pid()
        if front and self._kind_of(front) == "":
            self.prior = front
        self._last = front

    def step(self) -> None:
        now = self.clock()
        if self.cdp_url and now >= self._next_poll:
            self._next_poll = now + TARGET_POLL_SEC
            self._watch_targets()
        if self.desk.command_down():
            self._command_at = now
        front = self.desk.front_pid()
        if not front:
            return
        kind = self._kind_of(front)
        if front != self._last:
            self._taken = now
            # Nobody can have picked a browser that is still starting: a click or
            # Command press just then was meant for something else.
            starting = kind == self.kind and now < self._launch_until
            self._chosen = not starting and (self.desk.clicked() or (
                self._command_at is not None and now - self._command_at < USER_INPUT_SEC))
        # The focus moved a moment ago and the user did not move it.
        taken = not self._chosen and self._taken is not None and now - self._taken <= PENDING_SEC
        armed = self.hidden_app or now < self._armed_until
        if kind == self.kind:
            self._own.add(front)
            if taken:
                self._grabbed = self._taken
                if armed:
                    if self.hidden_app:
                        self.desk.hide(front)
                    if self.prior:
                        self.desk.activate(self.prior)
        elif kind == "" and front != self.prior:
            # Some other app, because a jobo browser is being launched or just
            # took the screen to the desktop it is pinned to: not the user's doing.
            fallout = not self._chosen and (now < self._launch_until or (
                armed and self._grabbed is not None and now - self._grabbed <= PENDING_SEC))
            if fallout and self.prior and self.desk.activate(self.prior):
                pass
            elif self._chosen or not self.prior or now - self._taken >= SETTLE_SEC:
                self.prior = front
        self._last = front
        if self.hidden_app:
            self._keep_hidden(front, now)

    def _watch_targets(self) -> None:
        try:
            ids = self.page_ids(self.cdp_url)
        except Exception:  # not up yet, or gone
            return
        if ids - (self._targets or set()):
            self.arm()
        self._targets = ids

    def _keep_hidden(self, front: int, now: float) -> None:
        if not self._own and now >= self._next_scan:
            self._next_scan = now + PID_SCAN_SEC
            self._own.update(self.desk.browser_pids(self.kind))
        for pid in list(self._own):
            if pid == front and self._chosen:
                continue
            hidden = self.desk.hidden(pid)
            if hidden is None:  # quit, or not registered as an app yet
                self._own.discard(pid)
            elif not hidden:
                self.desk.hide(pid)

    # -- the thread --------------------------------------------------------

    def start(self) -> None:
        self.look_first()
        self._thread = threading.Thread(target=self._run, name="jobo-quiet-browser", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        failures = 0
        while not self._stop.wait(TICK_SEC):
            try:
                self.step()
                failures = 0
            except Exception as e:
                failures += 1
                if failures >= 50:
                    logger.warning("Cannot keep jobo's browser out of focus any more: %s", e)
                    return

    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)


class _Off:
    """Stands in for a Guard when there is nothing to do."""

    def arm(self, seconds: float = ARM_SEC) -> None:
        pass

    def launching(self, seconds: float = LAUNCH_SEC) -> None:
        pass

    def launched(self) -> None:
        pass

    def stop(self) -> None:
        pass


OFF = _Off()
_GUARDS: dict[str, Guard] = {}
_LOCK = threading.Lock()


def watch(kind: str, cdp_url: str = "") -> Guard | _Off:
    """The running guard for this browser, started if need be. Never raises.

    Call it before starting a browser, so the app to give the focus back to is
    the one in front now. With `cdp_url`, new tabs and windows arm it.
    """
    if not enabled():
        return OFF
    cdp_url = cdp_url.rstrip("/")
    key = cdp_url or kind
    try:
        with _LOCK:
            guard = _GUARDS.get(key)
            if guard is None or not guard.alive():
                guard = Guard(MacDesk(), kind, cdp_url=cdp_url)
                guard.start()
                _GUARDS[key] = guard
                logger.info("Keeping jobo's browser from taking focus (%s=0 turns that off).", SETTING)
            return guard
    except Exception as e:
        logger.warning("Cannot keep jobo's browser out of focus: %s", e)
        return OFF


def open_tab(cdp_url: str, url: str, timeout: float = 5.0) -> dict | None:
    """Open `url` in a background tab, which does not bring the browser forward.

    Returns {"id": targetId}, or None when the setting is off or it did not work:
    the caller then opens the tab as before (/json/new activates it).
    """
    if not enabled():
        return None
    ws = None
    try:
        import websocket

        with urllib.request.urlopen(cdp_url.rstrip("/") + "/json/version", timeout=timeout) as r:
            browser_ws = json.loads(r.read())["webSocketDebuggerUrl"]
        ws = websocket.create_connection(browser_ws, timeout=timeout, suppress_origin=True)
        ws.send(json.dumps({"id": 1, "method": "Target.createTarget",
                            "params": {"url": url, "background": True}}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            reply = json.loads(ws.recv())
            if reply.get("id") == 1:
                return {"id": reply["result"]["targetId"]}
        return None
    except Exception as e:
        logger.debug("Could not open a background tab: %s", e)
        return None
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
