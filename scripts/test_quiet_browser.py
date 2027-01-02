#!/usr/bin/env python3
"""jobo's browser must not take the focus on macOS, and enrich reads every job in one tab.

  1. The guard (policy/quiet_browser.py) against a fake desktop: when it hands the
     focus back and when it leaves the user alone.
  2. How jobo starts its browsers (no browser is started here).
  3. The one enrich tab against a real headless browser and local pages: nothing
     of one job may be saved under another.
  4. The apply side against a real headless browser: background tabs, no activation.

No window is ever opened and the real desktop is never asked anything.

Run: bash scripts/run_regression_tests.sh test_quiet_browser
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from db.models import Base, JobModel  # noqa: E402
from module2 import linkedin_fetch, linkedin_guest  # noqa: E402
from module2 import runner as m2runner  # noqa: E402
from module4 import browser_session, cdp_browser, linkedin_session, shared_browser  # noqa: E402
from policy import quiet_browser  # noqa: E402
from scripts import run_isolated_regressions as harness  # noqa: E402
from scripts import testbrowser  # noqa: E402

results: list[bool] = []


def check(label: str, ok: bool, note: object = "") -> None:
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + ("" if ok or note == "" else f"  [{note}]"))


@contextlib.contextmanager
def env(**values):
    with patch.dict(os.environ):
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield


# --- 1. the guard ------------------------------------------------------------

USER, ENRICH_PID, APPLY_PID, OTHER, PASSING = 10, 20, 30, 40, 50
LAUNCH_OVER = quiet_browser.LAUNCH_SPILL_SEC + 1
COMMANDS = {
    USER: "/Applications/Editor.app/Contents/MacOS/Editor",
    OTHER: "/Applications/Brave.app/Contents/MacOS/Brave --user-data-dir=/x --remote-debugging-port=9222",
    PASSING: "/Applications/Mail.app/Contents/MacOS/Mail",
    ENRICH_PID: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --jobo-browser=enrich about:blank",
    APPLY_PID: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --jobo-browser=apply",
}


class Desk:
    """A desktop: who is in front, who is hidden, what the guard did."""

    def __init__(self):
        self.front = USER
        self.hidden_pids: set[int] = set()
        self.log: list[tuple[str, int]] = []
        self.click = self.cmd = False
        self.activation_works = True

    def front_pid(self):
        return self.front

    def command(self, pid):
        return COMMANDS.get(pid, "")

    def clicked(self):
        return self.click

    def command_down(self):
        return self.cmd

    def browser_pids(self, kind):
        return [p for p, c in COMMANDS.items() if quiet_browser.marked_kind(c) == kind]

    def hidden(self, pid):
        return pid in self.hidden_pids

    def hide(self, pid):
        self.log.append(("hide", pid))
        self.hidden_pids.add(pid)
        if self.front == pid:  # macOS moves on to the previous app
            self.front = USER

    def activate(self, pid):
        self.log.append(("activate", pid))
        if self.activation_works:
            self.front = pid
        return self.activation_works


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


def guard_for(kind, desk=None, **kw):
    desk, clock = desk or Desk(), Clock()
    guard = quiet_browser.Guard(desk, kind, clock=clock, **kw)
    guard.look_first()

    def step(front=None, later=0.02):
        clock.now += later
        if front is not None:
            desk.front = front
        guard.step()

    return desk, guard, step


def guard_logic() -> None:
    print("1. The guard")
    desk, guard, step = guard_for("apply")
    guard.arm(10)
    step(APPLY_PID)
    check("apply: a browser that comes to the front is sent back", desk.front == USER, desk.log)
    check("apply: by activating the app that had the focus, never hiding", desk.log == [("activate", USER)], desk.log)

    desk, guard, step = guard_for("apply")
    step(APPLY_PID)
    step()
    check("apply, nothing happening: going to its desktop is left alone", desk.front == APPLY_PID and not desk.log, desk.log)
    step(later=quiet_browser.PENDING_SEC + 1)
    guard.arm(3)
    step()
    check("apply: and a later new tab does not throw the user out of it", desk.front == APPLY_PID and not desk.log, desk.log)

    for what in ("click", "cmd"):
        desk, guard, step = guard_for("apply")
        guard.arm(10)
        setattr(desk, what, True)
        if what == "cmd":
            step()
            desk.cmd = False  # Command is released as the app switcher switches
        step(APPLY_PID)
        check(f"apply: a user's own switch ({what}) is left alone even while armed",
              desk.front == APPLY_PID and not desk.log, desk.log)

    for what in ("click", "cmd"):
        desk, guard, step = guard_for("apply")
        guard.launching(30)
        setattr(desk, what, True)
        step()
        step(APPLY_PID)
        check(f"launch: a {what} just before the browser appears does not let it keep the focus",
              desk.front == USER, desk.log)

    desk, guard, step = guard_for("apply")
    step(APPLY_PID)
    guard.arm(3)
    step(later=0.2)
    check("apply: a new tab noticed just after the window took focus still sends it back", desk.front == USER, desk.log)

    ids: list[set[str]] = [{"a"}]
    desk, guard, step = guard_for("apply", cdp_url="http://x", page_ids=lambda url: ids[0])
    step(later=1)
    step(later=10)  # the first list armed it; that has run out
    desk.log.clear()
    ids[0] = {"a", "popup"}
    step(APPLY_PID, later=0.2)
    check("apply: a new tab or window arms the guard by itself", desk.front == USER, desk.log)

    desk, guard, step = guard_for("apply")
    desk.activation_works = False
    guard.arm(10)
    step(APPLY_PID)
    step()
    desk.activation_works = True
    step()
    check("apply: a refused activation is tried again; the browser is never hidden or shown",
          desk.front == USER and {what for what, _ in desk.log} == {"activate"}, desk.log)

    # A real run on a pinned browser: a new tab took the screen to its desktop, and apps
    # were in front for a moment each on the way, before the new tab was even noticed.
    ids = [{"a"}]
    desk, guard, step = guard_for("apply", cdp_url="http://x", page_ids=lambda url: ids[0])
    step(later=10)
    step(later=10)
    desk.log.clear()
    step(APPLY_PID, later=1)
    step(PASSING, later=0.06)
    check("pinned browser: an app passed on the way is not taken for the user's", guard.prior == USER, guard.prior)
    ids[0] = {"a", "new"}
    step(APPLY_PID, later=0.2)
    step(OTHER, later=0.2)
    check("pinned browser: the focus goes back to the user's app, not to one on the way",
          desk.front == USER and guard.prior == USER and {p for _, p in desk.log} == {USER}, (desk.front, desk.log))
    step(OTHER, later=5)
    step(later=quiet_browser.SETTLE_SEC)
    check("an app that stays in front without a click becomes the user's",
          guard.prior == OTHER and desk.front == OTHER, (guard.prior, desk.front))

    desk, guard, step = guard_for("apply")
    guard.launching(30)
    step(OTHER, later=1)
    check("launch: focus landing on another app (a pinned browser's desktop) is handed back",
          desk.front == USER and guard.prior == USER, (desk.front, guard.prior, desk.log))
    step()
    desk.click = True
    step(OTHER)
    check("launch: an app the user clicks on is left in front", desk.front == OTHER and guard.prior == OTHER, desk.log)
    desk.click = False
    guard.launched()
    step(USER, later=LAUNCH_OVER)
    desk.log.clear()
    step(OTHER)
    check("after the launch, switching apps is never undone", desk.front == OTHER and not desk.log, desk.log)

    desk, guard, step = guard_for("enrich")
    step()
    check("enrich: its browser is hidden even when it opened behind", ("hide", ENRICH_PID) in desk.log, desk.log)
    desk.hidden_pids.clear()
    step(ENRICH_PID)
    check("enrich: taking focus -> hidden and the user's app activated",
          desk.front == USER and ENRICH_PID in desk.hidden_pids and ("activate", USER) in desk.log, desk.log)
    step()  # the guard sees the user's app in front again
    desk.click = True
    desk.hidden_pids.clear()
    desk.log.clear()
    step(ENRICH_PID)
    step()
    check("enrich: a click on it brings it up and it stays", desk.front == ENRICH_PID and not desk.log, desk.log)
    desk.click = False
    step(USER)
    check("enrich: hidden again once the user leaves", ENRICH_PID in desk.hidden_pids, desk.log)
    check("enrich: the apply browser and the user's own browser are never touched",
          not {APPLY_PID, OTHER} & {p for _, p in desk.log}, desk.log)

    desk, guard, step = guard_for("apply")
    guard.arm(10)
    step(ENRICH_PID)
    step(APPLY_PID, later=0.1)
    check("another jobo browser is never the app given the focus back to",
          guard.prior == USER and desk.front == USER, (guard.prior, desk.log))
    step(later=10)  # the guard is no longer armed
    step(OTHER, later=0.1)
    step(later=quiet_browser.SETTLE_SEC)
    check("the user's own debuggable browser is an ordinary app", guard.prior == OTHER)

    desk = Desk()
    desk.front = APPLY_PID
    desk, guard, step = guard_for("apply", desk)
    guard.arm(10)
    step()
    check("a browser the user was already in is left alone", desk.front == APPLY_PID and not desk.log, desk.log)

    desk = Desk()
    desk, guard, step = guard_for("apply", desk, cdp_url="http://127.0.0.1:9222", page_ids=lambda url: set())
    guard.arm(10)
    step(OTHER)
    check("the browser on the guard's own port is jobo's even without the mark (left open by an older run)",
          desk.front == USER, desk.log)

    check("a renderer process is not the browser", quiet_browser.marked_kind(
        "Helper --type=renderer --jobo-browser=apply") == "")


def closed_url() -> str:
    """A local address nothing listens on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


