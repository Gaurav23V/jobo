#!/usr/bin/env python3
"""Captcha walls from the 2026-10-11 run (TODO item 15).

  * Redpine 1485: in-form canvas jigsaw "Slide to verify". The agent spent 8.6
    min and failed. module4/slider_captcha.py solves it in code (the
    solve_slider tool).
  * Kestrelway 1477 / 1505: DataDome bot wall on click.appcast.io, a click
    tracker. It cannot be solved (slider and audio both rejected, measured);
    module4/guards/captcha_guard.py stops the agent fast and sends it once
    more through the tracker / to the employer's own page.

Part 1 runs the solver against scripts/slider_captcha_probe.html (Redpine's
SliderCaptcha class, copied verbatim) in its own headless Chromium on a random
port, never 9333; the solve_slider tool is driven against the same page. Parts
2-4 are offline: the guard on the real snapshot text of 1477 and 1485, the
guard chain and the tool server's page view (a notice survives the snapshot
filter), and the tool server's solve_slider cap with the solver stubbed.
"""
from __future__ import annotations

import sys as _tb_sys, pathlib as _tb_pl
_tb_sys.path.insert(0, str(_tb_pl.Path(__file__).resolve().parent))
import testbrowser as _tb  # noqa: E402
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from module4 import agent_driver, prompts_tools, slider_captcha, tool_server  # noqa: E402
from module4 import guards  # noqa: E402
from module4.guards import captcha_guard  # noqa: E402

PROBE = Path(__file__).with_name("slider_captcha_probe.html")

results: list[bool] = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"  [{detail}]" if detail and not ok else ""), flush=True)


# --- Part 1: slider solver on the replica ------------------------------------

def test_slider(cdp: str):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        page = p.chromium.connect_over_cdp(cdp).contexts[0].pages[0]
        state = lambda: page.evaluate("() => window.__state()")  # noqa: E731

        page.goto("about:blank")
        none = slider_captcha.solve(cdp)
        check("no slider on the page: fails fast with a clear note",
              not none.ok and "no supported slide-to-verify" in none.note, none.note)

        targets = [8, 37, 90, 141, 199, 250, 275]  # left edge to right edge
        solved, times = 0, []
        for t in targets:
            page.goto(PROBE.as_uri() + f"?target={t}")
            page.wait_for_function("() => window.__cap && window.__cap.targetX === %d" % t, timeout=5000)
            t0 = time.monotonic()
            res = slider_captcha.solve(cdp)
            times.append(time.monotonic() - t0)
            s = state()
            ok = res.ok and s["solved"] and s["token"].startswith("ok-")
            solved += ok
            if not ok:
                print(f"   target {t}: {res.note} state={s}")
        check(f"jigsaw solved for every gap position ({solved}/{len(targets)})", solved == len(targets))
        check("each solve takes under 15 s", max(times) < 15, f"{max(times):.1f}s")
        check("solver never submits the form", state()["submits"] == 0)

        page.goto(PROBE.as_uri())
        page.wait_for_function("() => window.__cap && window.__cap.targetX > 0", timeout=5000)
        first = slider_captcha.solve(cdp)
        again = slider_captcha.solve(cdp)
        check("random gap (site's own seed) solved on the first drag",
              first.ok and first.attempts == 1, first.note)
        check("asking again after success: 'already verified', no new drag",
              again.ok and "already verified" in again.note and state()["fails"] == 0, again.note)
        msg = first.as_agent_message()
        check("agent message says SLIDER_SOLVED and not to touch it again",
              msg.startswith("SLIDER_SOLVED") and "Do not touch" in msg)

        # The same page through the tool the agent calls.
        page.goto(PROBE.as_uri() + "?target=141")
        page.wait_for_function("() => window.__cap && window.__cap.targetX === 141", timeout=5000)
        srv = tool_server.ToolServer({"JOBO_TOOL_JOB_ID": "1485", "JOBO_TOOL_CDP_URL": cdp})
        res = srv.call_tool("solve_slider", {})
        text = "\n".join(c.get("text", "") for c in res["content"])
        check("solve_slider tool solves the real jigsaw and answers SLIDER_SOLVED",
              not res["isError"] and text.startswith("SLIDER_SOLVED") and state()["solved"]
              and state()["submits"] == 0, text[:200] + str(state()))


