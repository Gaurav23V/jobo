"""This process's hold on jobo's one shared Chromium (module4/shared_browser.py).

Every apply worker, and everything it starts, drives the same browser: one headed Chromium on
jobo's profile, with one set of sign-ins. What a worker passes around as "the browser's address"
(JOBO_TOOL_CDP_URL for the per-job tool server) is its own View, which lists only its own tabs.
Tabs are swept after each job so a long run doesn't accumulate dozens of them.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from module4 import shared_browser
from policy import host, quiet_browser

logger = logging.getLogger(__name__)


# This process's view of the shared browser, once it has asked for the browser.
_VIEW: shared_browser.View | None = None


def cdp_url() -> str:
    """The address of this process's view; the browser's own before there is one."""
    return _VIEW.url if _VIEW is not None else f"http://127.0.0.1:{shared_browser.configured_port()}"


def view_port() -> int | None:
    """The port other workers can read this worker's tab list from."""
    return _VIEW.port if _VIEW is not None else None


def _find_chrome_binary() -> str:
    path = host.find_chrome(os.environ.get("JOBO_CHROME_BIN", ""))
    if path:
        return path
    apps = " or ".join(Path(b).parts[0] for b in host.MAC_APP_BINARIES) + ", or " if host.is_macos() else ""
    raise RuntimeError(
        f"No Chrome/Chromium found (tried {apps}{', '.join(host.PATH_CANDIDATES)} on PATH). "
        f"Install one ({host.chrome_install_hint()}) or set JOBO_CHROME_BIN."
    )


def _launch(profile_dir: Path, port: int, *, quiet: bool = True) -> None:
    """Start Chromium on jobo's profile. Raises RuntimeError when it cannot even be tried."""
    binary = _find_chrome_binary()
    profile_dir.mkdir(parents=True, exist_ok=True)
    args = [
        binary,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--disable-features=InfiniteSessionRestore",
        # One cookie store for every launch. Without this, Chromium encrypts
        # cookies with the desktop keyring when it can reach one and with a
        # fixed key when it cannot (cron has no D-Bus). A relaunch from the
        # other kind of environment cannot decrypt the cookies and drops all
        # of them: on 2026-10-14 an unattended relaunch of the LinkedIn
        # browser wiped its LinkedIn and Google sessions. The profile is on
        # the user's own machine either way.
        "--password-store=basic",
    ]
    if host.is_macos():
        args += [
            # macOS ignores --password-store; this is its "fixed key" switch, so
            # the same cookie store works from any shell (and no Keychain prompt).
            "--use-mock-keychain",
            # A visible window the user has covered must keep running its
            # animation frames, or some forms never re-enable their buttons.
            "--disable-backgrounding-occluded-windows",
        ]
        if quiet:
            args += quiet_browser.launch_args(quiet_browser.APPLY)
    env = dict(os.environ)
    # DISPLAY/XAUTHORITY are an X11 (Linux) concept. macOS opens headed
    # windows through the logged-in user's window server and never sets
    # DISPLAY, so only enforce it on Linux.
    if sys.platform.startswith("linux") and not env.get("DISPLAY"):
        raise RuntimeError(
            "DISPLAY not set: headed Chromium on Linux needs a GUI session env "
            "(DISPLAY/XAUTHORITY). daily_pipeline.sh must export these before "
            "invoking `jobo apply`."
        )

    logger.info("Launching browser: %s", " ".join(args))
    subprocess.Popen(
        args,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def start_browser(profile_dir: Path, *, quiet: bool = True) -> str:
    """The shared browser's own address, started if needed. Does not touch this process's view.

    Raises RuntimeError if the browser never comes up (e.g. missing DISPLAY for headed mode) or
    another program holds its port.
    """
    guard = quiet_browser.OFF

    def launch(port: int) -> None:
        nonlocal guard
        if quiet:  # before the launch: it remembers which app has the focus now
            guard = quiet_browser.watch(quiet_browser.APPLY, f"http://127.0.0.1:{port}")
            guard.launching(shared_browser.START_TIMEOUT_SEC)
        _launch(profile_dir, port, quiet=quiet)

    url = shared_browser.ensure(profile_dir, launch)
    guard.launched()
    if quiet:
        quiet_browser.watch(quiet_browser.APPLY, url)
    return url


def ensure_browser_running(profile_dir: Path, *, quiet: bool = True) -> str:
    """Idempotent: this process's view of the shared browser, which is started if needed.

    On macOS the browser does not keep the focus (policy/quiet_browser.py);
    `quiet=False` is for a window the user is asked to work in.
    """
    global _VIEW
    url = start_browser(profile_dir, quiet=quiet)
    if _VIEW is None:
        closed = shared_browser.close_leftovers(url)
        if closed:
            logger.info("Closed %d tab(s) a stopped run had left open.", closed)
        _VIEW = shared_browser.View(url, find_again=lambda: shared_browser.find(profile_dir), background=quiet)
        atexit.register(release)
    elif _VIEW.real != url or not _VIEW.alive():
        _VIEW.attach(url)
    ensure_guard_tab()
    return _VIEW.url


def release() -> None:
    """Close this process's tabs and its view. The browser itself stays open."""
    global _VIEW
    view, _VIEW = _VIEW, None
    if view is not None:
        view.close()


def close_extra_tabs(*, keep: int = 1) -> None:
    """Best-effort cleanup: close all but the first `keep` of this worker's own tabs.

    Called between jobs so a long apply run (dozens of jobs over hours)
    doesn't accumulate open tabs and bloat memory. Never raises — a failed
    cleanup just leaves an extra tab around, not worth failing the run over.

    One tab always stays: the worker needs somewhere to work, and Chromium exits when its
    last page closes (on the 2026-09-03 run that cost 36 jobs).
    """
    if _VIEW is None:
        return  # without a view there is no telling whose tabs these are
    base = _VIEW.url
    try:
        with urllib.request.urlopen(f"{base}/json/list", timeout=3) as resp:
            tabs = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        logger.debug("close_extra_tabs: could not list tabs: %s", e)
        return

    pages = [t for t in tabs if t.get("type") == "page"]
    keep = max(1, keep)  # never close everything
    closed: list[str] = []
    for tab in pages[keep:]:
        tab_id = tab.get("id")
        if not tab_id:
            continue
        try:
            urllib.request.urlopen(f"{base}/json/close/{tab_id}", timeout=3)
            closed.append(tab_id)
        except Exception as e:
            logger.debug("close_extra_tabs: failed to close %s: %s", tab_id, e)

    # A close is asynchronous; the next caller must not see these tabs as
    # live (and pick one of them as the tab to keep). See linkedin_router._wait_gone.
    deadline = time.monotonic() + 5
    while closed and time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base}/json/list", timeout=3) as resp:
                live = {t.get("id") for t in json.loads(resp.read().decode("utf-8"))}
        except Exception:
            break
        if not live.intersection(closed):
            break
        time.sleep(0.2)

    ensure_guard_tab()