def settings() -> None:
    print("1b. The setting, and failing safely")
    with env(JOBO_QUIET_BROWSER=None):
        check("on by default on macOS", quiet_browser.enabled("darwin"))
        check("never on Linux", not quiet_browser.enabled("linux"))
    for value in ("0", "false", "off", "no"):
        with env(JOBO_QUIET_BROWSER=value):
            check(f"JOBO_QUIET_BROWSER={value} turns it off", not quiet_browser.enabled("darwin")
                  and quiet_browser.launch_args("apply") == [] and quiet_browser.watch("apply") is quiet_browser.OFF)

    def broken():
        raise OSError("no AppKit here")

    with patch.object(quiet_browser, "enabled", lambda *a: True), patch.object(quiet_browser, "MacDesk", broken):
        check("a macOS call that fails leaves the browser as before, without raising",
              quiet_browser.watch("apply", closed_url()) is quiet_browser.OFF)
    class Raising(Desk):
        calls = 0

        def front_pid(self):
            self.calls += 1
            if self.calls > 1:
                raise OSError("gone")
            return USER

    with patch.object(quiet_browser, "TICK_SEC", 0.001):
        guard = quiet_browser.Guard(Raising(), "apply")
        guard.start()
        guard._thread.join(timeout=20)
    check("a guard whose calls keep failing gives up quietly", not guard.alive())