# --- Part 2: guard on the real snapshots --------------------------------------

# Kestrelway 1477, 2026-10-11 (state.db message 44023), trimmed.
KESTRELWAY_WALL = {
    "success": True,
    "snapshot": (
        "- Iframe \"DataDome CAPTCHA\" [ref=e1]\n  - generic\n    - paragraph\n"
        "      - StaticText \"Verification Required\"\n"
        "          - button \"Switch to the audio verification\" [ref=e5]\n"
        "        - button \"Reload the verification\" [ref=e3]\n"
    ),
    "frame_tree": {"top": {"url": (
        "https://geo.captcha-delivery.com/captcha/?initialCid=AHrl&hash=8C14&cid=Gdq&t=fe"
        "&referer=https%3A%2F%2Fclick.appcast.io%2Ft%2FAbCdEfGh0123456789xyzQW&s=57500")}},
}
# Kestrelway 1505 (message 39033): the wall's own page, title says blocked.
KESTRELWAY_WALL_PAGE = {
    "success": True,
    "url": "https://geo.captcha-delivery.com/captcha/?initialCid=x&referer=https%3A%2F%2Fclick.appcast.io%2Ft%2FZZZZ9",
    "title": "You have been blocked | Appcast Verification",
    "snapshot": "- paragraph\n  - StaticText \"Slide right to secure your access\"\n",
}
# Redpine 1485 apply modal (2026-10-11), trimmed.
DUNLIN_FORM = {
    "success": True,
    "snapshot": (
        "- textbox \"Full name\" [required, ref=e30]\n"
        "- LabelText\n  - StaticText \"Verify you're human\"\n"
        "- generic\n  - generic [ref=e59] clickable [cursor:pointer]\n  - Canvas\n  - Canvas\n  - Canvas\n"
        "- generic\n  - image\n  - StaticText \"Slide to verify\"\n"
        "- button \"Submit application\" [ref=e37]\n"
    ),
}
KESTRELWAY_JOB_PAGE = {
    "success": True, "url": "https://careers.kestrelway.example/job/software-development-engineer-ii/x/R-000000/",
    "snapshot": "- link \"Apply Now\" [ref=e20]\n",
}
TRACKER = "https://click.appcast.io/t/ZZZZ9_exampleTrackerToken0000000000000000000000000000000000000000"


