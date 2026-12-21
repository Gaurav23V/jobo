#!/usr/bin/env python3
"""Long forms: list past the 60-control cap, and budget for the length (GHO-107).

Live failures (run 2026-10-30 22:00): both jobs printed NEED_FIELDS, got
"60 field(s)" back and ran out of steps mid-form with no NEED_FIELD set at all.
The 60 was the listing cap, not the form:
  * Liberty 3048 (Paylocity, retry) had 91 controls: three work history blocks
    filled the list, so the agent typed the rest by hand and ran out at 50/50
    (the retry budget) on step 2 of 4.
  * Consolidated 2802 (LinkedIn Easy Apply) had 209: the list was 60
    nationality checkboxes named "_r_g1_".."_r_jh_" (the option text sits in a
    sibling div), and the CTC / notice / right-to-work questions after them
    were never listed. It spent 30 console calls finding "Indian" and ran out
    at 80/80.

Covers:
  * in the page: `list_fields(start=61)` lists the next page with the same
    numbers, the first page says how to get it, and a number from either page
    sets the right control (page-1 numbers still checked after page 2 is read)
  * a checkbox whose option text sits in a sibling wrapper lists by that text,
    and can be ticked by number
  * in the tool server: `list_fields(start=61)` asks for that page; a listing
    of 40+ controls adds LONG_FORM_STEPS once (state extra_steps, which the
    OpenCode driver adds to its budget), lifts a retry to the first-try budget
    first, extends the time (extra_sec), and tells the agent to set fields by
    number

Self-isolated: own headless Chromium on a random port, never 9333. The tool
server part is offline (no browser, no model calls).
"""
import sys as _tb_sys, pathlib as _tb_pl
_tb_sys.path.insert(0, str(_tb_pl.Path(__file__).resolve().parent))
import testbrowser as _tb  # noqa: E402
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("JOBO_PERSONAL_DIR", str(Path(__file__).resolve().parents[1] / "personal.example"))
from module4 import agent_driver, form_filler as f, opencode_driver, runner, tool_server  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402


def history_block(n: int) -> str:
    # Paylocity's work history entry: 15 controls each.
    return "".join([
        f'<div class=wh><label for="co{n}">Company Name (required)</label><input id="co{n}" required>',
        f'<label for="po{n}">Position (required)</label><input id="po{n}" required>',
        f'<label for="cw{n}">Company Website</label><input id="cw{n}">',
        f'<label for="cp{n}">Company Phone Number</label><input id="cp{n}">',
        f'<label for="re{n}">Responsibilities (required)</label><input id="re{n}" required>',
        f'<label for="ct{n}">Country</label><select id="ct{n}"><option value=""></option>'
        '<option>India</option><option>United States</option></select>',
        f'<label for="a1{n}">Address Line 1</label><input id="a1{n}">',
        f'<label for="a2{n}">Address Line 2(optional)</label><input id="a2{n}">',
        f'<label for="lo{n}">Locality</label><input id="lo{n}">',
        f'<label for="ad{n}">Administrative Area</label><input id="ad{n}">',
        f'<label for="pc{n}">Postal Code</label><input id="pc{n}">',
        f'<label for="sd{n}">Start date</label><input id="sd{n}" placeholder="MM/YYYY">',
        f'<label for="ed{n}">End date</label><input id="ed{n}" placeholder="MM/YYYY">',
        f'<label for="rl{n}">Reason for Leaving (required)</label><input id="rl{n}" required>',
        f'<label><input type=checkbox id="cur{n}"> Currently Working Here</label></div>',
    ])


# 16 personal controls + 5 history blocks (75) = 91, as on 3048.
PAYLOCITY = ("<!doctype html><html><body><form>"
             + "".join(f'<label for="p{i}">Personal {i}</label><input id="p{i}">' for i in range(1, 15))
             + '<label for="docker">Docker</label><input id="docker">'
             + '<label for="cover">Cover letter</label><input id="cover" type=file>'
             + "".join(history_block(n) for n in range(1, 6))
             + "</form></body></html>")

NATIONALITIES = ["Afghan", "Albanian", "Algerian"] + [f"Nation{i:03d}" for i in range(1, 75)] + ["Indian"] \
    + [f"Nation{i:03d}" for i in range(75, 190)]
# LinkedIn's checkbox list: no <label for>, no aria name; text in a sibling div.
LINKEDIN = ("<!doctype html><html><body><div role=dialog><form><fieldset><legend>Nationality</legend>"
            + "".join(f'<div class=opt><div><input type=checkbox id="_r_{i}_"></div>'
                      f'<div><p>{n}</p></div></div>' for i, n in enumerate(NATIONALITIES))
            + "</fieldset>"
            + '<input id="ctc" type=text required aria-label="Please advise your current fixed CTC">'
            + '<input id="ectc" type=text required aria-label="Please advise on your expected fixed CTC">'
            + '<select id="np" aria-label="Notice period"><option value=""></option>'
            '<option>Immediate</option><option>30 days</option></select>'
            + "</form></div></body></html>")

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"  [{detail}]" if detail and not ok else ""), flush=True)