# --- 2. how jobo starts its browsers -----------------------------------------


class FakeGuard:
    def __init__(self, events):
        self.events = events

    def arm(self, seconds=0):
        self.events.append("arm")

    def launching(self, seconds=0):
        self.events.append("launching")

    def launched(self):
        self.events.append("launched")

    def stop(self):
        self.events.append("stop")


class FakePlaywright:
    def __init__(self, events):
        self.events, self.kwargs, self.contexts = events, {}, []
        self.chromium = self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def launch(self, **kw):
        self.kwargs = kw
        self.events.append("launch")
        return self

    def launch_persistent_context(self, user_data, **kw):
        return self.launch(**kw)

    def connect_over_cdp(self, url):
        self.events.append("connect")
        return self

    def new_context(self):
        return self

    def close(self):
        pass


def launches(base: Path) -> None:
    print("2. How jobo starts its browsers on macOS")
    binary = base / "chrome-bin"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)

    def apply_launch(platform="darwin", setting=None, running=False, **kw):
        events: list[str] = []
        argv: list[str] = []

        def popen(args, **_):
            events.append("popen")
            argv.extend(args)

        def watch(kind, cdp_url=""):
            if not quiet_browser.enabled():
                return quiet_browser.OFF
            events.append(f"watch {kind}")
            return FakeGuard(events)

        profile = base / "profile"
        with patch.object(sys, "platform", platform), \
                env(JOBO_CHROME_BIN=str(binary), JOBO_BROWSER_CDP_PORT="45999", DISPLAY=":0",
                    JOBO_QUIET_BROWSER=setting), \
                patch.object(browser_session.subprocess, "Popen", popen), \
                patch.object(shared_browser, "command_line",
                             lambda *a, **k: f"x --user-data-dir={profile}" if running or argv else None), \
                patch.object(quiet_browser, "watch", watch):
            browser_session.start_browser(profile, **kw)
        return argv, events

    argv, events = apply_launch()
    check("apply browser: marked as jobo's", "--jobo-browser=apply" in argv, argv)
    check("apply browser: the guard looks at the focus before the launch",
          events[:4] == ["watch apply", "launching", "popen", "launched"], events)
    for label, kwargs in (("Linux", {"platform": "linux"}), ("JOBO_QUIET_BROWSER=0", {"setting": "0"})):
        argv, events = apply_launch(**kwargs)
        check(f"apply browser, {label}: command line as before", not any("jobo-browser" in a for a in argv), argv)
    argv, events = apply_launch(quiet=False)
    check("a window the user must sign in to is not sent away",
          events == ["popen"] and not any("jobo-browser" in a for a in argv), (events, argv))
    argv, events = apply_launch(running=True)
    check("a browser already running is watched for later tabs", events == ["watch apply"] and not argv, events)

    def enrich_launch(platform="darwin", **settings):
        events: list[str] = []
        fake = FakePlaywright(events)

        def watch(kind, cdp_url=""):
            if not quiet_browser.enabled():
                return quiet_browser.OFF
            events.append(f"watch {kind}")
            return FakeGuard(events)

        base_env = dict(JOBO_CHROME_BIN=str(binary), JOBO_PLAYWRIGHT_CDP_URL=None,
                        JOBO_PLAYWRIGHT_USER_DATA_DIR=None, JOBO_PLAYWRIGHT_HEADLESS=None,
                        JOBO_LINKEDIN_EMAIL=None, JOBO_QUIET_BROWSER=None, NODE_OPTIONS=None)
        with patch.object(sys, "platform", platform), env(**{**base_env, **settings}), \
                patch.object(linkedin_fetch, "sync_playwright", lambda: fake), \
                patch.object(quiet_browser, "watch", watch):
            with linkedin_fetch.playwright_browser_context():
                events.append("run")
        return fake.kwargs, events

    for label, kwargs in (("vanilla", {}), ("persistent profile", {"JOBO_PLAYWRIGHT_USER_DATA_DIR": str(base / "pw")})):
        kw, events = enrich_launch(**kwargs)
        check(f"enrich {label}: guarded from before the launch to after the close",
              events == ["watch enrich", "launching", "launch", "launched", "run", "stop"]
              and kw.get("args") == ["--jobo-browser=enrich"],
              (events, kw))
    for label, kwargs in (("Linux", {"platform": "linux"}), ("headless", {"JOBO_PLAYWRIGHT_HEADLESS": "1"}),
                          ("turned off", {"JOBO_QUIET_BROWSER": "0"})):
        kw, events = enrich_launch(**kwargs)
        check(f"enrich, {label}: no guard, nothing added", "args" not in kw and events == ["launch", "run"],
              (events, kw))
    kw, events = enrich_launch(JOBO_PLAYWRIGHT_CDP_URL=closed_url())
    check("enrich over the user's own browser (CDP): never hidden", events == ["connect", "run"], events)