def test_guard():
    g = captcha_guard
    dump = json.dumps

    def notice(tool, data):
        """What the page observer shows the agent for this page view (None: nothing)."""
        seen = g.observe(tool, dump(data))
        return seen[1] if seen else None
    check("classify: Kestrelway 1477 iframe wall is datadome", g.classify(KESTRELWAY_WALL) == "datadome")
    check("classify: Kestrelway 1505 wall page is datadome", g.classify(KESTRELWAY_WALL_PAGE) == "datadome")
    check("classify: Redpine form is jigsaw", g.classify(DUNLIN_FORM) == "jigsaw")
    check("classify: an ordinary job page is nothing", g.classify(KESTRELWAY_JOB_PAGE) is None)
    check("wall_tracker: tracker URL recovered from the captcha iframe's referer",
          g.wall_tracker(KESTRELWAY_WALL).startswith("https://click.appcast.io/t/AbCdEfGh"))

    # The 1505 sequence: tracker, (redirect to Kestrelway), wall, ...
    g.reset_state()
    check("1st tracker visit allowed", g.check_tool_call("browser_navigate", {"url": TRACKER}) is None)
    snap = notice("browser_navigate", KESTRELWAY_WALL) or ""
    check("first wall: notice says one more visit to the tracker URL",
          snap.startswith("[jobo: this page is a DataDome") and "AbCdEfGh" in snap and "ONE thing" in snap, snap[:300])
    check("while walled: browser_vision blocked",
          (g.check_tool_call("browser_vision", {"question": "where is the slider"}) or "").startswith("BLOCKED"))
    check("while walled: synthetic mouse drag blocked",
          (g.check_tool_call("browser_cdp", {"method": "Input.dispatchMouseEvent", "params": {}}) or "").startswith("BLOCKED"))
    check("navigating to captcha-delivery.com itself is blocked",
          (g.check_tool_call("browser_navigate", {"url": KESTRELWAY_WALL_PAGE["url"]}) or "").startswith("BLOCKED"))
    check("2nd tracker visit (the one the notice asks for) allowed",
          g.check_tool_call("browser_navigate", {"url": TRACKER}) is None)
    check("clean page clears the wall flag (no notice)", notice("browser_snapshot", KESTRELWAY_JOB_PAGE) is None)
    check("after a clean page: browser_vision allowed again", g.check_tool_call("browser_vision", {"question": "x"}) is None)
    third = g.check_tool_call("browser_cdp", {"method": "Page.navigate", "params": {"url": TRACKER}}) or ""
    check("3rd tracker visit (any route) blocked, points at the employer's Apply link",
          third.startswith("BLOCKED") and "Apply" in third, third[:200])
    second = notice("browser_snapshot", KESTRELWAY_WALL) or ""
    check("second wall: notice says end NOW with captcha_failed",
          "STATUS: captcha_failed" in second and "ONE thing" not in second, second[:400])

    g.reset_state()
    direct = notice("browser_snapshot", KESTRELWAY_WALL_PAGE | {"url": "https://www.example-ats.com/apply"}) or ""
    check("wall not from a tracker: straight to captcha_failed",
          "STATUS: captcha_failed" in direct and "ONE thing" not in direct)
    jig = notice("browser_snapshot", DUNLIN_FORM) or ""
    check("jigsaw notice tells the agent to print NEED_SLIDER", "NEED_SLIDER" in jig and "Do not drag" in jig)
    check("non-navigation tools are never blocked on a clean page",
          g.check_tool_call("browser_click", {"ref": "e1"}) is None
          and g.check_tool_call("browser_cdp", {"method": "Runtime.evaluate", "params": {}}) is None)


class _FakeBrowser:
    """Just enough of cdp_browser.Browser for ToolServer.page_view."""

    def __init__(self, url, title, text):
        self.snap = tool_server.cdp_browser.Snapshot(text, {}, url, title)

    def snapshot(self, *, full=False):
        return self.snap

    def take_dialogs(self):
        return []

    def pages(self):
        return [{"id": "A", "url": self.snap.url}]


def _server(browser=None, **env):
    base = {"JOBO_TOOL_JOB_ID": "1485"}
    base.update({k: str(v) for k, v in env.items()})
    return tool_server.ToolServer(base, browser=browser)


def test_guard_chain():
    """A notice must survive the snapshot filter (it keeps only '- role' lines), and the
    guards sit in the pre-call chain."""
    guards.reset_job_state()
    padding = "".join(f"- paragraph\n  - StaticText \"Why is this step needed? reason {i} " + "x" * 60 + "\"\n"
                      for i in range(40))
    big = dict(KESTRELWAY_WALL_PAGE, snapshot=KESTRELWAY_WALL_PAGE["snapshot"] + padding)
    srv = _server(_FakeBrowser(big["url"], big["title"], big["snapshot"]))
    view = srv.page_view()
    check("long wall snapshot (filtered): DataDome notice still shown, before the page text",
          "[jobo: this page is a DataDome" in view and len(big["snapshot"]) > 1500
          and view.index("[jobo: this page is a DataDome") < view.index("form view"), view[:300])
    check("long wall snapshot: the form view was applied (prose dropped)",
          "Why is this step needed" not in view and "form view" in view, view[:300])
    check("tool server flags the wall: input tools are refused until the page changes",
          srv.captcha["active"] and srv.captcha["kind"] == "datadome")

    guards.reset_job_state()
    srv = _server(_FakeBrowser("https://careers.example.com/apply", "Apply", DUNLIN_FORM["snapshot"]))
    res = srv.call_tool("view_page", {})
    text = "\n".join(c.get("text", "") for c in res["content"])
    check("jigsaw form: the agent is told to call solve_slider (NEED_SLIDER wording is rewritten)",
          "solve_slider" in text and "NEED_SLIDER" not in text and "Do not drag" in text, text[:400])

    guards.reset_job_state()
    blocked = guards.pre_call("browser_navigate", {"url": "https://geo.captcha-delivery.com/captcha/?x=1"})
    check("guards.pre_call blocks a captcha-delivery navigate",
          isinstance(blocked, str) and blocked.startswith("BLOCKED"), str(blocked))
    ok = guards.pre_call("browser_navigate", {"url": "https://jobs.lever.co/acme/1"})
    check("guards.pre_call lets an ordinary ATS through", ok is None, str(ok))

    guards.reset_job_state()
    srv = _server(_FakeBrowser("about:blank", "", ""))
    err = srv.call_tool("open_url", {"url": "https://geo.captcha-delivery.com/captcha/?x=1"})
    text = "\n".join(c.get("text", "") for c in err["content"])
    check("open_url runs the same gate (captcha-delivery refused by the tool server)",
          err["isError"] and "captcha-delivery.com" in text, text[:200])


