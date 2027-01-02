#!/usr/bin/env python3
"""jobo on macOS (and unchanged on Linux): browser lookup, how it is started,
hints, the manual-run schedule and the test runner's macOS branches.

Both platforms are exercised on either machine by stubbing `sys.platform`.
Offline: no browser and no subprocess is started; "apps" are empty files in a
temp folder.

Run: uv run python scripts/test_macos_ready.py
"""
from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from jobo_setup import doctor, wizard  # noqa: E402
from module2 import linkedin_fetch  # noqa: E402
from module4 import browser_session, form_widgets, run_status, shared_browser  # noqa: E402
from policy import host  # noqa: E402
from scripts import run_isolated_regressions as harness  # noqa: E402
from scripts import testbrowser  # noqa: E402

results: list[bool] = []


def check(label: str, ok: bool, note: object = "") -> None:
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + ("" if ok or note == "" else f"  [{note}]"))


def platform(name: str):
    return patch.object(sys, "platform", name)


def exe(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return str(path)


@contextlib.contextmanager
def env(**values):
    with patch.dict(os.environ):
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield


def lookup(base: Path) -> None:
    print("1. One browser lookup (policy/host.py)")
    system, user, bin_ = base / "Applications", base / "home" / "Applications", base / "bin"
    dirs = [system, user]
    chrome, chromium = host.MAC_APP_BINARIES
    on_path = {"google-chrome": exe(bin_ / "google-chrome")}

    def find(platform_name="darwin", override="", which=on_path.get):
        return host.find_chrome(override, platform=platform_name, which=which, app_dirs=dirs)

    check("macOS: nothing installed, nothing on PATH -> None", find(which=lambda n: None) is None)
    check("macOS without an app falls back to PATH", find() == on_path["google-chrome"], find())
    user_chromium = exe(user / chromium)
    check("macOS finds ~/Applications/Chromium.app before PATH", find() == user_chromium, find())
    user_chrome = exe(user / chrome)
    check("Google Chrome is preferred to Chromium", find() == user_chrome, find())
    system_chrome = exe(system / chrome)
    check("/Applications is preferred to ~/Applications", find() == system_chrome, find())
    own = exe(base / "own-browser")
    check("JOBO_CHROME_BIN (override) wins", find(override=own) == own)
    check("a JOBO_CHROME_BIN that does not exist is ignored", find(override=str(base / "no")) == system_chrome)
    bundle = base / "Picked" / "Google Chrome.app"
    inner = exe(bundle / "Contents" / "MacOS" / "Google Chrome")
    check("JOBO_CHROME_BIN naming a .app means the binary inside it", find(override=str(bundle)) == inner,
          find(override=str(bundle)))
    check("JOBO_CHROME_BIN naming a folder is not a browser", find(override=str(base / "Picked")) == system_chrome,
          find(override=str(base / "Picked")))
    check("Linux never looks in app bundles", find("linux") == on_path["google-chrome"], find("linux"))
    check("Linux: the override wins too", find("linux", override=own) == own)

    brave = exe(base / "Brave Browser.app" / "Contents" / "MacOS" / "Brave Browser")
    (bin_ / "chromium").symlink_to(brave)
    only_brave = {"brave-browser": brave, "chromium": str(bin_ / "chromium")}
    for name in ("darwin", "linux"):
        got = host.find_chrome(platform=name, which=only_brave.get, app_dirs=[base / "none"])
        check(f"{name}: Brave is never picked, by name or behind a chromium symlink", got is None, got)
    exe(base / "Brave" / chrome.replace("Google Chrome", "Brave Browser"))
    check("no Brave app is among the macOS candidates",
          not any("brave" in b.lower() for b in host.MAC_APP_BINARIES))


class _Launched(Exception):
    pass


def launch(base: Path, platform_name: str, **env_values) -> tuple[list[str] | None, str]:
    """ensure_browser_running with Popen captured: (argv, error text)."""
    seen: list[str] = []

    def popen(args, **kwargs):
        seen.extend(args)

    profile = base / "profile"
    with platform(platform_name), env(JOBO_CHROME_BIN=exe(base / "chrome-bin"), JOBO_BROWSER_CDP_PORT="45999",
                                      **env_values), \
            patch.object(browser_session.subprocess, "Popen", popen), \
            patch.object(shared_browser, "command_line", lambda *a, **k: f"x --user-data-dir={profile}" if seen else None):
        try:
            browser_session.start_browser(profile)
        except RuntimeError as exc:
            return None, str(exc)
    return seen, ""


def starting(base: Path) -> None:
    print("2. How the apply browser is started")
    args, err = launch(base, "darwin", DISPLAY=None)
    check("macOS starts without DISPLAY", args is not None, err)
    args = args or []
    check("macOS: visible window (no --headless)", not any(a.startswith("--headless") for a in args), args)
    check("macOS: jobo's own profile", f"--user-data-dir={base / 'profile'}" in args, args)
    check("macOS: one cookie store (--use-mock-keychain)", "--use-mock-keychain" in args)
    check("macOS: covered windows keep drawing", "--disable-backgrounding-occluded-windows" in args)
    args, _ = launch(base, "linux", DISPLAY=":0")
    check("Linux: none of the macOS flags", args is not None and "--use-mock-keychain" not in args
          and "--disable-backgrounding-occluded-windows" not in args, args)
    check("Linux: same cookie flag as before", "--password-store=basic" in (args or []))
    _, err = launch(base, "linux", DISPLAY=None)
    check("Linux still requires DISPLAY", "DISPLAY not set" in err, err)
    for name, hint in (("darwin", "brew install --cask google-chrome"), ("linux", "sudo apt install chromium")):
        with platform(name), patch.object(host, "find_chrome", lambda *a, **k: None):
            try:
                browser_session._find_chrome_binary()
                message = ""
            except RuntimeError as exc:
                message = str(exc)
        check(f"{name}: no browser -> the error says how to install one", hint in message, message)


class _Fake:
    """Stands in for sync_playwright(): records the launch arguments."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.chromium = self
        self.contexts: list = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def launch(self, **kw):
        self.calls.append(("launch", kw))
        return self

    def launch_persistent_context(self, user_data, **kw):
        self.calls.append(("persistent", kw))
        return self

    def new_context(self):
        return self

    def close(self):
        pass


def enrich(base: Path) -> None:
    print("3. Enrich (Playwright) uses the same browser on macOS")
    own = exe(base / "enrich-chrome")
    for name, user_data in (("darwin", None), ("linux", None), ("darwin", str(base / "pw")), ("linux", str(base / "pw"))):
        fake = _Fake()
        with platform(name), env(JOBO_CHROME_BIN=own, JOBO_PLAYWRIGHT_USER_DATA_DIR=user_data,
                                 JOBO_PLAYWRIGHT_CDP_URL=None, JOBO_PLAYWRIGHT_HEADLESS=None,
                                 JOBO_LINKEDIN_EMAIL=None, NODE_OPTIONS=None), \
                patch.object(linkedin_fetch, "sync_playwright", lambda: fake):
            with linkedin_fetch.playwright_browser_context():
                pass
        kind, kw = fake.calls[0]
        label = f"{name} {kind}"
        check(f"{label}: visible by default", kw.get("headless") is False, kw)
        if name == "darwin":
            check(f"{label}: the installed browser", kw.get("executable_path") == own and "channel" not in kw, kw)
        else:
            check(f"{label}: Playwright's own browser, as before", "executable_path" not in kw
                  and (kind == "launch" or kw.get("channel") == "chromium"), kw)


def probe(base: Path, platform_name: str, tools: dict[str, str], crontab: str | None = "") -> doctor.Probe:
    home = base / f"doctor-home-{platform_name}"
    home.mkdir(exist_ok=True)
    return doctor.Probe(
        which=tools.get, crontab=lambda: crontab, home=lambda: home,
        opencode_problem=lambda b: None, platform=platform_name, app_dirs=lambda: [home / "Applications"],
    )


def rows(base: Path, p: doctor.Probe) -> dict[str, doctor.Check]:
    root = base / "root"
    root.mkdir(exist_ok=True)
    with env(JOBO_CHROME_BIN=None, JOBO_OPENCODE_BIN=None, JOBO_BROWSER_PROFILE=None, JOBO_DATA_REPO=None,
             JOBO_LLM_BACKEND=None, JOBO_APPLY_RUNNER=None):
        return {c.name: c for c in doctor.run_checks(root, offline=True, probe=p)}


def checks_and_setup(base: Path) -> None:
    print("4. jobo doctor")
    mac, linux = rows(base, probe(base, "darwin", {})), rows(base, probe(base, "linux", {}))
    for name, brew, apt in (("chromium", "brew install --cask google-chrome", "sudo apt install chromium"),
                            ("latex", "brew install texlive", "sudo apt install latexmk"),
                            ("pandoc (cover letters)", "brew install pandoc", "sudo apt install pandoc")):
        check(f"macOS hint for {name}", brew in mac[name].hint, mac[name].hint)
        check(f"Linux hint for {name} unchanged", apt in linux[name].hint, linux[name].hint)
    check("no apt hint anywhere on macOS", not [c.hint for c in mac.values() if "apt " in c.hint])
    check("nothing asks for pdfinfo/poppler", not [c for c in (*mac.values(), *linux.values())
                                                  if "poppler" in c.hint or "pdfinfo" in c.name])
    for tab in ("", None, "0 1 * * * /bin/other\n"):
        got = rows(base, probe(base, "darwin", {}, crontab=tab))
        sched = got.get("schedule")
        check(f"macOS, crontab {tab!r}: no schedule warning, runs are manual",
              "cron" not in got and sched is not None and sched.status == doctor.OK
              and "manual" in sched.detail, sched)
    line = f"0 10 * * * {base / 'root' / 'scripts' / 'daily_pipeline.sh'}\n"
    check("macOS with an existing crontab line says so",
          rows(base, probe(base, "darwin", {}, crontab=line))["cron"].status == doctor.OK)
    check("Linux without a schedule still warns", linux["cron"].status == doctor.WARN and "schedule" not in linux)
    with env(JOBO_CHROME_BIN=None, JOBO_OPENCODE_BIN=None, JOBO_BROWSER_PROFILE=None, JOBO_DATA_REPO=None,
             JOBO_APPLY_RUNNER=None, JOBO_LLM_BACKEND="old-backend"):
        bad_backend = {c.name: c for c in doctor.run_checks(base / "root", offline=True, probe=probe(base, "darwin", {}))}
    row = bad_backend.get("triage backend")
    check("doctor names an unsupported JOBO_LLM_BACKEND (stops triage)",
          row is not None and row.status == doctor.MISSING and "not supported" in row.detail
          and "JOBO_LLM_BACKEND" in row.hint, str(row))

    print("5. ./setup.sh on macOS")
    calls: list = []
    root = base / "wizard-root"
    root.mkdir()
    for name in ("darwin", "linux"):
        p = probe(base, name, {})
        crontab_reads: list[int] = []
        p.crontab = lambda: crontab_reads.append(1) or ""
        out: list[str] = []
        wiz = wizard.Wizard(root, answers={"install_cron": True, "install_playwright_chromium": True},
                            interactive=False, skip_installs=False,
                            personal_dir=root / "personal", probe=p,
                            run=lambda argv, **kw: calls.append((name, argv)) or _Done(), out=out.append)
        with env(JOBO_CHROME_BIN=None, JOBO_OPENCODE_BIN=None):
            if name == "darwin":
                wiz.step_tools()
            wiz.step_cron()
        report = {step: (status, detail) for step, status, detail in wiz.report}
        text = "\n".join(out)
        if name == "darwin":
            check("macOS: cron is not installed even with install_cron", not crontab_reads and not calls, calls)
            check("macOS: the wizard says runs are manual", report.get("schedule", ("",))[0] == "MANUAL", report)
            check("macOS: no apt hint, no Playwright install offer", "apt " not in text and not calls, text)
            check("macOS: chromium hint is brew", "brew install --cask" in report["chromium"][1], report["chromium"])
            check("macOS: the pandoc hint is brew, and pdfinfo is not asked for",
                  "brew install pandoc" in report["pandoc"][1] and "pdfinfo" not in report)
        else:
            check("Linux: cron is still installed", [c for c in calls if c[1][0] == "crontab"] != [], calls)


class _Done:
    returncode = 0


def cookies(base: Path) -> None:
    print("7. jobo doctor: the LinkedIn cookie, wherever this Chrome keeps it")

    def store(path: Path, name: str, domain: str = ".linkedin.com") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(path)) as con, con:
            con.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, encrypted_value BLOB)")
            con.execute("INSERT INTO cookies VALUES (?, ?, ?)", (domain, name, b"opaque"))

    for where in ("Default/Cookies", "Default/Network/Cookies"):
        profile = base / where.replace("/", "-")
        store(profile / where, "li_at")
        check(f"li_at in {where}: signed in", doctor.linkedin_signed_in(profile))
    profile = base / "moved"
    store(profile / "Default/Cookies", "lang")
    store(profile / "Default/Network/Cookies", "li_at")
    check("a stale old database does not hide the new one", doctor.linkedin_signed_in(profile))
    profile = base / "signed-out"
    store(profile / "Default/Network/Cookies", "lang")
    store(profile / "Default/Cookies", "li_at", ".example.com")
    check("no LinkedIn li_at in either: not signed in", not doctor.linkedin_signed_in(profile))
    check("no profile at all: not signed in", not doctor.linkedin_signed_in(base / "nothing"))


def schedule(base: Path) -> None:
    print("6. jobo status: no missed runs on a manual-only Mac")
    cron = f"0 9 * * * {REPO}/scripts/daily_pipeline.sh\n"
    for name in ("darwin", "linux"):
        with platform(name):
            slots, source = run_status.schedule_slots(env={}, crontab_text="", root=REPO)
            if name == "darwin":
                check("macOS, no crontab line: no schedule", slots is None and source.startswith("off"), source)
            else:
                check("Linux, no crontab line: 10:00 and 22:00 as before", source == "default", source)
            check(f"{name}: a crontab line still counts",
                  run_status.schedule_slots(env={}, crontab_text=cron, root=REPO)[1] == "crontab")
            check(f"{name}: JOBO_RUN_HOURS still wins",
                  run_status.schedule_slots(env={"JOBO_RUN_HOURS": "8"}, crontab_text="")[1] == "JOBO_RUN_HOURS")

    for name, expected in (("darwin", "was a run started"), ("linux", "cron installed")):
        with patch.object(run_status, "missed_slots", lambda *a: [datetime(2026, 12, 22, 10, 0)]), platform(name):
            lines = run_status.missed_run_problems(
                [], base / "none.jsonl", datetime(2026, 12, 22, 12, 0),
                slots=([(10, 0, None)], "JOBO_RUN_HOURS"))
        check(f"{name}: a missed run asks the right question", lines and expected in lines[0], lines)

    print("7. Clearing a search box (Ctrl+A) really selects all on macOS")
    with platform("darwin"):
        down, up = form_widgets.select_all_events()
    check("macOS names the selectAll editing command", down.get("commands") == ["selectAll"] and "commands" not in up)
    with platform("linux"):
        down, up = form_widgets.select_all_events()
    check("Linux events unchanged", "commands" not in down and down["modifiers"] == 2 and up["type"] == "keyUp")


def runner(base: Path) -> None:
    print("8. The regression runner on macOS")
    ok = harness.readonly_system_command_ok
    for argv in (harness.PS_COMMAND, harness.LSOF_COMMAND):
        check(f"macOS may start exactly {argv[0]}", ok(argv[0], argv, "darwin"))
        check(f"Linux may not start {argv[0]}", not ok(argv[0], argv, "linux"))
        check(f"{argv[0]} with other arguments is refused", not ok(argv[0], [*argv, "x"], "darwin"))
        check(f"another binary posing as {argv[0]} is refused", not ok("/tmp/x", argv, "darwin"))

    root = base / "suite"
    (root / "profile").mkdir(parents=True)
    outside = Path("/private/var/jobo-test-outside") / "SingletonSocket"
    link = root / "profile" / "SingletonSocket"
    link.symlink_to(outside)

    def refused(event, args) -> bool:
        guards = harness.Guards(root.resolve(), 45998, Path("/nonexistent/launcher"))
        try:
            guards.audit(event, args)
        except harness.IsolationError:
            return True
        return False

    check("deleting a symlink that points outside the suite folder is allowed", not refused("os.remove", (str(link), -1)))
    check("deleting a file outside the suite folder is refused", refused("os.remove", (str(outside), -1)))
    check("writing through that symlink is still refused", refused("open", (str(link), "w", 0)))
    out_dir = root / "out"
    out_dir.symlink_to("/private/var/jobo-test-outside")
    check("deleting inside a linked outside folder is refused",
          refused("os.remove", (str(out_dir / "file"), -1)))

    for name in ("darwin", "linux"):
        suite = base / f"env-{name}"
        suite.mkdir()
        values = harness.environment(suite, 45997, "/x/chrome", platform=name)
        launcher = (suite / "headless-chromium").read_text()
        check(f"{name}: the runner's browser is headless", "--headless=new" in launcher)
        check(f"{name}: mock keychain only on macOS", ("--use-mock-keychain" in launcher) == (name == "darwin"))
        check(f"{name}: software rendering only on Linux", ("--disable-gpu" in launcher) == (name == "linux"))
        check(f"{name}: self-started test browsers get the launcher only on macOS",
              (values.get("JOBO_TEST_CHROMIUM") == str(suite / "headless-chromium")) == (name == "darwin"))
        check(f"{name}: suites load no .env", values.get("PYTHON_DOTENV_DISABLED") == "1")

    with patch.object(harness.shutil, "which", lambda n: None), patch.object(host, "find_chrome", lambda **k: "/x/app"):
        check("macOS runner finds the Chrome app", harness.system_chrome("darwin") == "/x/app")
        check("Linux runner still needs chromium on PATH", harness.system_chrome("linux") is None)
    with platform("linux"):
        check("Linux Playwright suites keep Playwright's browser", testbrowser.playwright_executable() is None)
    with platform("darwin"), env(JOBO_TEST_CHROMIUM=exe(base / "test-chrome")):
        check("macOS Playwright suites use the installed browser",
              testbrowser.playwright_executable() == str(base / "test-chrome"))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="jobo-macos-") as tmp:
        base = Path(tmp).resolve()
        for part in (lookup, starting, enrich, checks_and_setup, schedule, runner, cookies):
            sub = base / part.__name__
            sub.mkdir()
            part(sub)
    print(f"{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