# --- 3. one tab, nothing carried over ----------------------------------------


def posting(n: str, extra: str = "") -> str:
    return (f"<html><head><title>{n} | LinkedIn</title></head><body><main><h1>Title-{n}</h1>"
            f'<a href="https://www.linkedin.com/company/{n}">Company-{n}</a>'
            f'<span class="topcard__flavor-meta">Place-{n}</span>'
            f'<div class="show-more-less-html__markup">Description-{n} ' + f"detail-{n} " * 20 + "</div>"
            '<button class="show-more-less-html__button" onclick="this.dataset.done=1">Show more</button>'
            f"</main>{extra}</body></html>")


PAGES = {
    # Page A keeps trying to interfere with whoever comes next.
    "/a": posting("Alpha", "<script>window.onbeforeunload = e => { e.preventDefault(); return 'stay?'; };"
                           "window.open('/popup');alert('hello')</script>"),
    "/c": posting("Gamma"),
    "/e": posting("Epsilon"),
    "/late": posting("Late"),
    "/popup": posting("Popup"),
    **{f"/kept{n}": posting(f"Kept{n}", "<script>const k = sessionStorage.getItem('job') || window.name;"
                            "if (k) document.querySelector('h1').textContent = k;"
                            "sessionStorage.setItem('job', 'Title-Kept' + %d);"
                            "window.name = 'Title-Kept' + %d</script>" % (n, n)) for n in (1, 2)},
    "/link": "<html><body><a href='/e' target='_blank' style='display:block;padding:20px'>Open</a></body></html>",
    "/empty": "<html><body></body></html>",
}


