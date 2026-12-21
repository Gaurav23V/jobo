#!/usr/bin/env python3
"""Oracle Recruiting CX dropdowns, made-up postal codes, and the field-set cap (GHO-101).

Larkspur 3015 (Oracle Recruiting CX, 2026-10-30) ran out of steps one page
before Submit:
  * Every Oracle dropdown (Pin Code, State, Degree) came back "the dropdown
    produced no options". Oracle's cx-select renders its options as
    role=gridcell rows in a role=grid list portalled to <body>, linked only by
    the input's aria-controls; the setter only looked for role=option.
  * The agent asked to set the required Pin Code to a city's generic PIN, then
    part of it, then the city name. The candidate facts hold no PIN code.
  * Sixteen yes/no answers, each set first time, one per turn, used up the
    25-request cap, and the rest of the page was done by hand.

[1] form_filler against scripts/oracle_cx_select_probe.html (a copy of the
    cx-select shape from Oracle's own bundle), in a self-launched headless
    Chromium on a random port; never the production browser or a real site.
    Every check reads the page's own committed state.
[2] _resolve_field refuses a postal code / street number the facts lack.
[3] the guard chain (guards.pre_call) refuses the same value typed directly.
[4] the tool server's set_field: new fields set first time are not charged to
    the cap; repeats and failures still are.
"""
import sys as _tb_sys, pathlib as _tb_pl
_tb_sys.path.insert(0, str(_tb_pl.Path(__file__).resolve().parent))
import testbrowser as _tb  # noqa: E402
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from module4 import agent_driver, guards, tool_server  # noqa: E402
from module4 import form_filler as f  # noqa: E402
from module4.guards import fact_guard  # noqa: E402
from policy import made_up_values, personal  # noqa: E402

PROBE = Path(__file__).with_name("oracle_cx_select_probe.html")
RESULTS: list[bool] = []


def check(name, ok, detail=""):
    RESULTS.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f" {detail}" if detail and not ok else ""), flush=True)