def browser_part() -> None:
    with tempfile.TemporaryDirectory(prefix="jobo-gho107-", ignore_cleanup_errors=True) as profile:
        proc = subprocess.Popen(
            [_tb.chromium_bin(), "--headless", "--no-sandbox", "--disable-dev-shm-usage",
             "--remote-debugging-port=0", "--window-size=1280,900", "--user-data-dir=" + profile,
             "about:blank"],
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
                val = lambda id_: page.evaluate("(i)=>document.getElementById(i).value", id_)
                put = lambda i, v: f.set_field(cdp, f"#{i}", v, index=i)

                print("\n[1] Liberty 3048's Paylocity shape: 91 controls")
                html = Path(profile) / "paylocity.html"
                html.write_text(PAYLOCITY)
                page.goto(html.as_uri())
                one = f.list_fields(cdp)
                f.remember_listing(cdp, one)
                msg = one.as_agent_message()
                check("page 1 lists #1-#60 and knows the total",
                      [x.index for x in one.fields] == list(range(1, 61)) and one.total == 91,
                      f"{len(one.fields)} {one.total}")
                check("page 1 tells the agent how to get the rest",
                      "first 60 of 91 controls" in msg and "NEED_FIELDS #61" in msg, msg[-400:])
                check("...and not to click Continue before it has",
                      "click Continue / Next." not in msg, msg[-400:])
                two = f.list_fields(cdp, start=61)
                f.remember_listing(cdp, two)
                msg2 = two.as_agent_message()
                check("page 2 lists #61-#91 under the same numbers",
                      [x.index for x in two.fields] == list(range(61, 92)), str([x.index for x in two.fields][:3]))
                check("page 2 has the last block's Reason for Leaving",
                      any(x.label.startswith("Reason for Leaving") and x.index == 90 for x in two.fields),
                      str([(x.index, x.label) for x in two.fields][-3:]))
                check("the last page offers no further page", "NEED_FIELDS #" not in msg2, msg2[-300:])
                r = put(90, "Contract ended")
                check("#90 from page 2 sets the 5th block's Reason for Leaving",
                      r.ok and val("rl5") == "Contract ended", r.note)
                r = put(17, "Example Co")
                check("#17 from page 1 still sets after page 2 was listed",
                      r.ok and val("co1") == "Example Co", r.note)
                again = f.list_fields(cdp)
                f.remember_listing(cdp, again)
                check("a fresh listing from #1 forgets page 2's numbers",
                      f.listed_field(cdp, 90) is None and f.listed_field(cdp, 17) is not None)

                print("\n[2] Consolidated 2802's LinkedIn shape: 192 checkboxes, then the questions")
                html = Path(profile) / "linkedin.html"
                html.write_text(LINKEDIN)
                page.goto(html.as_uri())
                one = f.list_fields(cdp)
                f.remember_listing(cdp, one)
                check("checkboxes list by their option text, not their id",
                      one.fields[0].label == "Afghan" and not any(x.label.startswith("_r_") for x in one.fields),
                      str([x.label for x in one.fields[:3]]))
                total = len(NATIONALITIES) + 3
                pages, start = [], 1
                while start <= total:
                    ls = f.list_fields(cdp, start=start)
                    f.remember_listing(cdp, ls)
                    pages.append(ls)
                    start = ls.fields[-1].index + 1
                listed = {x.label: x.index for ls in pages for x in ls.fields}
                check("every control is reachable by paging", len(listed) == total and len(pages) == 4,
                      f"{len(listed)} of {total} in {len(pages)} pages")
                check("the CTC question past the nationalities is listed",
                      listed.get("Please advise your current fixed CTC") == total - 2, str(listed.get(
                          "Please advise your current fixed CTC")))
                r = put(listed["Please advise your current fixed CTC"], "7 LPA")
                check("...and set by its number", r.ok and val("ctc") == "7 LPA", r.note)
                r = put(listed["Indian"], "true")
                check("the 'Indian' box is ticked by number",
                      r.ok and page.evaluate("()=>document.getElementById('_r_77_').checked"), r.note)
        finally:
            proc.kill()
            proc.wait()


TMP = Path(tempfile.mkdtemp(prefix="jobo_long_form_"))


def long_form_run(listings, *, is_retry=False, budget_boost=False):
    """One list_fields call per scripted listing on a tool server (the listing itself
    stubbed). Returns (replies, list_starts, states after each call, total budget after
    each call = what the driver allows: step_budget + extra_steps)."""
    list_starts, replies, states = [], [], []
    lists = iter(listings)

    def fake_list(*, cdp_url, job_id, start=1):
        list_starts.append(start)
        return next(lists)

    server = tool_server.ToolServer({
        "JOBO_TOOL_JOB_ID": "3048", "JOBO_TOOL_CDP_URL": "http://127.0.0.1:1",
        "JOBO_TOOL_RESULT": str(TMP / "result.json"), "JOBO_TOOL_STATE": str(TMP / "state.json")})
    base = agent_driver.step_budget(is_retry=is_retry, budget_boost=budget_boost)
    timeout = (agent_driver.AGENT_TIMEOUT_ESCALATED_SEC if budget_boost
               else agent_driver.AGENT_TIMEOUT_RETRY_SEC if is_retry else agent_driver.AGENT_TIMEOUT_FIRST_SEC)
    lift = opencode_driver.long_form_lift(is_retry=is_retry, budget_boost=budget_boost, timeout_sec=timeout)
    with patch.object(agent_driver, "_resolve_fields_listing", side_effect=fake_list), \
            patch.object(agent_driver, "_seen_workday", return_value=False):
        for i in range(len(listings)):
            # the second listing of a long form is the next page: `list_fields(start=61)`
            res = server.call_tool("list_fields", {"start": 61} if i == 1 else {})
            replies.append("\n".join(c.get("text", "") for c in res["content"]))
            state = server.snapshot_state()
            steps, secs = opencode_driver.allowance(state, lift)  # what the driver reads from the state
            states.append(dict(state, total=base + steps, total_sec=timeout + secs))
    return replies, list_starts, states, base


PAGE1 = "FIELDS_LISTED: 60 control(s) on the active page:\n ...\nOnly the first 60 of 91 controls are listed."
PAGE2 = "FIELDS_LISTED: 31 control(s) on the active page:\n ...\nThis list shows #61-#91 of 91 controls."
SHORT = "FIELDS_LISTED: 12 control(s) on the active page:\n ..."


def driver_part() -> None:
    first = agent_driver.AGENT_STEPS_FIRST
    retry = agent_driver.AGENT_STEPS_RETRY
    extra = agent_driver.LONG_FORM_STEPS

    print("\n[3] Liberty 3048's retry: a 91-control listing lifts the retry budget, once")
    replies, starts, states, base = long_form_run([PAGE1, PAGE2], is_retry=True)
    budget = first + extra
    check("the retry starts on the retry budget", base == retry, str(base))
    check("`list_fields(start=61)` asks for the page from #61", starts == [1, 61], str(starts))
    check("the long listing adds LONG_FORM_STEPS", states[0]["extra_steps"] == extra, str(states[0]))
    check("after the long listing the budget is first-try + LONG_FORM_STEPS",
          states[0]["total"] == budget, f"{states[0]['total']} != {budget}")
    check("the agent is told the allowance and to set by number",
          f"{extra} model steps were added" in replies[0] and "91 controls" in replies[0]
          and "text boxes too" in replies[0] and "ONE turn" in replies[0], replies[0][-300:])
    check("the listing itself is kept in the reply", replies[0].startswith(PAGE1), replies[0][:100])
    check("granted once: the second page adds nothing",
          sum("controls, so" in r for r in replies) == 1 and states[1]["extra_steps"] == extra
          and states[1]["extra_sec"] == agent_driver.LONG_FORM_SEC
          and states[1]["total"] == states[0]["total"], str(states[1]))
    check("the retry's time grows past the 8-minute retry cap, to first-try time + the long-form allowance",
          states[0]["extra_sec"] == agent_driver.LONG_FORM_SEC
          and states[0]["total_sec"] == agent_driver.AGENT_TIMEOUT_FIRST_SEC + agent_driver.LONG_FORM_SEC,
          str(states[0]["total_sec"]))

    print("\n[4] Consolidated 2802's first try: +LONG_FORM_STEPS, no lift")
    replies, _, states, _ = long_form_run(["FIELDS_LISTED: 60 control(s)\nOnly the first 60 of 209 controls are listed."])
    check("first try goes to first-try + LONG_FORM_STEPS", states[0]["total"] == first + extra, str(states[0]["total"]))
    check("...with the form's size in the note", "209 controls" in replies[0], replies[0][-200:])

    print("\n[5] a short form gets nothing; a long one still has a hard cap")
    replies, _, states, _ = long_form_run([SHORT])
    check("12 controls: no allowance", states[0]["total"] == first and states[0]["extra_sec"] == 0
          and "controls, so" not in replies[0], str(states[0]))
    _, _, states, _ = long_form_run([PAGE1])
    detail = opencode_driver._budget_detail(first, states[0])
    check("out of the long-form budget: base number kept, allowance named",
          f"({first} model steps)" in detail and f"plus {extra} granted for" in detail
          and "long form" in detail, detail)
    check("runner reads it as budget exhaustion (the next retry escalates)",
          runner._is_budget_exhaustion(f"stuck:{detail}"))
    esc = agent_driver.AGENT_STEPS_ESCALATED
    _, _, states, _ = long_form_run([PAGE1], is_retry=True, budget_boost=True)
    check("an escalated retry is not lowered: escalated + LONG_FORM_STEPS",
          states[0]["total"] == esc + extra, str(states[0]["total"]))
    check("listing totals parse", agent_driver._listed_total(PAGE1) == 91
          and agent_driver._listed_total(SHORT) == 12 and agent_driver._listed_total("UPLOAD_DONE") == 0)


def main() -> int:
    try:
        browser_part()
        driver_part()
    finally:
        agent_driver._JOB = agent_driver._JobContext()
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{sum(RESULTS)}/{len(RESULTS)} passed")
    return 0 if all(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