# --- Part 3: the solve_slider tool ---------------------------------------------


def _solve(srv):
    res = srv.call_tool("solve_slider", {})
    return res["isError"], "\n".join(c.get("text", "") for c in res["content"])


def test_solve_slider_tool():
    cap = agent_driver.MAX_SLIDER_ROUNDS
    srv = _server()
    with patch.object(agent_driver, "_resolve_slider", return_value="SLIDER_SOLVED: verified on attempt 1") as res:
        err, text = _solve(srv)
    check("solve_slider: solver called once, its result handed back to the agent",
          res.call_count == 1 and not err and text.startswith("SLIDER_SOLVED"), f"{res.call_count} {text}")
    srv = _server()
    with patch.object(agent_driver, "_resolve_slider", return_value="SLIDER_FAILED: not verified") as res:
        results = [_solve(srv) for _ in range(cap + 2)]
    check(f"slider requests capped at {cap}",
          res.call_count == cap and not any(e for e, _ in results[:cap])
          and all(e and "request limit reached" in t for e, t in results[cap:]),
          f"{res.call_count} solves {results}")
    check("system prompt teaches solve_slider and the DataDome rule",
          "solve_slider" in prompts_tools.system_prompt() and "captcha-delivery.com" in prompts_tools.system_prompt())


def test_circuit_breaker(tmp: Path):
    """2026-10-12: two unrelated jobs tripped the breaker for 'linkedin.com' (every job_url is a
    LinkedIn listing), which drops every queued job. Listing hosts must never be counted."""
    from module4 import circuit_breaker as cb
    saved = cb.STATE_PATH
    cb.STATE_PATH = tmp / "cb.json"
    try:
        for jid in (1394, 1485):
            cb.record_failure(f"https://www.linkedin.com/jobs/view/{jid}/", jid, "apply flow is broken")
        check("breaker: linkedin.com listing URLs never trip", cb.is_tripped("https://www.linkedin.com/jobs/view/9/") is None
              and not cb.STATE_PATH.exists())
        for jid in (1, 2):
            cb.record_failure("https://dead-ats.example.com/apply", jid, "403 Forbidden on every request")
        check("breaker: a real ATS host still trips after 2 jobs", cb.is_tripped("https://dead-ats.example.com/x") is not None)
    finally:
        cb.STATE_PATH = saved


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="jobo-cb-") as d:
        test_circuit_breaker(Path(d))
    test_guard()
    test_guard_chain()
    test_solve_slider_tool()
    with tempfile.TemporaryDirectory(prefix="jobo-captcha-walls-", ignore_cleanup_errors=True) as tmpd:
        profile = Path(tmpd) / "profile"
        proc = subprocess.Popen(
            [_tb.chromium_bin(), "--headless", "--no-sandbox", "--disable-dev-shm-usage",
             "--remote-debugging-port=0", "--window-size=1280,900", "--user-data-dir=" + str(profile),
             "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            portfile = profile / "DevToolsActivePort"
            for _ in range(200):
                if portfile.exists():
                    break
                time.sleep(0.05)
            cdp = "http://127.0.0.1:" + portfile.read_text().splitlines()[0]
            assert not cdp.endswith(":9333")
            test_slider(cdp)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