def browser_checks():
    print("\n[1] Oracle cx-select dropdowns take a value")
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory(prefix="jobo-oracle-cx-", ignore_cleanup_errors=True) as profile:
        proc = subprocess.Popen(
            [_tb.chromium_bin(), "--headless", "--no-sandbox", "--disable-dev-shm-usage",
             "--remote-debugging-port=0", "--window-size=1280,900", "--user-data-dir=" + profile, "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            portfile = Path(profile) / "DevToolsActivePort"
            for _ in range(200):
                if portfile.exists():
                    break
                time.sleep(0.05)
            cdp = "http://127.0.0.1:" + portfile.read_text().splitlines()[0]
            assert not cdp.endswith(":9333")
            with sync_playwright() as p:
                page = p.chromium.connect_over_cdp(cdp).contexts[0].pages[0]
                page.set_viewport_size({"width": 1280, "height": 900})
                page.goto(PROBE.as_uri())
                page.wait_for_timeout(200)
                committed = lambda: page.evaluate("() => ({...window.committed})")
                shown = lambda id_: page.evaluate("(i) => document.getElementById(i).value", id_)
                open_lists = lambda: page.evaluate("() => document.querySelectorAll('.cx-select__options').length")

                ls = f.list_fields(cdp)
                f.remember_listing(cdp, ls)
                idx = {x.label.split(" *")[0].strip(): x.index for x in ls.fields}
                check("the listing names Pin Code, State and Degree as comboboxes",
                      all(k in idx for k in ("Pin Code", "State", "Degree"))
                      and all("combobox" in x.as_line() for x in ls.fields if x.index in
                              (idx.get("Pin Code"), idx.get("State"), idx.get("Degree"))),
                      str([x.as_line() for x in ls.fields]))

                def put(label, value):
                    return f.set_field(cdp, "#" + str(idx[label]), value, index=idx[label])

                r = put("Degree", "Bachelor of Technology - BTech")
                check("Degree: an exact option is picked from the gridcell list",
                      r.ok and committed().get("degree") == "Bachelor of Technology - BTech",
                      f"{r.note} {committed()}")
                check("Degree: the input shows the committed value and the list is closed",
                      shown("degree") == "Bachelor of Technology - BTech" and open_lists() == 0,
                      f"{shown('degree')!r} lists={open_lists()}")

                r = put("Degree", "Bachelor of Science")
                check("Degree: a true shorter name picks its option (Bachelor of Science - BS)",
                      r.ok and committed().get("degree") == "Bachelor of Science - BS", f"{r.note} {committed()}")

                r = put("State", "Lakeshore")
                check("State: a remote list that loads first still gets its pick",
                      r.ok and committed().get("state") == "Lakeshore", f"{r.note} {committed()}")

                before = committed().get("state")
                r = put("State", "Lakeshore State")
                check("State: a value only an unrelated grid shows is not picked from it",
                      not r.ok and committed().get("state") == before and shown("state") == before,
                      f"ok={r.ok} {committed()} shown={shown('state')!r}")
                check("State: the failed search leaves no list open", open_lists() == 0, str(open_lists()))

                r = put("Pin Code", "10002")
                check("Pin Code: a value the site lists is picked (the setter works there too)",
                      r.ok and committed().get("pin") == "10002", f"{r.note} {committed()}")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


FACTS = ("Candidate facts:\n- Location: Springfield, USA (current).\n"
         "- Experience since 2023 at Example Corp.\n")


def resolve_checks():
    print("\n[2] NEED_FIELD refuses a postal code or street number the facts do not give")
    calls = []
    saved = (f.set_field, f.listed_field, personal.candidate_facts, personal.candidate)
    labels = {19: ("combobox", "Pin Code *"), 15: ("text", "Address Line 1"), 18: ("text", "City or Town")}
    f.listed_field = lambda cdp_url, index: labels.get(index)
    f.set_field = lambda *a, **k: calls.append(a) or f.SetFieldResult(ok=True, field_name="x", value=a[2],
                                                                    matched="m", strategy="s")
    facts = {"text": FACTS}
    personal.candidate_facts = lambda: facts["text"]
    personal.candidate = lambda: {"location": "Springfield, USA"}
    try:
        def run(line, fails=None):
            fails = {} if fails is None else fails
            return agent_driver._resolve_field(line, cdp_url="http://127.0.0.1:1", job_id=3015, failures=fails), fails

        for value in ("10001", "100", "Springfield"):
            calls.clear()
            msg, fails = run(f"NEED_FIELD: #19 = {value}")
            check(f"Pin Code = {value!r} is refused before anything is typed",
                  msg.startswith("FIELD_SET_REFUSED") and not calls and fails.get("#19") == 1, msg[:160])
        check("the refusal says to leave it empty and when to stop stuck",
              "Leave this field empty" in msg and "STATUS: stuck" in msg and "Pin Code" in msg, msg)

        calls.clear()
        msg, _ = run("NEED_FIELD: #15 = 12 Main Street")
        check("Address Line 1 with a made-up house number is refused", msg.startswith("FIELD_SET_REFUSED") and not calls, msg[:120])
        calls.clear()
        msg, _ = run("NEED_FIELD: #15 = Springfield")
        check("Address Line 1 = the facts' city still goes through", msg.startswith("FIELD_SET:") and calls, msg[:120])
        calls.clear()
        msg, _ = run("NEED_FIELD: #18 = Springfield")
        check("a city field is untouched by the rule", msg.startswith("FIELD_SET:") and calls, msg[:120])
        calls.clear()
        msg, _ = run('NEED_FIELD: #19 = ""')
        check("clearing the Pin Code is not refused", not msg.startswith("FIELD_SET_REFUSED"), msg[:120])

        facts["text"] = FACTS + "- PIN code: 10001\n"
        calls.clear()
        msg, _ = run("NEED_FIELD: #19 = 10001")
        check("once the facts give a PIN code, exactly that one goes through", msg.startswith("FIELD_SET:") and calls, msg[:120])
        calls.clear()
        msg, _ = run("NEED_FIELD: #19 = 10002")
        check("a different PIN code is still refused", msg.startswith("FIELD_SET_REFUSED") and not calls, msg[:120])
        facts["text"] = FACTS

        calls.clear()
        msg, _ = run("NEED_FIELD: Zip Code = 62704")
        check("a prose hint naming a ZIP field is checked too", msg.startswith("FIELD_SET_REFUSED") and not calls, msg[:120])
    finally:
        f.set_field, f.listed_field, personal.candidate_facts, personal.candidate = saved

    for label, value, kind in (("Enter the PIN we sent you", "483920", ""), ("Postal Address", "Springfield, USA", ""),
                               ("Email Address", "a1@example.com", ""), ("Zip/Postal Code", "62704", "postal"),
                               ("Pincode", "Springfield", "postal")):
        got = made_up_values.refusal(label, value, FACTS)
        check(f"rule: {label!r} = {value!r} -> {kind or 'allowed'}", got == kind, repr(got))


def guard_checks():
    print("\n[3] browser_type is held to the same rule (guard chain)")
    saved_facts = fact_guard.facts_text
    fact_guard.facts_text = lambda: FACTS
    guards.reset_job_state()
    names = {"e50": "combobox Pin Code", "e44": "textbox Address Line 1", "e47": "textbox City or Town"}
    ref_name = lambda ref: names.get(str(ref or "").lstrip("@"), "")
    try:
        blocked = fact_guard.check_tool_call("browser_type", {"ref": "e50", "text": "10001"}, ref_name)
        check("typing a made-up PIN into the Pin Code box is blocked",
              bool(blocked) and blocked.startswith("BLOCKED by jobo") and "Pin Code" in blocked, str(blocked))
        check("a made-up house number in Address Line 1 is blocked",
              bool(fact_guard.check_tool_call("browser_type", {"ref": "@e44", "text": "12 Main Street"}, ref_name)))
        check("the facts' city in City or Town goes through",
              fact_guard.check_tool_call("browser_type", {"ref": "e47", "text": "Springfield"}, ref_name) is None)
        check("an unknown ref goes through (fails open)",
              fact_guard.check_tool_call("browser_type", {"ref": "e99", "text": "10001"}, ref_name) is None)
        check("other tools are not touched", fact_guard.check_tool_call("browser_click", {"ref": "e50"}, ref_name) is None)

        # The chain the tool server runs (account_guard skipped for a direct type, as in ToolServer._gate).
        msg = guards.pre_call("browser_type", {"ref": "e50", "text": "10001"}, ref_name, include_account=False)
        check("the fact guard is in the pre-call chain: a made-up PIN typed through it is blocked",
              bool(msg) and msg.startswith("BLOCKED by jobo") and "Pin Code" in msg, str(msg))
        check("the chain lets the facts' city through",
              guards.pre_call("browser_type", {"ref": "e47", "text": "Springfield"}, ref_name,
                              include_account=False) is None)
        guards.reset_job_state()
        srv = tool_server.ToolServer({"JOBO_TOOL_JOB_ID": "3015"})
        tool_server.account_guard._REF_NAMES.update(names)  # the labels of the latest page view
        check("ToolServer._gate (what type_text runs) blocks the made-up PIN too",
              (srv._gate("browser_type", {"ref": "e50", "text": "10001"}) or "").startswith("BLOCKED by jobo"))
    finally:
        fact_guard.facts_text = saved_facts
        guards.reset_job_state()


def _set_field_server(resolve):
    """A tool server whose set_field runs the scripted resolver in place of form_filler."""
    guards.reset_job_state()
    srv = tool_server.ToolServer({"JOBO_TOOL_JOB_ID": "3015"})
    patches = [patch.object(f, "listed_field", return_value=None),
               patch.object(srv, "_live_control", return_value=None),
               patch.object(agent_driver, "_resolve_field",
                            side_effect=lambda line, *, cdp_url, job_id, failures: resolve(line.strip()))]
    for p in patches:
        p.start()
    return srv, patches


def _set(srv, number, value):
    res = srv.call_tool("set_field", {"number": number, "value": value})
    return res["isError"], "\n".join(c.get("text", "") for c in res["content"])


def _run_sets(numbers_values, resolve):
    """Call set_field once per (number, value); return (calls that reached the resolver, replies)."""
    seen = []
    srv, patches = _set_field_server(lambda line: seen.append(line) or resolve(line))
    try:
        replies = [_set(srv, n, v) for n, v in numbers_values]
    finally:
        for p in patches:
            p.stop()
    return seen, replies


def driver_checks():
    print("\n[4] a long run of first-time sets does not burn the field-set cap")
    cap = agent_driver.MAX_FIELD_ROUNDS
    radio = lambda line: f"FIELD_SET: Q{line.split('#')[1].split(' ')[0]} | Yes = 'true' (via trusted-radio)"
    limit = lambda replies: [t for e, t in replies if e and "request limit reached" in t]
    n = cap + 15
    seen, replies = _run_sets([(i, "Yes") for i in range(1, n + 1)], radio)
    check(f"{n} different fields, one per call, all run", len(seen) == n, str(len(seen)))
    check("no request-limit reply on the way", not limit(replies))

    seen, replies = _run_sets([(7, "Yes")] * (cap + 10), lambda line: "FIELD_SET: Q7 | Yes = 'true' (via trusted-radio)")
    check(f"re-setting one field is still capped at {cap} charged requests", len(seen) == cap + 1, str(len(seen)))
    check("the request-limit reply is given once the cap is reached", len(limit(replies)) == 9, str(len(limit(replies))))

    seen, replies = _run_sets([(i, "x") for i in range(1, cap + 10)],
                              lambda line: "FIELD_SET_FAILED: the dropdown produced no options")
    check(f"failed sets are still capped at {cap}", len(seen) == cap, str(len(seen)))

    refunds = agent_driver.MAX_NEW_FIELD_REFUNDS
    seen, replies = _run_sets([(i, "No") for i in range(1, refunds + cap + 20)], radio)
    check("the refund is bounded: a runaway still stops",
          len(seen) == refunds + cap and len(limit(replies)) == 19, f"{len(seen)} {len(limit(replies))}")

    footer = f.ListFieldsResult(ok=True, fields=[f.FieldInfo(index=1, label="Yes", kind="radio")]).as_agent_message()
    check("the field listing asks for every answer in ONE reply", "ONE reply" in footer, footer[-200:])


def main() -> int:
    browser_checks()
    resolve_checks()
    guard_checks()
    driver_checks()
    passed = sum(RESULTS)
    print(f"\n{passed}/{len(RESULTS)} passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
