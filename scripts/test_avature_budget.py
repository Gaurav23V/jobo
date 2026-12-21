#!/usr/bin/env python3
"""Avature forms that ran out of steps just before the end (Wingtip 1318, Southgate 1419).

Live failures, 2026-10-03 (steps counted from the jobo profile's state.db):
  * Southgate 1419, 80/80 steps. 26 went to finding the upload step's Continue:
    the resume input and that Continue sit in a display:none fieldset that only
    the "From Device" toggle opens, and our uploader filled the hidden input, so
    the upload "succeeded" with no Continue on screen.
  * Both jobs: a snapshot cut at 15k chars ended at the Country <select>
    (45 of 53 compact snapshots), with nothing saying the page went on.
    Password, the consent box and Continue never appeared; the agents scrolled
    and probed for them. The filter must show the whole long form (this suite
    pins the filter half; the cut itself belonged to a former browser tool).
  * Both jobs: the required consent box has an EMPTY <label for>; its question
    is the fieldset legend. NEED_FIELDS listed it as "6388 | 6388" /
    "7065 | 7065", and NEED_CLICK "I have read and agree to ..." matched nothing
    (Wingtip 1318: 4 failed NEED_CLICKs, 33 steps on the consent).

Runs against scripts/avature_register_probe.html (markup copied from both live
pages). Self-isolated: own headless Chromium on a random port, never 9333.
Nothing on the probe submits; the test also asserts no Continue was pressed.
"""
import sys as _tb_sys, pathlib as _tb_pl
_tb_sys.path.insert(0, str(_tb_pl.Path(__file__).resolve().parent))
import testbrowser as _tb  # noqa: E402
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from module4 import clicker, form_filler as ff, uploader  # noqa: E402
from module4.guards import snapshot_filter  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

PROBE = Path(__file__).with_name("avature_register_probe.html")

results: list[bool] = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"  [{detail}]" if detail and not ok else ""), flush=True)


def _register_tree() -> str:
    """Accessibility tree shaped like Southgate's Register page (19-21k chars)."""
    rows = ["- main", "  - heading \"Software Engineer I\" [level=2, ref=e1]",
            "  - textbox \"First Name\" [required, ref=e20]: Test",
            "  - combobox \"Country\" [expanded=false, ref=e24]: Select a country"]
    rows += [f"    - option \"Country number {i:03d} of the long list\" [ref=e{100 + i}]" for i in range(250)]
    rows += ["  - textbox \"City\" [required, ref=e26]",
             "  - textbox \"Password\" [required, ref=e29]",
             "  - group \"I Acknowledge\"",
             "    - link \"here\" [ref=e320]",
             "    - checkbox [checked=false, ref=e321]",
             "  - button \"Continue\" [ref=e322]",
             "  - button \"Cancel\" [ref=e323]"]
    for i in range(40):  # job-description prose the filter drops
        rows.append(f"  - paragraph\n    - StaticText \"Benefits and culture paragraph {i} " + "x" * 120 + "\"")
    return "\n".join(rows)


def test_snapshot_filter():
    sf = snapshot_filter
    full = _register_tree()
    check("fixture: the register tree is a long form (> 15k chars) with Password/consent/Continue at the end",
          len(full) > 15000 and "checkbox" in full and 'button "Continue"' in full, f"len={len(full)}")

    snap = sf.filter_snapshot(full)
    check("long form: filtered view still reaches the consent box, Password and Continue",
          "checkbox [checked=false" in snap and 'button "Continue"' in snap and 'textbox "Password"' in snap,
          snap[-400:])
    check("long form: filtered view is compact (< 4k chars)", len(snap) < 4000, str(len(snap)))
    check("long form: job-description prose is dropped", "Benefits and culture" not in snap)

    check("filtered view starts with the filter marker", snap.startswith(sf.MARKER))
    dense = "- button \"Go\" [ref=e1]\n" * 100
    check("a page of only controls keeps every control",
          sf.filter_snapshot(dense).count("ref=e1") == 100)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="jobo-avature-budget-", ignore_cleanup_errors=True) as tmpd:
        tmp = Path(tmpd)
        test_snapshot_filter()
        pdf = tmp / "resume.pdf"
        pdf.write_bytes(b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n")
        profile = tmp / "profile"
        proc = subprocess.Popen(
            [_tb.chromium_bin(), "--headless", "--no-sandbox", "--disable-dev-shm-usage",
             "--remote-debugging-port=0", "--window-size=1280,900", "--user-data-dir=" + str(profile),
             "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            portfile = profile / "DevToolsActivePort"
            for _ in range(200):
                if portfile.exists():
                    break
                time.sleep(0.05)
            cdp = "http://127.0.0.1:" + portfile.read_text().splitlines()[0]
            assert not cdp.endswith(":9333")
            with sync_playwright() as p:
                page = p.chromium.connect_over_cdp(cdp).contexts[0].pages[0]
                state = lambda: page.evaluate("() => window.__state()")
                page.goto(PROBE.as_uri())

                # 1. Upload into the collapsed "From Device" section.
                check("probe: upload section starts hidden", not state()["sectionShown"])
                res = uploader.upload_file(cdp, str(pdf), want="resume")
                s = state()
                check("upload: file attached and verified", res.ok and s["files"] == ["resume.pdf"], res.detail)
                check("upload: hidden section opened, its Continue now visible", s["sectionShown"] and
                      page.locator("#uploadFileResume").is_visible(), json.dumps(s))
                check("upload: agent is told the step's Continue is now visible",
                      "Continue" in res.detail and "now visible" in res.detail, res.detail)
                check("upload: toggle clicked once, step Continue NOT pressed",
                      s["toggleClicks"] == 1 and s["uploadContinueClicks"] == 0, json.dumps(s))
                again = uploader.upload_file(cdp, str(pdf), want="resume")
                check("upload again with section already open: no extra toggle click",
                      again.ok and state()["toggleClicks"] == 1, json.dumps(state()))

                # 2. Consent box with an empty <label for>: named by its legend.
                ls = ff.list_fields(cdp)
                ff.remember_listing(cdp, ls)
                by_id = {f.meta.split(" | ")[-1]: f for f in ls.fields}
                consent = next((f for f in ls.fields if f.kind == "checkbox" and f.required), None)
                check("list_fields: consent listed as 'I Acknowledge *', not '7065 | 7065'",
                      consent is not None and consent.label.startswith("I Acknowledge"),
                      consent.as_line() if consent else "none")
                check("list_fields: multi-box fieldset keeps each box's own label",
                      by_id.get("6383_2") is not None and by_id["6383_2"].label == "Women at Wingtip",
                      str([f.label for f in ls.fields]))
                shift = [f.label for f in ls.fields if "9000" in f.meta]
                check("list_fields: legend is NOT given to two unlabelled boxes sharing a fieldset",
                      shift and not any("Pick your shifts" in lb for lb in shift), str(shift))

                r = clicker.click(cdp, "I Acknowledge")
                s = state()
                check("NEED_CLICK 'I Acknowledge' ticks the consent box", r.ok and s["consent"], r.note)
                check("consent click pressed neither Continue", s["registerContinueClicks"] == 0
                      and s["uploadContinueClicks"] == 0, json.dumps(s))
                miss = clicker.click(cdp, "Pick your shifts")
                check("legend of a multi-box fieldset still matches nothing (no guess)", not miss.ok, miss.note)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    passed = sum(results)
    print(f"\n{passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
