#!/usr/bin/env python
"""LinkedIn work-mode label: read, store, reject On-site/Hybrid in code, Remote as fact.

Covers:
  [1] the shared extractor JS on fixture pages in a real headless browser:
      the job's own top-card label wins, similar-jobs lists are ignored, an
      unreadable / signed-out page has no label; the JS scopes to the top card
  [2] enrich stores the label in metadata_json under linkedin_work_mode (and
      keeps JSON-LD's remote_hybrid_onsite separate); no label -> no key;
      Remote is a stated fact in the fit bundle
  [3] prefilter drops only On-site/Hybrid (reason not_remote); Remote and
      no-label rows are kept
  [4] triage rejects stored On-site/Hybrid with zero model calls (phase 1 and
      phase 2, and --force --job-id); Remote / no-label proceed
  [5] linkedin_router.resolve returns NOT_REMOTE for On-site/Hybrid without
      clicking Apply, unchanged EASY_APPLY/EXTERNAL/UNKNOWN otherwise, and
      carries the label on every route; the runner records the rejection with
      no agent and no attempt (routed worker and single-worker path)
  [6] the backfill script: label stored, On-site/Hybrid rejected, closed ->
      mark_closed, applied rows untouched, Remote/no-label unaffected

No network: local HTML files and a local HTTP server only. The browser is the
suite's own headless Chromium (never CDP 9333, never ~/jobo-linkedin-profile).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

os.environ["JOBO_APPLY_DELAY_SEC"] = "0"
os.environ["JOBO_APPLY_JITTER_SEC"] = "0"
os.environ["JOBO_LINKEDIN_SESSION_CHECK"] = "1"
os.environ["JOBO_FRAME_KEEPER"] = "0"
os.environ["JOBO_ROUTE_MIN_INTERVAL_SEC"] = "0"

import bw_test_support  # noqa: E402,F401  (stub bw only; never the real vault)
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from db.models import Base, JobModel  # noqa: E402
from module2 import jsonld, linkedin_fetch  # noqa: E402
from module2 import runner as m2runner  # noqa: E402
from module3 import job_bundle, llm  # noqa: E402
from module3 import runner as m3runner  # noqa: E402
from module3.prefilter import run_prefilter  # noqa: E402
from module3.schema import FitDecisionOutput  # noqa: E402
from module4 import (  # noqa: E402
    agent_driver,
    linkedin_router,
    linkedin_session,
    preflight,
    runner as m4runner,
    submission_audit,
    upload_names,
)
from module4.outcome_taxonomy import classify_outcome  # noqa: E402
from policy import job_filters, work_mode  # noqa: E402
from scripts import backfill_linkedin_work_mode as backfill  # noqa: E402
from scripts import testbrowser  # noqa: E402

PASS = 0
FAIL = 0
TMP = Path(tempfile.mkdtemp(prefix="jobo-work-mode-"))


def check(label: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


# ---------------------------------------------------------------------------
# Fixture pages
# ---------------------------------------------------------------------------

def top_card(label: str = "", title: str = "Software Engineer", extra: str = "") -> str:
    span = (
        f'<span class="job-details-jobs-unified-top-card__workplace-type">{label}</span>'
        if label else ""
    )
    return (
        '<div class="job-details-jobs-unified-top-card__container">'
        '<div class="job-details-jobs-unified-top-card__content">'
        f'<h1 class="job-details-jobs-unified-top-card__job-title">{title}</h1>'
        f"{span}{extra}</div></div>"
    )


def page(body: str, title: str = "Software Engineer") -> str:
    return (
        f"<html><head><title>{title}</title></head><body><main>{body}</main></body></html>"
    )


SIMILAR_SECTION = (
    '<section class="similar-jobs"><h2>Similar jobs</h2>'
    "<ul><li>On-site</li><li>Hybrid</li><li>Remote</li></ul></section>"
)


def write_page(name: str, body: str) -> Path:
    path = TMP / name
    path.write_text(page(body), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Headless browser (own Chromium, mock keychain, never production)
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def headless_browser():
    profile = TMP / "browser-profile"
    proc = subprocess.Popen(
        [testbrowser.chromium_bin(), "--headless=new", "--use-mock-keychain",
         "--no-first-run", "--no-default-browser-check", "--remote-debugging-port=0",
         f"--user-data-dir={profile}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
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


def js_value(cdp_page, expression: str):
    res = cdp_page.call("Runtime.evaluate", {"expression": expression, "returnByValue": True})
    if res.get("exceptionDetails"):
        return None
    return (res.get("result") or {}).get("value")


def open_file(cdp_page, path: Path) -> None:
    uri = path.resolve().as_uri()
    cdp_page.call("Page.enable")
    cdp_page.call("Page.navigate", {"url": uri})
    end = time.monotonic() + 15
    while time.monotonic() < end:
        time.sleep(0.1)
        if js_value(cdp_page, "location.href") == uri and js_value(cdp_page, "document.readyState") == "complete":
            return


# ---------------------------------------------------------------------------
# [1] extractor
# ---------------------------------------------------------------------------

def test_extractor(cdp_url: str) -> None:
    print("\n[1] work-mode extractor (shared JS, real headless browser)")
    js = work_mode.WORK_MODE_JS
    for needle in ("job-details-jobs-unified-top-card", "main h1", "aside",
                   "similar|related|recommend"):
        check(f"JS scopes to the top card and excludes similar sections ({needle})", needle in js)

    fixtures = {
        "top_remote_similar_onsite": page(
            top_card("Remote") + SIMILAR_SECTION),
        "top_onsite_similar_remote": page(
            top_card("On-site") + SIMILAR_SECTION),
        "top_hybrid": page(top_card("Hybrid")),
        "only_similar_has_label": page(
            top_card("") + SIMILAR_SECTION),
        "aside_label": page(
            top_card("On-site") + '<aside class="right-rail"><span>Remote</span></aside>'),
        "heading_similar_no_class": page(
            top_card("")
            + '<div class="right-rail"><h2>Similar jobs</h2><ul><li>Remote</li></ul></div>'),
        "signed_out_no_label": page(
            '<div class="guest"><h1>Software Engineer</h1><span>Sign in to view</span></div>'
            '<div class="similar-jobs"><ul><li>Remote</li></ul></div>'),
        "no_title_area": page('<div class="wall"><span>Sign in</span><span>Remote</span></div>'),
    }
    paths = {name: write_page(f"{name}.html", body) for name, body in fixtures.items()}

    page_ws = None
    try:
        pages = linkedin_router._pages(cdp_url)
        page_ws = linkedin_router._Page(pages[0]["webSocketDebuggerUrl"])
        for name, path in paths.items():
            open_file(page_ws, path)
            got = js_value(page_ws, js)
            check(f"extractor sees the JS", isinstance(got, str), repr(got))
            if name == "top_remote_similar_onsite":
                check("top card Remote + similar On-site/Hybrid -> Remote", got == "Remote", repr(got))
            elif name == "top_onsite_similar_remote":
                check("top card On-site + similar Remote -> On-site", got == "On-site", repr(got))
            elif name == "top_hybrid":
                check("top card Hybrid -> Hybrid", got == "Hybrid", repr(got))
            elif name == "only_similar_has_label":
                check("only a similar-jobs list has a label -> no label", got == "", repr(got))
            elif name == "aside_label":
                check("an aside label is ignored", got == "On-site", repr(got))
            elif name == "heading_similar_no_class":
                check("a 'Similar jobs' heading section is ignored", got == "", repr(got))
            elif name == "signed_out_no_label":
                check("signed-out / no-label page -> no label", got == "", repr(got))
            elif name == "no_title_area":
                check("no title area -> no label", got == "", repr(got))
    finally:
        if page_ws is not None:
            page_ws.close()


def test_helpers() -> None:
    print("\n[1b] work-mode helpers")
    check("normalize case/variants", work_mode.normalize_label(" remote ") == "Remote"
          and work_mode.normalize_label("ON-SITE") == "On-site"
          and work_mode.normalize_label("hybrid") == "Hybrid"
          and work_mode.normalize_label("onsite") == "On-site"
          and work_mode.normalize_label("unknown") == "" and work_mode.normalize_label(None) == "")
    check("metadata label from dict and JSON string",
          work_mode.label_from_metadata({"linkedin_work_mode": "Remote"}) == "Remote"
          and work_mode.label_from_metadata('{"linkedin_work_mode": "Hybrid"}') == "Hybrid"
          and work_mode.label_from_metadata("not json") == ""
          and work_mode.label_from_metadata({}) == "")
    check("only On-site/Hybrid are rejected",
          work_mode.is_rejected_label("On-site") and work_mode.is_rejected_label("Hybrid")
          and not work_mode.is_rejected_label("Remote") and not work_mode.is_rejected_label("")
          and not work_mode.is_rejected_label(None))
    check("reject reason names the label",
          "On-site" in work_mode.reject_reason("On-site") and "Rejected in code" in work_mode.reject_reason("On-site")
          and work_mode.reject_reason("Remote") == "")
    updated = work_mode.set_label(json.dumps({"remote_hybrid_onsite": "remote", "other": 1}), "Hybrid")
    parsed = json.loads(updated)
    check("set_label keeps other keys and the JSON-LD key separate",
          parsed["linkedin_work_mode"] == "Hybrid" and parsed["remote_hybrid_onsite"] == "remote"
          and parsed["other"] == 1)
    check("set_label with empty removes only the label key",
          "linkedin_work_mode" not in json.loads(work_mode.set_label(updated, "")))
    check("rejection_detail names the label", "On-site" in work_mode.rejection_detail("On-site"))


# ---------------------------------------------------------------------------
# [2] enrich / store / bundle
# ---------------------------------------------------------------------------

def make_session():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False, dir=TMP)
    tmp.close()
    engine = create_engine(f"sqlite:///{tmp.name}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)(), tmp.name


def new_job(session, jid: int, *, metadata=None, should_apply=None, fit_score=None,
            cover_path=None, attempts=0, applied=False, closed_at=None,
            enriched=True, url=None, title="Backend Engineer"):
    job = JobModel(
        id=jid,
        company_name="Northwind Labs",
        job_title=title,
        job_url=url or f"https://www.linkedin.com/jobs/view/{jid}/",
        applied=applied,
        referred_json="[]",
        metadata_json=json.dumps(metadata if metadata is not None else {}),
        module2_attempted=True,
        module2_enriched_at=datetime.now() if enriched else None,
        should_apply=should_apply,
        module3_fit_score=fit_score,
        module3_cover_pdf_path=cover_path,
        module4_attempts=attempts,
        module4_closed_at=closed_at,
    )
    session.add(job)
    session.commit()
    return job


def test_enrich_store() -> None:
    print("\n[2] enrich stores the label; Remote is a stated fact in the bundle")
    ext = linkedin_fetch.ExtractedPageText(
        title="Backend Engineer", company="Northwind Labs", location="Remote",
        description="Build services.", work_mode="Remote")
    out, read_by = m2runner.build_enrichment(ext)
    check("build_enrichment stores linkedin_work_mode",
          out.job_metadata.get("linkedin_work_mode") == "Remote", repr(out.job_metadata))
    for label in ("Hybrid", "On-site"):
        out_l, _ = m2runner.build_enrichment(linkedin_fetch.ExtractedPageText(
            title="Backend Engineer", company="Northwind Labs", location="Pune",
            description="Build services.", work_mode=label))
        check(f"build_enrichment stores {label}",
              out_l.job_metadata.get("linkedin_work_mode") == label, repr(out_l.job_metadata))

    structured = jsonld.StructuredJob(
        title="Backend Engineer", company="Northwind Labs", location="Pune",
        description="Build services.", remote="onsite")
    ext2 = linkedin_fetch.ExtractedPageText(
        title="Backend Engineer", company="Northwind Labs", location="Pune",
        description="Build services.", structured=structured, work_mode="Remote")
    out2, _ = m2runner.build_enrichment(ext2)
    check("JSON-LD remote_hybrid_onsite is not overwritten",
          out2.job_metadata.get("remote_hybrid_onsite") == "onsite"
          and out2.job_metadata.get("linkedin_work_mode") == "Remote", repr(out2.job_metadata))

    no_label = linkedin_fetch.ExtractedPageText(
        title="Backend Engineer", company="Northwind Labs", location="Pune",
        description="Build services.", work_mode=None)
    out3, _ = m2runner.build_enrichment(no_label)
    check("no label -> no linkedin_work_mode key",
          "linkedin_work_mode" not in out3.job_metadata, repr(out3.job_metadata))
    for bad in ("", "unknown"):
        out_bad, _ = m2runner.build_enrichment(linkedin_fetch.ExtractedPageText(
            title="Backend Engineer", company="Northwind Labs", location="Pune",
            description="Build services.", work_mode=bad))
        check(f"unreadable/unknown label {bad!r} -> no key",
              "linkedin_work_mode" not in out_bad.job_metadata, repr(out_bad.job_metadata))

    fake_page = SimpleNamespace(evaluate=lambda js: "On-site")
    check("_page_work_mode normalizes the JS result", linkedin_fetch._page_work_mode(fake_page) == "On-site")
    boom_page = SimpleNamespace(evaluate=lambda js: (_ for _ in ()).throw(RuntimeError("unreadable")))
    check("_page_work_mode unreadable page -> None", linkedin_fetch._page_work_mode(boom_page) is None)
    check("_page_work_mode empty -> None",
          linkedin_fetch._page_work_mode(SimpleNamespace(evaluate=lambda js: "")) is None)

    # Persist through the real saver on a temp DB.
    session, db_path = make_session()
    try:
        job = new_job(session, 1, metadata={"_sources": ["linkedin"]})
        from module2.persist import save_enrichment_result
        save_enrichment_result(session, job, enrichment=out, model_name=read_by)
        session.refresh(job)
        meta = json.loads(job.metadata_json)
        check("save_enrichment_result writes linkedin_work_mode", meta.get("linkedin_work_mode") == "Remote",
              repr(meta))
        check("bookkeeping keys survive", meta.get("_sources") == ["linkedin"])
        # Re-enrich with no label: old label must not survive (a fresh read).
        save_enrichment_result(session, job, enrichment=out3, model_name="scrape")
        session.refresh(job)
        meta2 = json.loads(job.metadata_json)
        check("re-enrich with no label clears an old label",
              "linkedin_work_mode" not in meta2, repr(meta2))
        # Bundle: Remote stated fact; On-site visible; no label no line.
        job.metadata_json = json.dumps({"linkedin_work_mode": "Remote"})
        bundle = job_bundle.build_job_bundle_text(job)
        check("Remote label is a stated fact in the fit bundle",
              "linkedin_work_mode_label: Remote" in bundle and "stated fact" in bundle, bundle[:400])
        job.metadata_json = json.dumps({"linkedin_work_mode": "On-site"})
        check("On-site label stays visible in the metadata/bundle",
              "linkedin_work_mode" in job_bundle.build_job_bundle_text(job))
        job.metadata_json = "{}"
        check("no label -> no label line in bundle",
              "linkedin_work_mode_label" not in job_bundle.build_job_bundle_text(job))
    finally:
        session.close()
        os.unlink(db_path)


# ---------------------------------------------------------------------------
# [3] prefilter
# ---------------------------------------------------------------------------

def test_prefilter() -> None:
    print("\n[3] prefilter drops only On-site/Hybrid")
    facts_remote = job_filters.facts_from_row("Engineer", json.dumps({"linkedin_work_mode": "Remote"}))
    facts_onsite = job_filters.facts_from_row("Engineer", json.dumps({"linkedin_work_mode": "On-site"}))
    facts_facts = job_filters.facts_from_row(
        "Engineer", json.dumps({"_facts": {"categories": ["Engineering"]}, "linkedin_work_mode": "Hybrid"}))
    check("facts_from_row reads the label (with and without _facts)",
          facts_remote.work_mode == "Remote" and facts_onsite.work_mode == "On-site"
          and facts_facts.work_mode == "Hybrid")
    check("as_dict format is unchanged",
          facts_remote.as_dict() == {"job_type": None, "categories": [], "salary": None, "experience": None})
    check("drop_reason: On-site/Hybrid -> not_remote; Remote/none -> None",
          job_filters.drop_reason(facts_onsite) == job_filters.REASON_NOT_REMOTE
          and job_filters.drop_reason(facts_facts) == job_filters.REASON_NOT_REMOTE
          and job_filters.drop_reason(facts_remote) is None
          and job_filters.drop_reason(job_filters.JobFacts(title="Engineer")) is None)

    session, db_path = make_session()
    try:
        ids = {
            "onsite": new_job(session, 1, metadata={"linkedin_work_mode": "On-site"}).id,
            "hybrid": new_job(session, 2, metadata={"linkedin_work_mode": "Hybrid"}).id,
            "remote": new_job(session, 3, metadata={"linkedin_work_mode": "Remote"}).id,
            "none": new_job(session, 4, metadata={}).id,
            "empty": new_job(session, 5, metadata={"linkedin_work_mode": ""}).id,
            "malformed": new_job(session, 6, metadata={}).id,
            "facts_onsite": new_job(session, 7, metadata={
                "_facts": {"categories": ["Engineering"], "job_type": None, "salary": None, "experience": None},
                "linkedin_work_mode": "On-site"}).id,
        }
        session.get(JobModel, ids["malformed"]).metadata_json = "{not json"
        session.commit()
        res = run_prefilter(session)
        session.expire_all()
        check("counts: 7 examined, 3 dropped (On-site, Hybrid, On-site with _facts)",
              (res.examined, res.dropped, res.kept) == (7, 3, 4),
              f"{res.examined}/{res.dropped}/{res.kept}")
        check("reason is not_remote", dict(res.by_reason) == {"not_remote": 3}, str(dict(res.by_reason)))
        for key in ("onsite", "hybrid", "facts_onsite"):
            row = session.get(JobModel, ids[key])
            check(f"{key}: dropped with clear reason",
                  row.prefilter_reason == "not_remote" and row.should_apply is False
                  and "Rejected in code" in (row.module3_fit_reasoning or "")
                  and (row.metadata_json and json.loads(row.metadata_json).get("linkedin_work_mode") in ("On-site", "Hybrid")),
                  repr((row.prefilter_reason, row.should_apply, row.module3_fit_reasoning)))
        for key in ("remote", "none", "empty", "malformed"):
            row = session.get(JobModel, ids[key])
            check(f"{key}: kept (never rejected)", row.prefilter_reason is None and row.should_apply is None,
                  repr((row.prefilter_reason, row.should_apply)))
    finally:
        session.close()
        os.unlink(db_path)


# ---------------------------------------------------------------------------
# [4] triage: zero model calls for stored On-site/Hybrid
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def triage_env(fake_llm):
    saved_llm = llm.generate_structured
    saved_preflight = preflight.check_job_open
    llm.generate_structured = fake_llm
    preflight.check_job_open = lambda url, **k: preflight.PreflightResult(
        closed=False, reason="stub open", checked=True)
    try:
        yield
    finally:
        llm.generate_structured = saved_llm
        preflight.check_job_open = saved_preflight


def test_triage() -> None:
    print("\n[4] triage rejects stored On-site/Hybrid before any model call")
    calls: list[str] = []

    def boom(**kw):
        calls.append(kw.get("user_text", "")[:80])
        raise AssertionError("model must not be called for a rejected label")

    session, db_path = make_session()
    try:
        onsite = new_job(session, 1, metadata={"linkedin_work_mode": "On-site"})
        hybrid = new_job(session, 2, metadata={"linkedin_work_mode": "Hybrid"})
        # Already scored, was a pick, no letter yet: phase 2 must reject it before a letter call.
        old_pick = new_job(session, 5, metadata={"linkedin_work_mode": "On-site"},
                           should_apply=True, fit_score=4)
        with triage_env(boom):
            result = m3runner.run_module3(session)
        session.expire_all()
        check("zero model calls", calls == [], str(calls))
        check("phase counters", (result.phase1_not_remote, result.phase2_not_remote, result.failed)
              == (2, 1, 0),
              str((result.phase1_not_remote, result.phase2_not_remote, result.failed, result.errors)))
        for row, label in ((session.get(JobModel, onsite.id), "On-site"),
                           (session.get(JobModel, hybrid.id), "Hybrid"),
                           (session.get(JobModel, old_pick.id), "On-site")):
            check(f"job {row.id} rejected in code with clear reasoning",
                  row.should_apply is False and row.prefilter_reason == "not_remote"
                  and label in (row.module3_fit_reasoning or "")
                  and "Rejected in code" in (row.module3_fit_reasoning or "")
                  and row.module4_closed_at is None,
                  repr((row.should_apply, row.prefilter_reason, row.module3_fit_reasoning)))
        check("no fit score invented for unscored rejected rows",
              session.get(JobModel, onsite.id).module3_fit_score is None
              and session.get(JobModel, hybrid.id).module3_fit_score is None)

        # --force --job-id still rejects in the runner, no model call.
        calls.clear()
        with triage_env(boom):
            forced = m3runner.run_module3(session, force=True, job_id=onsite.id)
        session.expire_all()
        row = session.get(JobModel, onsite.id)
        check("--force --job-id still rejects with zero model calls",
              calls == [] and forced.phase1_not_remote == 1 and row.should_apply is False
              and "On-site" in (row.module3_fit_reasoning or ""),
              f"calls={calls} {forced.phase1_not_remote} {row.module3_fit_reasoning!r}")
    finally:
        session.close()
        os.unlink(db_path)

    # Remote and no-label rows proceed to the fit call.
    session, db_path = make_session()
    seen: list[int] = []

    def fit_llm(**kw):
        text = kw.get("user_text", "")
        jid = int(text.split("job_id: ", 1)[1].splitlines()[0])
        seen.append(jid)
        return FitDecisionOutput(fit_score=1, reasoning="not a match", highlighted_project_names=[])

    try:
        new_job(session, 3, metadata={"linkedin_work_mode": "Remote"})
        new_job(session, 4, metadata={})
        with triage_env(fit_llm):
            result = m3runner.run_module3(session)
        check("Remote and no-label rows reach the fit model",
              sorted(seen) == [3, 4] and result.phase1_run == 2 and result.phase1_not_remote == 0,
              f"seen={seen} phase1={result.phase1_run} not_remote={result.phase1_not_remote}")
        bundle_text = json.dumps(seen)
        check("fit calls were made for both allowed rows", "3" in bundle_text and "4" in bundle_text)
    finally:
        session.close()
        os.unlink(db_path)


# ---------------------------------------------------------------------------
# [5] router + runner
# ---------------------------------------------------------------------------

class FixtureServer:
    def __init__(self):
        self.hits: dict[str, int] = {}
        self.lock = threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?", 1)[0]
                with outer.lock:
                    outer.hits[path] = outer.hits.get(path, 0) + 1
                body = outer.body_for(path)
                data = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def body_for(self, path: str) -> str:
        easy = "<button>Easy Apply</button>"
        apply_btn = (
            f'<button class="jobs-apply-button" '
            f'onclick="window.open(\'http://localhost:{self.port}/employer/apply\', \'_blank\')">Apply</button>'
        )
        clicked_onsite = (
            f'<button onclick="location.href=\'{self.url("/clicked-onsite")}\'">Easy Apply</button>'
        )
        clicked_hybrid = (
            f'<button onclick="location.href=\'{self.url("/clicked-hybrid")}\'">Apply</button>'
        )
        pages = {
            "/easy-remote": page(top_card("Remote") + easy),
            "/easy-onsite": page(top_card("On-site") + clicked_onsite),
            "/easy-hybrid": page(top_card("Hybrid") + clicked_hybrid),
            "/ext-remote": page(top_card("Remote") + apply_btn),
            "/ext-hybrid": page(top_card("Hybrid") + clicked_hybrid),
            "/no-label": page(top_card("") + easy),
            "/similar-only-easy": page(
                top_card("") + SIMILAR_SECTION + easy),
            "/closed-remote": page(
                top_card("Remote") + "<span>No longer accepting applications</span>" + easy),
            "/authwall/onsite": page(top_card("On-site") + easy),
            "/easy-late-onsite": page(
                top_card("") + easy +
                "<script>setTimeout(() => { const c = document.querySelector('[class*=\"job-details-jobs-unified-top-card\"]');"
                " if (c) { const s = document.createElement('span'); s.textContent = 'On-site';"
                " c.appendChild(s); } }, 1300);</script>"),
            "/rw-remote": page(top_card("Remote") + easy),
            "/rw-onsite": page(top_card("On-site") + easy),
            "/rw-hybrid": page(top_card("Hybrid") + easy),
            "/rw-none": page(top_card("") + easy),
            "/authwall/rw": page(top_card("On-site") + easy),
            "/employer/apply": "<html><body><h1>Employer application form</h1></body></html>",
            "/clicked-onsite": "<html><body>clicked</body></html>",
            "/clicked-hybrid": "<html><body>clicked</body></html>",
        }
        return pages.get(path, "<html><body>not found</body></html>")

    def hit_count(self, path: str) -> int:
        with self.lock:
            return self.hits.get(path, 0)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_router(cdp_url: str) -> None:
    print("\n[5a] linkedin_router.resolve / read_work_mode on local pages")
    srv = FixtureServer()
    try:
        # read_work_mode: real CDP helper, same shared JS.
        check("read_work_mode Remote", linkedin_router.read_work_mode(cdp_url, srv.url("/rw-remote"), _any_host=True) == "Remote")
        check("read_work_mode On-site", linkedin_router.read_work_mode(cdp_url, srv.url("/rw-onsite"), _any_host=True) == "On-site")
        check("read_work_mode Hybrid", linkedin_router.read_work_mode(cdp_url, srv.url("/rw-hybrid"), _any_host=True) == "Hybrid")
        check("read_work_mode no label -> ''", linkedin_router.read_work_mode(cdp_url, srv.url("/rw-none"), _any_host=True) == "")
        check("read_work_mode authwall -> '' (never rejects signed out)",
              linkedin_router.read_work_mode(cdp_url, srv.url("/authwall/rw"), _any_host=True) == "")
        check("read_work_mode bad/stub cdp -> '' without network",
              linkedin_router.read_work_mode("http://127.0.0.1:1", srv.url("/rw-onsite"), _any_host=True) == ""
              and linkedin_router.read_work_mode("http://cdp", srv.url("/rw-onsite"), _any_host=True) == "")

        # resolve: EASY_APPLY Remote, On-site/Hybrid NOT_REMOTE without clicking Apply.
        r = linkedin_router.resolve(cdp_url, srv.url("/easy-remote"), load_timeout=6, _any_host=True)
        check("resolve: Remote Easy Apply -> EASY_APPLY with work_mode Remote",
              r.kind == linkedin_router.EASY_APPLY and r.work_mode == "Remote", f"{r.kind} {r.work_mode}")
        hits_before = srv.hit_count("/clicked-onsite")
        r = linkedin_router.resolve(cdp_url, srv.url("/easy-onsite"), load_timeout=6, _any_host=True)
        check("resolve: On-site -> NOT_REMOTE, reason names On-site",
              r.kind == linkedin_router.NOT_REMOTE and "On-site" in r.reason and r.work_mode == "On-site",
              f"{r.kind} {r.reason} {r.work_mode}")
        check("resolve: On-site never clicked Apply", srv.hit_count("/clicked-onsite") == hits_before,
              str(srv.hit_count("/clicked-onsite")))
        hits_before = srv.hit_count("/clicked-hybrid")
        r = linkedin_router.resolve(cdp_url, srv.url("/easy-hybrid"), load_timeout=6, _any_host=True)
        check("resolve: Hybrid -> NOT_REMOTE, reason names Hybrid",
              r.kind == linkedin_router.NOT_REMOTE and "Hybrid" in r.reason and r.work_mode == "Hybrid",
              f"{r.kind} {r.reason} {r.work_mode}")
        check("resolve: Hybrid never clicked Apply", srv.hit_count("/clicked-hybrid") == hits_before)

        r = linkedin_router.resolve(cdp_url, srv.url("/ext-remote"), load_timeout=6, open_timeout=8, _any_host=True)
        check("resolve: Remote external Apply stays EXTERNAL with work_mode Remote",
              r.kind == linkedin_router.EXTERNAL and r.work_mode == "Remote", f"{r.kind} {r.apply_url} {r.work_mode}")
        hits_before = srv.hit_count("/clicked-hybrid")
        r = linkedin_router.resolve(cdp_url, srv.url("/ext-hybrid"), load_timeout=6, open_timeout=6, _any_host=True)
        check("resolve: Hybrid external Apply -> NOT_REMOTE without clicking",
              r.kind == linkedin_router.NOT_REMOTE and r.work_mode == "Hybrid"
              and srv.hit_count("/clicked-hybrid") == hits_before,
              f"{r.kind} {r.work_mode} hits={srv.hit_count('/clicked-hybrid')}")

        r = linkedin_router.resolve(cdp_url, srv.url("/no-label"), load_timeout=6, _any_host=True)
        check("resolve: no label -> EASY_APPLY unchanged with work_mode ''",
              r.kind == linkedin_router.EASY_APPLY and r.work_mode == "", f"{r.kind} {r.work_mode}")
        r = linkedin_router.resolve(cdp_url, srv.url("/similar-only-easy"), load_timeout=6, _any_host=True)
        check("resolve: a similar-jobs label is never this job's -> EASY_APPLY",
              r.kind == linkedin_router.EASY_APPLY and r.work_mode == "", f"{r.kind} {r.work_mode}")
        r = linkedin_router.resolve(cdp_url, srv.url("/closed-remote"), load_timeout=6, _any_host=True)
        check("resolve: closed stays CLOSED (with its label captured)",
              r.kind == linkedin_router.CLOSED and r.work_mode == "Remote", f"{r.kind} {r.work_mode}")
        r = linkedin_router.resolve(cdp_url, srv.url("/authwall/onsite"), load_timeout=6, _any_host=True)
        check("resolve: authwall -> UNKNOWN, never NOT_REMOTE",
              r.kind == linkedin_router.UNKNOWN and r.work_mode == "", f"{r.kind} {r.work_mode}")
        r = linkedin_router.resolve(cdp_url, srv.url("/easy-late-onsite"), load_timeout=6, _any_host=True)
        check("resolve: Easy Apply button that renders before a late On-site label -> NOT_REMOTE",
              r.kind == linkedin_router.NOT_REMOTE and r.work_mode == "On-site",
              f"{r.kind} {r.work_mode}")
    finally:
        srv.close()


class RoutingWorker:
    name = "li"
    role = "linkedin"
    routing = True
    apply_url = None
    already_preflighted = True
    named_ids = frozenset()

    def __init__(self, session):
        self._session = session
        self.handed: list[tuple] = []

    def jobs(self, session):
        for job in session.query(JobModel).order_by(JobModel.id).all():
            yield job

    def remaining(self) -> int:
        return 0

    def hand_off(self, job_id, route, apply_url, note):
        self.handed.append((job_id, route, apply_url, note))

    def agent_started(self, job_id):
        pass

    def reroute_to_linkedin(self, job_id, note):
        return False

    def stop_all(self, reason):
        pass


@contextlib.contextmanager
def apply_env(*, routes=None, read_label=None, agent=None):
    saved = []

    def set_attr(mod, name, value):
        saved.append((mod, name, getattr(mod, name)))
        setattr(mod, name, value)

    set_attr(m4runner.browser_session, "ensure_browser_running", lambda *a, **k: "http://127.0.0.1:1")
    set_attr(m4runner.browser_session, "ensure_healthy", lambda *a, **k: "http://127.0.0.1:1")
    set_attr(m4runner.browser_session, "close_extra_tabs", lambda *a, **k: None)
    set_attr(m4runner, "apply_preflight", lambda result: True)
    set_attr(m4runner.preflight, "check_job_open",
             lambda url, **k: preflight.PreflightResult(closed=False, reason="stub", checked=False))
    set_attr(m4runner.linkedin_session, "check_session",
             lambda cdp, **k: linkedin_session.SessionState("signed_in", "stub"))
    set_attr(m4runner.submission_audit, "write_audit_record", lambda **k: None)
    set_attr(m4runner.upload_names, "prepare", lambda jid, path, kind: path)
    if routes is not None:
        set_attr(m4runner.linkedin_router, "resolve", lambda cdp, url, **k: routes[url])
    if read_label is not None:
        set_attr(m4runner.linkedin_router, "read_work_mode",
                 lambda cdp, url, **k: read_label.get(url, ""))
    if agent is not None:
        set_attr(m4runner.opencode_driver, "run_apply_agent", agent)
    try:
        yield
    finally:
        for mod, name, value in reversed(saved):
            setattr(mod, name, value)


def test_runner_routed() -> None:
    print("\n[5b] apply runner: routed worker rejects NOT_REMOTE with no agent/attempt")
    session, db_path = make_session()
    calls: list[int] = []

    def fake_agent(**kw):
        calls.append(kw["job_id"])
        return agent_driver.ApplyOutcome(status="submitted", detail="ok", model="claude-agent/sonnet")

    try:
        j1 = new_job(session, 1, metadata={}, should_apply=True, fit_score=4)
        j2 = new_job(session, 2, metadata={}, should_apply=True, fit_score=4)
        j3 = new_job(session, 3, metadata={}, should_apply=True, fit_score=4)
        routes = {
            j1.job_url: linkedin_router.Route(
                linkedin_router.NOT_REMOTE, reason=work_mode.reject_reason("On-site"), work_mode="On-site"),
            j2.job_url: linkedin_router.Route(
                linkedin_router.EASY_APPLY, reason="Easy Apply button", work_mode="Remote"),
            j3.job_url: linkedin_router.Route(
                linkedin_router.EASY_APPLY, reason="Easy Apply button", work_mode=""),
        }
        worker = RoutingWorker(session)
        with apply_env(routes=routes, agent=fake_agent):
            result = m4runner.run_module4(session, worker=worker)
        session.expire_all()
        row1 = session.get(JobModel, 1)
        row2 = session.get(JobModel, 2)
        row3 = session.get(JobModel, 3)
        check("no agent spawned for any routed job", calls == [], str(calls))
        check("NOT_REMOTE row rejected: should_apply False, not closed, no attempt",
              row1.should_apply is False and row1.applied is False
              and row1.module4_closed_at is None and (row1.module4_attempts or 0) == 0,
              repr((row1.should_apply, row1.applied, row1.module4_closed_at, row1.module4_attempts)))
        check("NOT_REMOTE status names the label with the clear reason",
              str(row1.module4_last_status or "").startswith("not_eligible:")
              and "On-site" in row1.module4_last_status and "Rejected in code" in row1.module4_last_status,
              repr(row1.module4_last_status))
        check("NOT_REMOTE outcome is skipped_by_policy",
              classify_outcome(applied=row1.applied, last_status=row1.module4_last_status) == "skipped_by_policy")
        check("label was stored in metadata", json.loads(row1.metadata_json).get("linkedin_work_mode") == "On-site")
        check("NOT_REMOTE job was not handed off", all(h[0] != 1 for h in worker.handed), str(worker.handed))
        check("Remote label stored from the route, job handed off normally",
              json.loads(row2.metadata_json).get("linkedin_work_mode") == "Remote"
              and any(h[0] == 2 and h[1] == "linkedin" for h in worker.handed), str(worker.handed))
        check("no-label job handed off normally, no label invented",
              any(h[0] == 3 and h[1] == "linkedin" for h in worker.handed)
              and "linkedin_work_mode" not in json.loads(row3.metadata_json), str(worker.handed))
        check("result counts the rejection as not eligible, not a failure",
              result.not_eligible == 1 and result.failed == 0, f"{result.not_eligible} {result.failed}")
    finally:
        session.close()
        os.unlink(db_path)


def test_runner_single_worker() -> None:
    print("\n[5c] apply runner single-worker path re-reads and rejects On-site/Hybrid")
    session, db_path = make_session()
    cover = TMP / "cover.pdf"
    cover.write_bytes(b"%PDF-1.4 stub")
    calls: list[int] = []

    def fake_agent(**kw):
        calls.append(kw["job_id"])
        return agent_driver.ApplyOutcome(status="submitted", detail="ok", model="claude-agent/sonnet")

    try:
        j10 = new_job(session, 10, metadata={"_letter_checked_version": 1}, should_apply=True,
                      fit_score=4, cover_path=str(cover))
        j11 = new_job(session, 11, metadata={"_letter_checked_version": 1}, should_apply=True,
                      fit_score=4, cover_path=str(cover))
        j12 = new_job(session, 12, metadata={"_letter_checked_version": 1}, should_apply=True,
                      fit_score=4, cover_path=str(cover))
        labels = {j10.job_url: "On-site", j11.job_url: "Remote", j12.job_url: ""}
        with apply_env(read_label=labels, agent=fake_agent):
            result = m4runner.run_module4(session)
        session.expire_all()
        row10 = session.get(JobModel, 10)
        row11 = session.get(JobModel, 11)
        row12 = session.get(JobModel, 12)
        check("On-site job never reached an agent", 10 not in calls, str(calls))
        check("Remote and unreadable/no-label jobs reached the agent",
              sorted(calls) == [11, 12], str(calls))
        check("single-worker On-site rejected: no attempt, should_apply False, clear status",
              (row10.module4_attempts or 0) == 0 and row10.should_apply is False
              and row10.applied is False and row10.module4_closed_at is None
              and str(row10.module4_last_status or "").startswith("not_eligible:")
              and "On-site" in row10.module4_last_status
              and json.loads(row10.metadata_json).get("linkedin_work_mode") == "On-site",
              repr((row10.module4_attempts, row10.should_apply, row10.module4_last_status,
                    row10.metadata_json)))
        check("Remote label stored in metadata (newly learned)",
              json.loads(row11.metadata_json).get("linkedin_work_mode") == "Remote")
        check("no label on the unreadable page stays absent (never rejected)",
              "linkedin_work_mode" not in json.loads(row12.metadata_json) and row12.applied is True,
              row12.metadata_json)
        check("Remote / no-label jobs submitted normally",
              row11.applied is True and row12.applied is True)
        check("result: one not eligible, two submitted, no failures",
              (result.not_eligible, result.submitted, result.failed) == (1, 2, 0),
              f"{result.not_eligible}/{result.submitted}/{result.failed}")
    finally:
        session.close()
        os.unlink(db_path)


# ---------------------------------------------------------------------------
# [6] backfill script
# ---------------------------------------------------------------------------

def test_backfill() -> None:
    print("\n[6] backfill script on a synthetic temp DB")
    session, db_path = make_session()
    try:
        j1 = new_job(session, 1, metadata={}, should_apply=True, fit_score=4)
        j2 = new_job(session, 2, metadata={}, should_apply=True, fit_score=4)
        j3 = new_job(session, 3, metadata={}, should_apply=True, fit_score=4)
        j4 = new_job(session, 4, metadata={}, should_apply=True, fit_score=4)
        j5 = new_job(session, 5, metadata={}, should_apply=False, fit_score=4, applied=True)
        j5.module4_last_status = "submitted"
        j5.module4_submitted_at = datetime(2026, 11, 1, 9, 0, 0)
        j6 = new_job(session, 6, metadata={}, should_apply=True, fit_score=4)
        j7 = new_job(session, 7, metadata={}, should_apply=True, fit_score=4)
        session.commit()
        labels = {
            "1": {"label": "Remote"},
            "2": {"label": "On-site"},
            "3": {"label": "Hybrid"},
            "4": {"closed": True},
            "5": {"label": "On-site", "closed": True},
            "7": {"label": "", "closed": False},
            "999": {"label": "Remote"},
            "bad": {"label": "Remote"},
        }
        labels_path = TMP / "labels.json"
        labels_path.write_text(json.dumps(labels), encoding="utf-8")

        def snapshot():
            session.expire_all()
            return {
                j.id: (j.should_apply, j.applied, j.module4_attempts, j.module4_last_status,
                       j.module4_closed_at, j.module4_submitted_at, j.metadata_json)
                for j in session.query(JobModel).all()
            }

        before = snapshot()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = backfill.main(["--labels", str(labels_path), "--db", db_path])
        dry_text = out.getvalue()
        check("dry run returns 0 and writes nothing", rc == 0 and snapshot() == before, dry_text)
        check("dry run prints counts", "DRY RUN" in dry_text and "rejected: 2" in dry_text
              and "closed: 1" in dry_text and "missing_job: 1" in dry_text, dry_text)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = backfill.main(["--labels", str(labels_path), "--db", db_path, "--apply"])
        check("apply returns 0", rc == 0, out.getvalue())
        session.expire_all()

        r1 = session.get(JobModel, 1)
        check("Remote label stored, pick untouched",
              json.loads(r1.metadata_json).get("linkedin_work_mode") == "Remote"
              and r1.should_apply is True and r1.module4_last_status is None
              and r1.module4_closed_at is None, repr((r1.metadata_json, r1.should_apply)))
        for jid, label in ((2, "On-site"), (3, "Hybrid")):
            row = session.get(JobModel, jid)
            check(f"job {jid} ({label}) rejected with clear reason",
                  row.should_apply is False and row.applied is False
                  and str(row.module4_last_status or "").startswith("not_eligible:")
                  and label in row.module4_last_status
                  and "Rejected in code" in row.module4_last_status
                  and json.loads(row.metadata_json).get("linkedin_work_mode") == label
                  and classify_outcome(applied=row.applied, last_status=row.module4_last_status) == "skipped_by_policy",
                  repr((row.should_apply, row.module4_last_status, row.metadata_json)))
        r4 = session.get(JobModel, 4)
        check("closed: true -> mark_closed with the generic truthful detail",
              r4.applied is False and r4.should_apply is False
              and r4.module4_closed_at is not None
              and str(r4.module4_last_status or "").startswith("closed:")
              and "no longer accepting applications" in r4.module4_last_status,
              repr((r4.applied, r4.should_apply, r4.module4_last_status)))
        r5 = session.get(JobModel, 5)
        check("applied row is untouched: applied, submitted record and metadata all unchanged",
              r5.applied is True and r5.module4_last_status == "submitted"
              and r5.module4_submitted_at == datetime(2026, 11, 1, 9, 0, 0)
              and r5.module4_closed_at is None
              and json.loads(r5.metadata_json) == {},
              repr((r5.applied, r5.module4_last_status, r5.module4_submitted_at, r5.module4_closed_at,
                    r5.metadata_json)))
        r6 = session.get(JobModel, 6)
        r7 = session.get(JobModel, 7)
        check("id missing from labels untouched", r6.should_apply is True and r6.metadata_json == "{}")
        check("no-label, closed:false row left alone", r7.should_apply is True and r7.metadata_json == "{}")
    finally:
        session.close()
        os.unlink(db_path)


def main() -> int:
    print("LinkedIn work-mode label regressions")
    test_helpers()
    with headless_browser() as cdp_url:
        test_extractor(cdp_url)
        test_router(cdp_url)
    test_enrich_store()
    test_prefilter()
    test_triage()
    test_runner_routed()
    test_runner_single_worker()
    test_backfill()
    shutil.rmtree(TMP, ignore_errors=True)
    total = PASS + FAIL
    print(f"\n{PASS}/{total} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