class Site(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/late":
            time.sleep(1)
        if path == "/dropped":  # the connection closes without an answer
            self.close_connection = True
            return
        if path == "/hangs":
            time.sleep(6)
            self.close_connection = True
            return
        if path == "/nothing":
            self.send_response(204)
            self.end_headers()
            return
        body = PAGES.get(path, "<html><body>not found</body></html>").encode()
        self.send_response(200 if path in PAGES else 500)
        self.send_header("Content-Type", "application/octet-stream" if path == "/download" else "text/html")
        if path == "/download":
            self.send_header("Content-Disposition", "attachment; filename=job.bin")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextlib.contextmanager
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@contextlib.contextmanager
def database(base: Path, urls: list[str]):
    path = base / f"jobs-{time.monotonic_ns()}.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    for number, url in enumerate(urls, 1):
        session.add(JobModel(id=number, job_url=url, applied=False, referred_json="[]", metadata_json="{}",
                             module2_attempted=False, module4_attempts=0))
    session.commit()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def stored(job: JobModel) -> str:
    return " ".join(str(v) for v in (job.job_title, job.company_name, job.location, job.metadata_json,
                                     job.module2_last_error))


@contextlib.contextmanager
def enriching(on_saved=None, on_context=None):
    """The real run_enrich and a real headless browser, with local pages standing in for LinkedIn."""
    real_open, real_context, real_save = (linkedin_fetch.JobTab._open, m2runner.playwright_browser_context,
                                          m2runner._save_one)
    seen: dict = {"tabs": [], "context": None}

    def opened(tab):
        page = real_open(tab)
        seen["tabs"].append(page)
        go, wait = page.goto, page.wait_for_timeout
        # A page that never answers must not take the real 90 seconds, and the
        # local pages need no time to render.
        page.goto = lambda url, **kw: go(url, **{**kw, "timeout": min(kw.get("timeout", 4_000), 4_000)})
        page.wait_for_timeout = lambda ms: wait(min(ms, 300))
        return page

    @contextlib.contextmanager
    def context():
        with real_context() as ctx:
            seen["context"] = ctx
            if on_context:
                on_context(ctx)
            yield ctx

    def save(session, job, ext, **kw):
        out = real_save(session, job, ext, **kw)
        if on_saved:
            on_saved(job, seen)
        return out

    with env(JOBO_PLAYWRIGHT_HEADLESS="1", JOBO_PLAYWRIGHT_CDP_URL=None, JOBO_PLAYWRIGHT_USER_DATA_DIR=None,
             JOBO_LINKEDIN_EMAIL=None, JOBO_ENRICH_DELAY_MS_MAX=None), \
            patch.object(linkedin_fetch.JobTab, "_open", opened), \
            patch.object(m2runner, "playwright_browser_context", context), \
            patch.object(m2runner, "_save_one", save), \
            patch.object(m2runner, "is_linkedin_url", lambda url: True), \
            patch.object(linkedin_fetch, "_SCRAPE_RETRY_DELAYS_MS", (50, 50)), \
            patch.object(linkedin_guest, "fetch_guest_posting", lambda url: None):
        yield seen


def one_tab(base: Path) -> None:
    print("3. One tab for the whole enrich run (headless)")
    refused = closed_url() + "/x"
    bad = ["/dropped", "/nothing", "/download", "/hangs", "/empty", "/error"]
    with site() as root:
        # Every row that cannot be read comes right after a page full of job A.
        paths = [p for b in bad for p in ("/a", b)] + ["/a", None, "/a", "/c"]
        urls = [root + p if p else refused for p in paths]
        def wander(job, seen):
            # Job A's page starts going somewhere else just as the next job is due.
            if job.job_url.endswith("/a"):
                seen["tabs"][-1].evaluate("setTimeout(() => { location.href = '/late' }, 0)")

        with database(base, urls) as session, enriching(on_saved=wander) as seen:
            result = m2runner.run_enrich(session)
            rows = session.query(JobModel).order_by(JobModel.id).all()
            good = {"/a": "Alpha", "/c": "Gamma"}
            for path, row in zip(paths, rows):
                text = stored(row)
                if path in good:
                    check(f"job {row.id} ({path}): read its own page",
                          row.job_title == f"Title-{good[path]}" and f"Description-{good[path]}" in row.metadata_json,
                          text[:200])
                else:
                    others = [n for n in ("Alpha", "Late", "Popup", "Gamma") if n in text]
                    check(f"job {row.id} ({path or 'refused connection'}): fails and keeps nothing of the job before",
                          not others and row.module2_enriched_at is None and bool(row.module2_last_error),
                          text[:200])
            check("every row was attempted", result.attempted == len(urls), result)
            check("one tab for the whole run, popups and dialogs included", len(seen["tabs"]) == 1, len(seen["tabs"]))
            check("the tab is closed with the run", seen["tabs"][0].is_closed())

        def rewrite(job, seen):
            seen["tabs"][-1].evaluate("document.querySelector('h1').textContent = 'Left over'")

        # Only the fragment differs: without a blank page in between, the browser
        # would not load anything and the job before would be read again.
        with database(base, [root + "/c", root + "/c#next"]) as session, enriching(on_saved=rewrite):
            m2runner.run_enrich(session)
            row = session.get(JobModel, 2)
            check("an address that would not reload the page still reads a fresh one",
                  row.job_title == "Title-Gamma", stored(row)[:200])

        with database(base, [root + "/kept1", root + "/kept2"]) as session, enriching() as seen:
            m2runner.run_enrich(session)
            row = session.get(JobModel, 2)
            check("what a page stored in the tab does not reach the next job",
                  row.job_title == "Title-Kept2" and len(seen["tabs"]) == 1, stored(row)[:200])

        def crash(job, seen):
            if job.id == 1:
                with contextlib.suppress(Exception):
                    seen["tabs"][-1].goto("chrome://crash", timeout=5_000)

        with database(base, [root + "/c", root + "/e"]) as session, enriching(on_saved=crash) as seen:
            m2runner.run_enrich(session)
            row = session.get(JobModel, 2)
            check("the tab dies: the next job gets a new one and is read", row.job_title == "Title-Epsilon"
                  and len(seen["tabs"]) == 2, (stored(row)[:200], len(seen["tabs"])))

        def kill(job, seen):
            table = harness.processes()  # {pid: (start, parent, argv, state)}
            mine = {os.getpid()}
            while True:
                more = {pid for pid, info in table.items() if info[1] in mine} - mine
                if not more:
                    break
                mine |= more
            browsers = [pid for pid in mine if "--remote-debugging-pipe" in table.get(pid, (0, 0, []))[2]
                        and not any(a.startswith("--type=") for a in table[pid][2])]
            for pid in browsers:
                os.kill(pid, signal.SIGKILL)
            seen["killed"] = len(browsers)
            browser = seen["context"].browser
            end = time.monotonic() + 30
            while browser.is_connected() and time.monotonic() < end:
                with contextlib.suppress(Exception):
                    browser.contexts  # noqa: B018
                    seen["tabs"][-1].wait_for_timeout(100)

        with database(base, [root + "/c", root + "/e", root + "/c"]) as session, enriching(on_saved=kill) as seen:
            raised = ""
            try:
                m2runner.run_enrich(session)
            except Exception as e:
                raised = str(e)[:200]
            rows = session.query(JobModel).order_by(JobModel.id).all()
            check("the browser is killed: the run stops with an error", seen.get("killed") and bool(raised),
                  (seen.get("killed"), raised))
            check("the browser is killed: the rows not read stay for the next run",
                  [r.module2_attempted for r in rows] == [True, False, False],
                  [(r.module2_attempted, r.module2_last_error) for r in rows])

        def second_tab(context):
            context.new_page().goto(root + "/e")

        real_background = linkedin_fetch._background_page
        opened: list = []

        def background(context):
            page = real_background(context)
            opened.append(page is not None and page.context is context)
            return page

        with database(base, [root + "/c"]) as session, enriching(on_context=second_tab), \
                patch.object(quiet_browser, "enabled", lambda *a: True), \
                patch.object(quiet_browser, "watch", lambda *a, **k: quiet_browser.OFF), \
                patch.object(quiet_browser, "launch_args", lambda kind: []), \
                patch.object(linkedin_fetch, "_background_page", background):
            m2runner.run_enrich(session)
            row = session.get(JobModel, 1)
            check("a window is already open: the job is read in a background tab of it",
                  opened == [True] and row.job_title == "Title-Gamma", (opened, stored(row)[:200]))


class StuckPage:
    """A tab that will not leave the job it is on: `goto` raises, or does nothing."""

    url = "https://www.linkedin.com/jobs/view/1/"

    def __init__(self, raises: bool):
        self.raises, self.closed = raises, False

    def goto(self, url, **kw):
        if self.raises:
            raise RuntimeError("navigation interrupted")

    def wait_for_function(self, js, **kw):
        pass

    def wait_for_timeout(self, ms):
        pass

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True


def stuck_tab() -> None:
    for raises in (True, False):
        pages: list[StuckPage] = []
        context = type("C", (), {"new_page": lambda self: pages.append(StuckPage(raises)) or pages[-1]})()
        tab = linkedin_fetch.JobTab(context)
        first = tab.blank()
        second = tab.blank()
        check(f"a tab that stays on the last job ({'error' if raises else 'silently'}) is replaced, never reused",
              second is not first and first.closed and not second.closed, (len(pages), first.closed))


# --- 4. the apply side -------------------------------------------------------


@contextlib.contextmanager
def headless_browser(base: Path):
    profile = base / "apply-profile"
    proc = subprocess.Popen(
        [testbrowser.chromium_bin(), "--headless=new", "--use-mock-keychain", "--no-first-run",
         "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = profile / "DevToolsActivePort"
        end = time.monotonic() + 90
        while not (port_file.is_file() and port_file.read_text().strip()) and time.monotonic() < end:
            time.sleep(0.2)
        yield f"http://127.0.0.1:{port_file.read_text().splitlines()[0]}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def apply_side(base: Path) -> None:
    print("4. Apply: tabs are opened and followed without activating anything (headless)")
    armed: list[str] = []
    asked: list[str] = []
    real_http = cdp_browser.Browser._http

    def http(self, path, *a, **k):
        asked.append(path)
        return real_http(self, path, *a, **k)

    def watch(kind, cdp_url=""):
        armed.append(kind)
        return quiet_browser.OFF

    def visible(browser):
        return browser.session.evaluate("document.visibilityState")

    with site() as root, headless_browser(base) as cdp, \
            patch.object(quiet_browser, "enabled", lambda *a: True), \
            patch.object(quiet_browser, "watch", watch), \
            patch.object(cdp_browser.Browser, "_http", http):
        view = shared_browser.View(cdp)  # what a worker talks to: every tab it opens goes through here
        created: list[dict] = []
        real_call = view._browser

        def call(method, **params):
            if method == "Target.createTarget":
                created.append(params)
            return real_call(method, **params)

        view._browser = call
        view.open()
        browser = cdp_browser.Browser(view.url)
        try:
            browser.navigate(root + "/c")
            check("a new tab is opened in the background, in a window of its own",
                  bool(view.open(root + "/e")) and all(c["background"] and c["newWindow"] for c in created), created)
            end = time.monotonic() + 30
            while time.monotonic() < end and not any(p["url"].endswith("/e") for p in browser.pages()):
                time.sleep(0.2)
            asked.clear()
            armed.clear()
            browser.sync(follow_new=True)
            check("the new tab is followed and can be read", "Title-Epsilon" in browser.snapshot().text)
            check("it draws in its own window, so nothing has to be activated",
                  visible(browser) == "visible" and not armed and not any("/json/activate/" in p for p in asked), (armed, asked))
            asked.clear()
            armed.clear()
            other = [p["id"] for p in browser.pages()][1]
            browser._activate(other, first=False)
            check("a tab that is not first is activated even if it draws",
                  armed == ["apply"] and f"/json/activate/{other}" in asked, (armed, asked))
            asked.clear()
            armed.clear()
            with patch.object(browser, "_draws", lambda: True):
                browser._activate(other, first=True)
            check("the tab the browser itself switched to is not activated", not asked and not armed, (asked, armed))
            with patch.object(browser, "_draws", lambda: False):
                browser._activate(other, first=True)
            check("a first tab that is not drawing is still activated",
                  armed == ["apply"] and f"/json/activate/{other}" in asked, (armed, asked))
            browser.sync(follow_new=False)
            view.open(root + "/c#hidden")
            end = time.monotonic() + 30
            while time.monotonic() < end and not any(p["url"].endswith("#hidden") for p in browser.pages()):
                time.sleep(0.2)
            browser.sync(follow_new=True)
            check("a followed background tab ends up drawing", visible(browser) == "visible",
                  (visible(browser), browser.current_page()["url"]))

            # A visible Chrome sometimes never answers the release of a click that opens a tab.
            browser.navigate(root + "/link")
            browser.snapshot()
            link = next(k for k, v in browser.refs.items() if v["name"] == "Open")
            release = browser._mouse

            def unanswered(kind, x, y, **extra):
                release(kind, x, y, **extra)
                if kind == "mouseReleased":
                    end = time.monotonic() + 30
                    while len(browser.pages()) == tabs and time.monotonic() < end:
                        time.sleep(0.1)
                    raise cdp_browser.CdpError("Input.dispatchMouseEvent timed out")

            tabs = len(browser.pages())
            with patch.object(browser, "_mouse", unanswered):
                try:
                    browser.click(link)
                    error = ""
                except cdp_browser.CdpError as e:
                    error = str(e)
            check("a click that opened a tab is not reported as failed when the release goes unanswered",
                  not error and browser.current_page()["url"].endswith("/e"), (error, browser.current_page()["url"]))

            def lost(kind, x, y, **extra):
                if kind == "mouseReleased":
                    raise cdp_browser.CdpError("Input.dispatchMouseEvent timed out")

            browser.navigate(root + "/link")
            browser.snapshot()
            link = next(k for k, v in browser.refs.items() if v["name"] == "Open")
            with patch.object(browser, "_mouse", lost):
                try:
                    browser.click(link)
                    error = ""
                except cdp_browser.CdpError as e:
                    error = str(e)
            check("with no new tab, the failure is still reported", "timed out" in error, error)

            created.clear()
            browser.target_id = ""
            browser.known = set()
            for page in browser.pages()[1:]:
                browser._http(f"/json/close/{page['id']}")
            time.sleep(0.5)
            with patch.object(browser, "pages", side_effect=[[], browser.pages()]):
                browser.sync()
            check("a blank tab is opened in the background", len(created) == 1 and created[0]["background"], created)
            created.clear()
            check("the page jobo is on stays visible", visible(browser) == "visible", visible(browser))

            with patch.object(linkedin_session, "PROBE_URL", root + "/c"), \
                    patch.object(linkedin_session, "_http_json", wraps=linkedin_session._http_json) as calls:
                state = linkedin_session.probe_feed(view.url, settle_sec=3.0)
            check("the LinkedIn probe tab is opened in the background",
                  state.signed_in and len(created) == 1 and created[0]["background"], (state, calls.call_args_list, created))
        finally:
            browser.close()
            view.close()


def main() -> int:
    base = Path(tempfile.mkdtemp(prefix="jobo-quiet-"))
    try:
        guard_logic()
        settings()
        launches(base)
        stuck_tab()
        one_tab(base)
        apply_side(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    print(f"{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