def ensure_guard_tab() -> bool:
    """Guarantee that this worker has a tab of its own.

    Returns True if a tab is present (or was created), False if the browser
    could not be reached at all.
    """
    if _VIEW is None:
        return False
    base = _VIEW.url
    try:
        with urllib.request.urlopen(f"{base}/json/list", timeout=3) as resp:
            tabs = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return False

    if any(t.get("type") == "page" for t in tabs):
        return True

    for method in ("PUT", "GET"):
        try:
            req = urllib.request.Request(
                f"{base}/json/new?about:blank", method=method
            )
            with urllib.request.urlopen(req, timeout=5):
                return True
        except Exception:
            continue
    logger.error("Could not open a tab in jobo's browser.")
    return False


def ensure_healthy(profile_dir: Path) -> str | None:
    """Verify the browser is reachable, relaunching it if it died.

    Call this BEFORE EVERY JOB, not once per run: anything that killed Chromium
    mid-run (a crash, an OOM) used to turn every remaining job into an instant
    failure. Returns this worker's address for it, or None if the browser cannot
    be brought back.
    """
    if _VIEW is not None and _VIEW.alive():
        ensure_guard_tab()
        return _VIEW.url
    logger.warning("jobo's browser is not reachable; starting it again.")
    try:
        return ensure_browser_running(profile_dir)
    except RuntimeError as e:
        logger.error("Could not relaunch the browser: %s", e)
        return None


# Hosts of the tabs the handoff helpers (clicker, form_filler, uploader) saw
# when they listed this browser's pages. The apply driver reads them to learn
# which ATS the agent is on without making a browser request of its own.
_SEEN_HOSTS: dict[str, set[str]] = {}


def note_tabs(cdp_url: str, tabs: list[dict]) -> None:
    from urllib.parse import urlparse

    hosts = _SEEN_HOSTS.setdefault(cdp_url, set())
    for t in tabs:
        try:
            host = urlparse(str(t.get("url") or "")).hostname
        except ValueError:
            continue
        if host:
            hosts.add(host.lower())


def seen_hosts(cdp_url: str) -> set[str]:
    return set(_SEEN_HOSTS.get(cdp_url, ()))


def forget_tabs(cdp_url: str) -> None:
    _SEEN_HOSTS.pop(cdp_url, None)
