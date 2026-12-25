#!/usr/bin/env python
"""India-fit location rules, closed-posting detection, employer-page reading and the
apply-time eligibility refusal (Part A and B).

Fixtures are short, anonymised pages/JSON in scripts/fixtures/india_fit/ (invented
company names); all HTTP is injected. The ten historical cases are mirrored as
anonymised rows in a temp SQLite DB (ids 186/187/177/178/188/193/185/169/175/119
matching the 2026-12-23 first-run table) next to opposite-mistake cases.

Offline: a fake model function stands in for OpenCode, PDFs are faked, no network
and no browser.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from db.models import Base, JobModel  # noqa: E402
from module2 import posting_check  # noqa: E402
from module3 import job_bundle, prompts, runner, scoring_prep  # noqa: E402
from module3 import context_loader, letter_check, pdf  # noqa: E402
from module3.schema import CoverLetterCheckOutput, CoverLetterOutput, FitDecisionOutput  # noqa: E402
from policy import personal  # noqa: E402
from module3 import persist as m3persist  # noqa: E402
from module3 import query as m3query  # noqa: E402
from module4 import persist as m4persist  # noqa: E402
from module4 import preflight, prompts_tools, runner as m4runner  # noqa: E402
from module4 import outcome_taxonomy  # noqa: E402
from module4.guards import fact_guard  # noqa: E402
from policy import eligibility_claims, location_rules  # noqa: E402

FIX = REPO / "scripts" / "fixtures" / "india_fit"
TODAY = date(2026, 12, 23)
PASS = 0
FAIL = 0


def check(label: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


def fx(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


class Resp:
    """Minimal httpx.Response stand-in for the injected getter."""

    def __init__(self, status: int = 200, text: str = "", url=None):
        self.status_code = status
        self.text = text
        self.content = text.encode("utf-8")
        self.url = url


def getter(mapping: dict):
    """A getter: exact URL -> Resp, callable(url) -> Resp, else KeyError surfaced."""

    def get(url: str):
        if callable(mapping):
            return mapping(url)
        if url not in mapping:
            raise AssertionError(f"unexpected URL fetched: {url}")
        value = mapping[url]
        return value(url) if callable(value) else value

    return get


# ---------------------------------------------------------------------------
# [1] location_rules
# ---------------------------------------------------------------------------


def test_location_rules() -> None:
    print("\n[1] location_rules: every rule has a saved example; negatives never fire")
    check("each Rule carries an example and differs", all(r.example and r.name for r in location_rules.RULES))
    for rule in location_rules.RULES:
        hit = location_rules.find_restriction(rule.example)
        check(
            f"rule {rule.name} matches its saved example",
            hit is not None and hit[0] == rule.name,
            f"{hit!r} vs {rule.example!r}",
        )
    for text in location_rules.NOT_RESTRICTIONS:
        hit = location_rules.find_restriction(text)
        check(f"NOT a restriction: {text[:48]!r}", hit is None, str(hit))

    # The case table's own wording
    for label, text, expect in (
        ("186 anywhere within the United States", "Fully remote opportunity with the option to work anywhere within the United States", True),
        ("177 Fully Remote - US", "Full Time - Fully Remote - US", True),
        ("178 NYC or Remote US", "Hybrid role based in New York City, with an office in Dumbo, Brooklyn. OR Remote US", True),
        ("187 Location: United States, REMOTE", "Location: United States, REMOTE", True),
        ("188 Based either in the US east or Europe", "- Based either in the US east or Europe (preference for NYC or London).", True),
        ("193 Remote-eligible (US-based)", "Location & Work Model 100% Remote-eligible (US-based).", True),
        ("185 no U.S. visa sponsorship", "Remote roles are not eligible for U.S. visa sponsorship", True),
        ("work authorisation question alone (model judges)", "Are you legally authorized to work in the United States?", False),
        ("Remote - US or India", "Remote - US or India", False),
        ("Remote (US, India, Europe)", "Remote (US, India, Europe)", False),
        ("remote US team", "You will collaborate with our remote US team on data pipelines.", False),
        ("no security clearance required", "No security clearance required for this role.", False),
        ("U.S. work authorization is not required", "U.S. work authorization is not required.", False),
        ("don't sponsor conferences", "We don't sponsor conferences or travel for this role.", False),
        ("US timezone overlap hours", "You may need to work in US time zones for 4 hours of overlap.", False),
        ("US-based company hiring globally", "We are a remote, US-based company and we hire globally.", False),
        ("Remote - UK", "Remote - UK", True),
        ("US only", "US only", True),
        ("authorized to work in the US (statement)", "Authorized to work in the US.", True),
        ("US work authorization required", "US work authorization is required.", True),
        ("unable to sponsor visas", "We are unable to sponsor visas for this role.", True),
        ("sponsorship question", "Will you now or in the future require sponsorship for employment visa status (e.g., H-1B visa)?", False),
        ("us-company-with-usd", "Example Cloud is a US company paying USD, with offices in New York and London.", False),
        ("overlap hours", "Expect about four hours of overlap with the US east coast team.", False),
        ("global remote", "We are a global remote-first team hiring from anywhere.", False),
        ("India named", "Remote, India only. Work from anywhere in India.", False),
        ("bare board label is not text here", "Location: USA", False),
        ("175 anywhere", "This is a fully remote role. It can be performed effectively from anywhere while staying connected to your team.", False),
        ("negated requirement", "You do not need to be based in the United States.", False),
    ):
        ev = location_rules.cheap_restriction(text=text)
        check(f"cheap_restriction {label}", bool(ev) == expect, repr(ev))

    check("JSON-LD applicantLocationRequirements US", location_rules.cheap_restriction(applicant_location_requirements="United States") is not None)
    check("JSON-LD applicantLocationRequirements list includes India -> allowed",
          location_rules.cheap_restriction(applicant_location_requirements=["India", "United States"]) is None)
    check("JSON-LD applicantLocationRequirements India -> allowed",
          location_rules.cheap_restriction(applicant_location_requirements="India") is None)
    check("JSON-LD applicantLocationRequirements Worldwide -> allowed",
          location_rules.cheap_restriction(applicant_location_requirements="Worldwide") is None)
    check("JSON-LD applicantLocationRequirements US state -> restricted",
          location_rules.cheap_restriction(applicant_location_requirements="California") is not None)
    for place in ("Bengaluru", "Pune", "Hyderabad", "Delhi", "Asia", "South Asia", "APAC", "Remote"):
        check(f"JSON-LD applicantLocationRequirements {place} is not a code restriction",
              location_rules.cheap_restriction(applicant_location_requirements=place) is None,
              repr(location_rules.cheap_restriction(applicant_location_requirements=place)))
    check("home country from settings: a US candidate is not restricted by Remote - US",
          location_rules.cheap_restriction(text="Fully Remote - US", home_country="USA") is None)
    check("home country from settings: a US candidate is still restricted by Remote - UK",
          location_rules.cheap_restriction(text="Remote - UK", home_country="USA") is not None)


# ---------------------------------------------------------------------------
# [2] employer page reader
# ---------------------------------------------------------------------------


def test_employer_pages() -> None:
    print("\n[2] read_employer_page: JSON-LD, visible text, questions, unreadable")
    p186 = posting_check.read_employer_page(
        "https://jobs.harborhealth.example/jobs/1", today=TODAY,
        get=getter({"https://jobs.harborhealth.example/jobs/1": Resp(200, fx("anywhere_within_us.html"))}),
    )
    check("186-like page readable and not closed", p186.readable and not p186.closed and p186.status == 200)
    check("186-like employer text carries the restriction",
          "anywhere within the United States" in (posting_check.page_restriction_evidence(p186) or ""))

    p177 = posting_check.read_employer_page(
        "https://jobs.example-staffing.example/jobs/2", today=TODAY,
        get=getter({"https://jobs.example-staffing.example/jobs/2": Resp(200, fx("fully_remote_us.html"))}),
    )
    check("177-like: JSON-LD parsed, description from JSON-LD", p177.source == "jsonld" and p177.title == "ReactJS Frontend Developer")
    check("177-like: visible text keeps the header phrase the JSON-LD omitted",
          "Fully Remote - US" in p177.page_text and "Fully Remote - US" not in (p177.description or ""))
    check("177-like: restriction seen from visible text",
          bool(location_rules.cheap_restriction(text=p177.description + "\n" + p177.page_text)))

    p193 = posting_check.read_employer_page(
        "https://jobs.partshouse.example/apply/abc", today=TODAY,
        get=getter({"https://jobs.partshouse.example/apply/abc": Resp(200, fx("remote_eligible_us_based.html"))}),
    )
    check("193-like: readable, US-based restriction in text",
          p193.readable and "Remote-eligible (US-based)" in p193.description)
    check("193-like: application questions visible on the page are in the employer text",
          "Are you legally authorized to work in the United States?" in p193.page_text)
    check("193-like: restriction from text (incl. the form question)",
          bool(location_rules.cheap_restriction(text=p193.description + "\n" + p193.page_text)))

    p178 = posting_check.read_employer_page(
        "https://ats.rippling.com/example/jobs/0000-1111", today=TODAY,
        get=getter({"https://ats.rippling.com/example/jobs/0000-1111": Resp(403, fx("rippling_cloudflare.html"))}),
    )
    check("178-like 403 Cloudflare: unreadable, NOT closed, NOT readable",
          not p178.readable and not p178.closed and p178.error == "http_403", repr((p178.error, p178.closed)))

    p_filled = posting_check.read_employer_page(
        "https://careers.example.com/jobs/9", today=TODAY,
        get=getter({"https://careers.example.com/jobs/9": Resp(200, fx("filled_page.html"))}),
    )
    check("filled page -> closed with evidence",
          p_filled.closed is not None and p_filled.closed.code == "page_filled"
          and "position has been filled" in p_filled.closed_evidence, repr(p_filled.closed))
    live_phrase = ("<html><body><h1>Platform Engineer</h1><p>" + "x" * 300 +
                   " Relocation assistance is no longer available for this role. " +
                   "Benefits include health cover and paid time off for all employees in the team.</p></body></html>")
    p_live = posting_check.read_employer_page(
        "https://careers.example.com/jobs/91", today=TODAY,
        get=getter({"https://careers.example.com/jobs/91": Resp(200, live_phrase)}),
    )
    check("bare 'no longer available' about relocation does not close a live posting",
          not p_live.closed, repr(p_live.closed))

    # 404/410 closed; temporary statuses and errors never closed
    for status, closed, err in ((404, True, ""), (410, True, ""), (403, False, "http_403"),
                                (429, False, "http_429"), (500, False, "http_500")):
        p = posting_check.read_employer_page(
            "https://careers.example.com/jobs/10", today=TODAY,
            get=getter({"https://careers.example.com/jobs/10": Resp(status, "nope")}),
        )
        check(f"HTTP {status}: closed={closed}",
              bool(p.closed) == closed and p.error == err and p.readable is False,
              repr((p.closed_evidence, p.error, p.readable)))
        if closed:
            check(f"HTTP {status} evidence names the status", f"HTTP {status}" in p.closed_evidence)

    def boom(url):
        raise TimeoutError("timed out")

    p_to = posting_check.read_employer_page("https://careers.example.com/jobs/11", today=TODAY, get=boom)
    check("timeout: not closed, readable False", not p_to.closed and not p_to.readable and "fetch_failed" in p_to.error)

    p_js = posting_check.read_employer_page(
        "https://careers.example.com/jobs/12", today=TODAY,
        get=getter({"https://careers.example.com/jobs/12": Resp(200, "<html><body><div id=root></div></body></html>")}),
    )
    check("JS shell: empty_page, never closed", not p_js.closed and not p_js.readable and p_js.error == "empty_page")

    # redirect needs a second sign
    url = "https://careers.example.com/jobs/13"
    p_redir = posting_check.read_employer_page(
        url, today=TODAY,
        get=getter({url: Resp(200, fx("anywhere_within_us.html"), url="https://careers.example.com/careers")}),
    )
    check("redirect alone to a careers page: redirected_away, not closed",
          p_redir.error == "redirected_away" and not p_redir.closed)
    check("redirect error clears the other page's text (never scored as this job's employer page)",
          p_redir.description == "" and p_redir.page_text == "" and not p_redir.readable)
    p_redir2 = posting_check.read_employer_page(
        url, today=TODAY,
        get=getter({url: Resp(200, fx("filled_page.html"), url="https://careers.example.com/careers")}),
    )
    check("redirect + filled page = second sign -> closed",
          bool(p_redir2.closed) and p_redir2.closed.code == "redirect_closed")
    p_redir3 = posting_check.read_employer_page(
        url, today=TODAY,
        get=getter({url: Resp(200, fx("anywhere_within_us.html"), url="https://careers.example.com/careers?error=true")}),
    )
    check("redirect + error= flag = second sign -> closed",
          bool(p_redir3.closed) and p_redir3.closed.code == "redirect_error")

    # expired JSON-LD validThrough
    expired_html = ('<html><head><title>Old Job</title><script type="application/ld+json">'
                    + json.dumps({"@type": "JobPosting", "title": "Old Job", "validThrough": "2020-01-01",
                                  "description": "A long enough description " + "x" * 300})
                    + "</script></head><body><p>Old Job</p></body></html>")
    p_exp = posting_check.read_employer_page(
        "https://careers.example.com/jobs/14", today=TODAY,
        get=getter({"https://careers.example.com/jobs/14": Resp(200, expired_html)}),
    )
    check("expired JSON-LD validThrough -> closed",
          bool(p_exp.closed) and p_exp.closed.code == "valid_through_expired"
          and "2020-01-01" in p_exp.closed_evidence)
    chk = posting_check.check_posting(
        "https://careers.example.com/jobs/15", today=TODAY,
        stored_valid_through="2026-12-22",
        get=lambda u: (_ for _ in ()).throw(AssertionError("must not fetch an expired validThrough")),
    )
    check("stored expired validThrough closes with no fetch",
          chk.closed and "2026-12-22" in chk.evidence and chk.should_skip)
    chk_ok = posting_check.check_posting(
        "https://careers.example.com/jobs/15", today=TODAY, stored_valid_through="2026-12-23",
        get=getter({"https://careers.example.com/jobs/15": Resp(200, fx("anywhere_within_us.html"))}),
    )
    check("validThrough equal to today is not expired", not chk_ok.closed)

    # LinkedIn page liveness (plain page GET, conservative)
    li_url = "https://www.linkedin.com/jobs/view/123/"
    li_closed = posting_check.check_posting(
        li_url, today=TODAY, get=getter({li_url: Resp(200, fx("linkedin_closed.html"))}),
    )
    check("LinkedIn page wording -> posting_closed evidence",
          li_closed.closed and li_closed.evidence.startswith("posting_closed:")
          and "no longer accepting" in li_closed.evidence, repr(li_closed))
    for label, resp in (
        ("LinkedIn 404 is not closed", Resp(404, "no longer accepting applications")),
        ("LinkedIn 410 is not closed", Resp(410, "")),
        ("LinkedIn 429 is not closed", Resp(429, "slow down")),
        ("LinkedIn short page is not trusted", Resp(200, "job no longer accepting applications")),
    ):
        r = posting_check.check_posting(li_url, today=TODAY, get=lambda u, _r=resp: _r)
        check(label, not r.closed, repr((r.closed, r.reason)))
    open_li = ("<html><body>LinkedIn Jobs " + "x" * 600 + " Easy Apply " + "y" * 200 + "</body></html>")
    r = posting_check.check_posting(li_url, today=TODAY, get=lambda u: Resp(200, open_li))
    check("LinkedIn open page is not closed", not r.closed and r.checked)


# ---------------------------------------------------------------------------
# [3] public ATS job JSON
# ---------------------------------------------------------------------------


def test_ats_apis() -> None:
    print("\n[3] public job JSON: Ashby, Greenhouse, Lever, Workday; missing = closed")
    ashby_url = "https://jobs.ashbyhq.com/example/00000000-0000-4000-8000-000000000188"
    ashby_api = "https://api.ashbyhq.com/posting-api/job-board/example?includeCompensation=true"
    p = posting_check.read_employer_page(
        ashby_url, today=TODAY,
        get=getter({ashby_api: Resp(200, fx("ashby_board.json"))}),
    )
    check("Ashby API fills fields (no HTML fetch needed)",
          p.source == "ashby_api" and p.title == "Solutions Engineer" and p.remote == "remote"
          and "East Coast US & Europe (Remote)" == p.location, repr((p.source, p.title, p.remote, p.location)))
    check("Ashby description carries the US-east-or-Europe must-have the board dropped",
          "Based either in the US east or Europe" in p.description and not p.closed)
    check("Ashby restriction evidence from the employer text",
          bool(location_rules.cheap_restriction(text=p.description)))

    missing_url = "https://jobs.ashbyhq.com/example/ffffffff-ffff-4fff-8fff-ffffffffffff"
    p2 = posting_check.read_employer_page(
        missing_url, today=TODAY,
        get=getter({ashby_api: Resp(200, fx("ashby_board.json"))}),
    )
    check("Ashby job absent from the board API -> closed",
          bool(p2.closed) and p2.closed.code == "missing_from_api" and "does not list" in p2.closed_evidence)

    p_fail = posting_check.read_employer_page(
        ashby_url, today=TODAY,
        get=getter({
            ashby_api: Resp(429, "rate limited"),
            ashby_url: Resp(200, "<html><body><h1>Solutions Engineer</h1><p>" + "x" * 300 + "</p></body></html>"),
        }),
    )
    check("Ashby API 429 falls back to the HTML page, not closed",
          p_fail.source == "html" and p_fail.readable and not p_fail.closed)

    gh_url = "https://boards.greenhouse.io/example/jobs/4000000303"
    gh_api = "https://boards-api.greenhouse.io/v1/boards/example/jobs/4000000303?questions=true"
    p3 = posting_check.read_employer_page(
        gh_url, today=TODAY, get=getter({gh_api: Resp(200, fx("greenhouse_job.json"))}),
    )
    check("Greenhouse API fills description/location",
          p3.source == "greenhouse_api" and p3.location == "Remote - India"
          and "Build backend services" in p3.description)
    check("Greenhouse application questions captured",
          p3.questions == ["Are you legally authorized to work in the United States?",
                           "Will you now or in the future require sponsorship for employment visa status?",
                           "Why do you want to work here?"], repr(p3.questions))
    check("answers questions are captured for the model, not turned into a code-only restriction",
          bool(p3.questions) and location_rules.cheap_restriction(text="\n".join(p3.questions)) is None)

    gh_missing_url = "https://job-boards.greenhouse.io/example/jobs/999"
    gh_missing_api = "https://boards-api.greenhouse.io/v1/boards/example/jobs/999?questions=true"
    p4 = posting_check.read_employer_page(
        gh_missing_url, today=TODAY, get=getter({gh_missing_api: Resp(404, "")}),
    )
    check("Greenhouse API 404 -> closed missing_from_api",
          bool(p4.closed) and p4.closed.code == "missing_from_api" and "404" in p4.closed_evidence)

    gh_embed = "https://boards.greenhouse.io/embed/job_app?for=example&token=4000000303"
    p5 = posting_check.read_employer_page(
        gh_embed, today=TODAY, get=getter({gh_api: Resp(200, fx("greenhouse_job.json"))}),
    )
    check("Greenhouse embed URL resolves to the board API", p5.source == "greenhouse_api")

    lv_url = "https://jobs.lever.co/example/abc-123"
    lv_api = "https://api.lever.co/v0/postings/example/abc-123?mode=json"
    p6 = posting_check.read_employer_page(
        lv_url, today=TODAY, get=getter({lv_api: Resp(200, fx("lever_job.json"))}),
    )
    check("Lever API fills fields", p6.source == "lever_api" and p6.title == "Backend Engineer"
          and p6.location == "India" and p6.remote == "remote")
    p7 = posting_check.read_employer_page(
        lv_url, today=TODAY, get=getter({lv_api: Resp(404, "{}")}),
    )
    check("Lever API 404 -> closed missing_from_api", bool(p7.closed) and p7.closed.code == "missing_from_api")

    wd_url = ("https://example.wd5.myworkdayjobs.com/external/job/Research-Lab/"
              "Scientist_R3918")
    wd_api = ("https://example.wd5.myworkdayjobs.com/wday/cxs/example/external/job/"
              "Research-Lab/Scientist_R3918")
    p8 = posting_check.read_employer_page(
        wd_url, today=TODAY, get=getter({wd_api: Resp(200, fx("workday_job.json"))}),
    )
    check("Workday CXS API fills fields",
          p8.source == "workday_api" and p8.title == "Scientist, Scientific Data Engineer"
          and p8.location == "Research Development Lab - New Hampshire" and p8.remote == "remote"
          and p8.employment_type == "full-time" and not p8.closed, repr((p8.source, p8.location, p8.remote, p8.closed)))
    check("175-like Workday page: remote-from-anywhere, no location restriction (job location NH is not a requirement)",
          not location_rules.cheap_restriction(text=p8.description + "\n" + p8.page_text)
          and location_rules.applicant_locations_restriction(p8.applicant_locations) is None)
    wd_data = json.loads(fx("workday_job.json"))
    wd_data["jobPostingInfo"]["canApply"] = False
    p9 = posting_check.read_employer_page(
        wd_url, today=TODAY, get=getter({wd_api: Resp(200, json.dumps(wd_data))}),
    )
    check("Workday canApply=false -> closed", bool(p9.closed) and "canApply" in p9.closed_evidence)
    p10 = posting_check.read_employer_page(
        wd_url, today=TODAY, get=getter({wd_api: Resp(404, "")}),
    )
    check("Workday API 404 -> closed missing_from_api", bool(p10.closed) and p10.closed.code == "missing_from_api")
    apply_url = wd_url + "/apply"
    p11 = posting_check.read_employer_page(
        apply_url, today=TODAY, get=getter({wd_api: Resp(200, fx("workday_job.json"))}),
    )
    check("Workday /apply link reads the job JSON at the posting path (not a 404)",
          p11.source == "workday_api" and not p11.closed, repr((p11.source, p11.closed, p11.error)))


# ---------------------------------------------------------------------------
# [4] bundle + prompts
# ---------------------------------------------------------------------------


def test_bundle_and_prompts() -> None:
    fields = list(FitDecisionOutput.model_json_schema()["properties"])
    check("the model reasons before it scores, so the saved score follows the reasoning",
          fields.index("reasoning") < fields.index("fit_score"))
    check("the prompt lists the reasoning before the score",
          prompts.FIT_SYSTEM.index("- **reasoning** (string)") < prompts.FIT_SYSTEM.index("- **fit_score** (integer"))
    print("\n[4] job_bundle keeps employer page apart; prompts carry the location rules")
    meta = {
        "location": "Global Remote",
        "description_full": "Software Engineer. Fully remote global role. Work with SQL and APIs.",
        "employment_type": "Full-time",
        "_jobfound": {"id": "x", "page_url": "https://jobfound.example/job/x"},
        "_sources": ["jobfound"],
    }
    emp = posting_check.EmployerPage(
        url="https://jobs.example.com/188", source="ashby_api", api="ashby", status=200,
        readable=True, title="Solutions Engineer", location="East Coast US & Europe (Remote)",
        remote="remote", description="Requirements\n - Based either in the US east or Europe (preference for NYC or London).",
    ).to_dict()
    job = JobModel(id=188, job_url="https://jobs.example.com/188", company_name="Dune Example",
                   job_title="Solutions Engineer", location="Global Remote",
                   metadata_json=json.dumps({**meta, "_employer_page": emp}))
    bundle = job_bundle.build_job_bundle_text(job)
    head, _, tail = bundle.partition("employer_page (read from the employer's own page")
    check("bundle has both sections", bool(head) and bool(tail))
    check("board summary kept apart (does not carry the dropped must-have)", "US east or Europe" not in head)
    check("employer page section carries the must-have", "Based either in the US east or Europe" in tail)
    check("bundle names the board label as not a stated requirement",
          'bare country such as "USA" is NOT a stated requirement' in bundle)
    check("_employer_page not duplicated inside metadata_json", '"_employer_page"' not in head)

    fit_sys = prompts.fit_system(profile_markdown="# Profile\n- Lives in Exampleland.\n")
    for label, needle in (
        ("fit prompt: location eligibility hard exclusion", "Location eligibility (hard exclusion)"),
        ("fit prompt: Remote - US example", "Remote - US"),
        ("fit prompt: preferred still counts", 'under "preferred"'),
        ("fit prompt: US company/USD not a restriction", "employer being a US (or other foreign) company, paying in USD"),
        ("fit prompt: not stated -> allowed", "does not say whether the candidate's country is allowed"),
        ("fit prompt: foreign org hiring remotely counts as foreign", "counts as foreign, even when the posting states no pay"),
        ("fit prompt: employer page wins", "authoritative: they win over a job board's rewritten summary"),
        ("fit prompt: schema field", "location_restricted"),
    ):
        check(label, needle in fit_sys, needle)
    check("fit schema has location_restricted and location_evidence",
          {"location_restricted", "location_evidence"} <= set(FitDecisionOutput.model_json_schema()["properties"]))


# ---------------------------------------------------------------------------
# [5] apply guards, outcome, prompt
# ---------------------------------------------------------------------------


def test_eligibility_guards() -> None:
    print("\n[5] apply-side eligibility refusal and outcome")
    india_facts = (
        "Candidate facts:\n- Location: Bangalore, Karnataka, India (current). Remote roles only.\n"
        "- Work authorization: Indian citizen does not require sponsorship in India.\n"
    )
    usa_facts = (
        "Candidate facts:\n- Location: Springfield, USA (current).\n"
        "- Work authorization: authorized to work in the USA, no sponsorship needed.\n"
    )
    for label, label_, value, expect_block in (
        ("blocks Yes to US work authorisation", "Are you authorized to work in the United States?", "Yes", True),
        ("blocks 'authorized' to another country", "Work authorization - Canada", "authorized", True),
        ("blocks 'no sponsorship needed' for US", "Do you require US visa sponsorship?", "No sponsorship needed", True),
        ("blocks No to US sponsorship question", "Will you require sponsorship for employment in the United States?", "No", True),
        ("allows No to US work authorisation", "Are you authorized to work in the United States?", "No", False),
        ("allows Yes to India work authorisation", "Are you authorized to work in India?", "Yes", False),
        ("allows sponsorship No on an India-labelled field", "Will you require sponsorship in India?", "No", False),
        ("blocks location United States", "Current location", "New York, United States", True),
        ("blocks US state in location", "City", "Austin, TX", True),
        ("allows real location", "Current location", "Bangalore, Karnataka, India", False),
        ("allows city alone", "City", "Bengaluru", False),
        ("allows Indian city with TN state code", "Current location", "Chennai, TN, India", False),
        ("blocks 'I am authorized' claim", "Are you authorized to work in the United States?", "I am authorized to work in the US", True),
        ("blocks Yes to Do you live in the US", "Do you live in the United States?", "Yes", True),
        ("user's USA facts allow Yes to USA authorisation", "Are you authorized to work in the United States?", "Yes", False),
    ):
        facts = usa_facts if label.startswith("user's USA") else india_facts
        msg = eligibility_claims.refusal(label_, value, facts)
        check(label, bool(msg) == expect_block, repr(msg[:120]))

    old_env = os.environ.get("JOBO_PERSONAL_DIR")
    tmpdir = tempfile.TemporaryDirectory()
    try:
        pdir = Path(tmpdir.name)
        (pdir / "candidate_facts.md").write_text(india_facts, encoding="utf-8")
        (pdir / "candidate.json").write_text(json.dumps({"location": "Bangalore, Karnataka, India"}), encoding="utf-8")
        os.environ["JOBO_PERSONAL_DIR"] = str(pdir)
        msg = fact_guard.check_tool_call(
            "browser_type", {"ref": "@e1", "text": "Yes"},
            lambda ref: 'textbox "Are you authorized to work in the United States?"',
        )
        check("fact guard blocks a direct type_text claiming US authorisation",
              bool(msg) and msg.startswith("BLOCKED by jobo:"), repr(msg))
        os.environ["JOBO_PERSONAL_DIR"] = str(REPO / "personal.example")
        msg_ok = fact_guard.check_tool_call(
            "browser_type", {"ref": "@e1", "text": "Yes"},
            lambda ref: 'textbox "Are you authorized to work in the United States?"',
        )
        check("example (USA) person is not blocked on a US authorisation answer", msg_ok is None, repr(msg_ok))
    finally:
        if old_env is None:
            os.environ.pop("JOBO_PERSONAL_DIR", None)
        else:
            os.environ["JOBO_PERSONAL_DIR"] = old_env
        tmpdir.cleanup()

    check("not_eligible is a valid finish status", "not_eligible" in runner_valid_statuses())
    check("not_eligible outcome bucket is skipped_by_policy",
          outcome_taxonomy.classify_outcome(applied=False, last_status="not_eligible:US-only remote") == "skipped_by_policy")
    check("closed outcome still closed",
          outcome_taxonomy.classify_outcome(applied=False, last_status="closed:posting_closed: HTTP 410") == "closed")

    # persisted not_eligible: dropped for good, nothing applied, no attempt charged
    session, path = temp_db()
    try:
        job = add_job(session, 1, "ExampleCo", "Backend Engineer", "https://example.com/1", source="jobfound")
        job.should_apply = True
        session.commit()
        m4runner.record_not_eligible(session, job, "posting says US-only remote", dry_run=False)
        session.refresh(job)
        check("not eligible: status recorded with evidence",
              str(job.module4_last_status).startswith("not_eligible:posting says US-only remote"),
              repr(job.module4_last_status))
        check("not eligible: should_apply False, applied False, outcome skipped_by_policy, no attempt",
              job.should_apply is False and job.applied is False
              and job.module4_outcome == "skipped_by_policy" and (job.module4_attempts or 0) == 0,
              repr((job.should_apply, job.applied, job.module4_outcome, job.module4_attempts)))
        # An applied record is never rewritten into a dead listing.
        applied_job = add_job(session, 2, "AppliedCo", "Backend Engineer", "https://example.com/2", source="jobfound")
        applied_job.applied = True
        applied_job.should_apply = True
        session.commit()
        m4persist.mark_closed(session, applied_job, status="closed", detail="posting_closed: HTTP 410", dry_run=False)
        session.refresh(applied_job)
        check("mark_closed never erases an applied record",
              applied_job.applied is True and applied_job.module4_closed_at is None
              and applied_job.should_apply is True,
              repr((applied_job.applied, applied_job.module4_closed_at, applied_job.should_apply)))
        applied_job.module2_enriched_at = datetime.now()
        session.commit()
        check("triage never lists an applied job (even with --force)",
              applied_job.id not in [j.id for j in m3query.list_jobs_for_module3(session, force=True)])
        # A not_eligible refusal is final: a later fit verdict cannot re-queue it.
        m3persist.apply_phase1_fit(
            session, job, fit_score=5, reasoning="x", highlighted_projects_json="[]",
            should_apply=True, dry_run=False,
        )
        session.refresh(job)
        check("not_eligible stays final through apply_phase1_fit",
              job.should_apply is False, repr(job.should_apply))
        check("not_eligible job is not listed by triage --force",
              job.id not in [j.id for j in m3query.list_jobs_for_module3(session, force=True)])
    finally:
        session.close()
        os.unlink(path)

    prompt = prompts_tools.system_prompt()
    check("apply prompt has the not_eligible stop rule", "finish(status='not_eligible'" in prompt)
    check("apply prompt forbids claiming another country's work authorisation",
          "Never answer Yes to another country's work-authorisation" in prompt)
    check("finish tool enum offers not_eligible", "not_eligible" in prompt and "not_eligible:" in prompt)


def runner_valid_statuses():
    from module4 import agent_driver

    return agent_driver.VALID_STATUSES


# ---------------------------------------------------------------------------
# [6] module 3 runner: the ten cases + opposite mistakes (fake model)
# ---------------------------------------------------------------------------


def temp_db():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    engine = create_engine(f"sqlite:///{tmp.name}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)(), tmp.name


def add_job(session, jid, company="ExampleCo", title="Backend Engineer", url=None, *,
            source="linkedin", meta=None, fit_score=None, should_apply=None, paths=None):
    job = JobModel(
        id=jid, company_name=company, job_title=title,
        job_url=url or f"https://www.linkedin.com/jobs/view/{jid}/",
        applied=False, referred_json="[]",
        metadata_json=json.dumps(meta or {}),
        module2_attempted=True, module2_enriched_at=datetime.now(),
        source_platform=source, module4_attempts=0,
        module3_fit_score=fit_score, should_apply=should_apply,
        module3_resume_pdf_path=paths[0] if paths else None,
        module3_cover_pdf_path=paths[1] if paths else None,
    )
    session.add(job)
    session.commit()
    return job


class FakePdf:
    @staticmethod
    def cover_to_pdf(text, out_pdf):
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        out_pdf.write_bytes(b"%PDF-fake")
        return out_pdf


def india_personal_dir():
    """A temp copy of personal.example moved to India (the real candidate's country)."""
    tmp = tempfile.TemporaryDirectory()
    pdir = Path(tmp.name) / "personal"
    shutil.copytree(REPO / "personal.example", pdir)
    data = json.loads((pdir / "candidate.json").read_text(encoding="utf-8"))
    data["location"] = "Bengaluru, Karnataka, India"
    (pdir / "candidate.json").write_text(json.dumps(data), encoding="utf-8")
    return tmp, pdir


def _valid_letter(user_text: str) -> str:
    """A letter that passes the code checks for whatever job is in the prompt."""
    company = re.search(r"(?m)^company_name:\s*(.*)$", user_text or "")
    title = re.search(r"(?m)^job_title:\s*(.*)$", user_text or "")
    country = personal.home_country() or "India"
    return (
        "Dear hiring team,\n\n"
        f"I am based in {country} and work remotely. "
        f"I am applying for the {title.group(1).strip() if title else 'Backend Engineer'} role at "
        f"{company.group(1).strip() if company else 'ExampleCo'}. I build backend services and data pipelines."
    )


def jf_meta(desc: str, location: str = "USA", **extra) -> dict:
    return {
        "employment_type": "Full-time", "location": location,
        "description_full": desc, "_jobfound": {"id": "x", "page_url": "https://jobfound.example/x"},
        "_sources": ["jobfound"], **extra,
    }


def test_runner_ten_cases() -> None:
    print("\n[6] runner on the ten anonymised cases + opposite mistakes (fake model)")
    session, db_path = temp_db()
    art = tempfile.TemporaryDirectory()
    calls: list[tuple] = []

    # ---- rewritten (jobfound) rows: the employer page reader's result per URL
    pages = {
        # 186: employer page says anywhere within the US; board summary does not
        "https://jobs.harborhealth.example/job/186": posting_check.EmployerPage(
            url="https://jobs.harborhealth.example/job/186", status=200, source="html", readable=True,
            description="Fully remote opportunity with the option to work anywhere within the United States. " + "x" * 200,
            page_text="Fully remote opportunity with the option to work anywhere within the United States.",
        ),
        # 177: JSON-LD description has no US wording; visible text says Fully Remote - US
        "https://jobs.staffingco.example/jobs/177": posting_check.EmployerPage(
            url="https://jobs.staffingco.example/jobs/177", status=200, source="jsonld", readable=True,
            title="ReactJS Frontend Developer",
            description="Frontend Developer (React) Atlanta, GA - Remote role. Build React apps with Redux.",
            page_text="Full Time - Fully Remote - US Frontend Developer (React) " + "x" * 200,
        ),
        # 188: Ashby API has the must-have; board rewrite says Global Remote only
        "https://jobs.ashbyhq.com/example/00000000-0000-4000-8000-000000000188": posting_check.EmployerPage(
            url="https://jobs.ashbyhq.com/example/00000000-0000-4000-8000-000000000188",
            status=200, source="ashby_api", api="ashby", readable=True, title="Solutions Engineer",
            location="East Coast US & Europe (Remote)", remote="remote",
            description="Requirements\n - Based either in the US east or Europe (preference for NYC or London).",
        ),
        # 178: Rippling page Cloudflare 403 (unreadable). Restriction comes from the board summary.
        "https://ats.rippling.com/example/jobs/0000-1111": posting_check.EmployerPage(
            url="https://ats.rippling.com/example/jobs/0000-1111", status=403, readable=False,
            error="http_403", page_text="Just a moment...",
        ),
        # 193: JazzHR page: Remote-eligible (US-based) + form questions
        "https://jobs.partshouse.example/apply/193": posting_check.EmployerPage(
            url="https://jobs.partshouse.example/apply/193", status=200, source="html", readable=True,
            title="Software Engineer, Fulfillment Ecosystem",
            description="Location & Work Model 100% Remote-eligible (US-based). This is a remote-first role. " + "x" * 200,
            page_text="Location & Work Model 100% Remote-eligible (US-based).",
            questions=["Are you legally authorized to work in the United States?"],
        ),
        # 175: Workday: remote from anywhere, location New Hampshire (not a requirement)
        "https://jobs.examplebio.example/external/job/Research-Lab/Scientist_R3918": posting_check.EmployerPage(
            url="https://jobs.examplebio.example/external/job/Research-Lab/Scientist_R3918",
            status=200, source="workday_api", api="workday", readable=True,
            title="Scientist, Scientific Data Engineer",
            location="Research Development Lab - New Hampshire", remote="remote", employment_type="full-time",
            description="This is a fully remote role. It can be performed effectively from anywhere while staying connected to your team. " + "x" * 200,
            page_text="Highlights of our U.S. offerings include medical coverage.",
        ),
        # 187, 169: LinkedIn guest says closed
        "https://www.linkedin.com/jobs/view/4504898627/": posting_check.EmployerPage(
            url="https://www.linkedin.com/jobs/view/4504898627/", source="linkedin_guest", status=200,
            closed=posting_check.ClosedEvidence("linkedin_closed", 'LinkedIn says "no longer accepting applications"'),
        ),
        "https://www.linkedin.com/jobs/view/4503131209/": posting_check.EmployerPage(
            url="https://www.linkedin.com/jobs/view/4503131209/", source="linkedin_guest", status=200,
            closed=posting_check.ClosedEvidence("linkedin_closed", 'LinkedIn says "no longer accepting applications"'),
        ),
        # 185: employer page HTTP 410
        "https://jobs.harbormarket.example/us/en/job/185": posting_check.EmployerPage(
            url="https://jobs.harbormarket.example/us/en/job/185", status=410,
            closed=posting_check.ClosedEvidence("http_410", "employer page answered HTTP 410"),
        ),
        # unreadable employer page (opposite case 204)
        "https://jobs.unreadable.example/job/204": posting_check.EmployerPage(
            url="https://jobs.unreadable.example/job/204", status=429, readable=False, error="http_429",
        ),
    }
    saved = (posting_check.read_employer_page, preflight.check_job_open, runner.pdf,
             runner.llm.generate_structured)
    india_tmp, india_dir = india_personal_dir()
    saved_env = {k: os.environ.get(k) for k in (
        "JOBO_BASE_RESUME_TEX", "JOBO_DEFAULT_RESUME_PDF", "JOBO_ARTIFACTS_DIR",
        "JOBO_TRIAGE_WORKERS", "JOBO_LLM_BACKEND", "JOBO_PERSONAL_DIR",
    )}
    os.environ["JOBO_PERSONAL_DIR"] = str(india_dir)
    personal.reload()
    seen_bundles: dict[int, str] = {}
    fit_systems: list[str] = []
    fit_called: list[int] = []

    def fake_read(url, *, get=None, today=None, guest_fetch=None):
        if url in pages:
            return pages[url]
        return posting_check.EmployerPage(
            url=url, status=200, source="html", readable=True,
            description="Generic employer page. Backend Engineer. Remote role. " + "x" * 220,
        )

    def fake_preflight(url, **kw):
        return preflight.PreflightResult(closed=False, reason="no closed marker found", checked=True)

    # phase 2 only: job 209 already scored, its listing has closed before the letter
    def fake_preflight_with_209(url, **kw):
        if "/209/" in url:
            return preflight.PreflightResult(
                closed=True, reason='LinkedIn page says "no longer accepting applications"', checked=True
            )
        if "/205/" in url:
            return preflight.PreflightResult(closed=False, reason="fetch failed: timed out", checked=False)
        return preflight.PreflightResult(closed=False, reason="no closed marker found", checked=True)

    fit_verdicts = {
        186: (5, False, ""),   # model misses it: the code rule must catch the employer page wording
        177: (4, False, ""),   # model misses it: visible-text rule must catch Fully Remote - US
        178: (4, False, ""),   # unreadable employer page; board says Remote US
        188: (4, False, ""),   # employer page (Ashby) says US east or Europe
        193: (4, False, ""),   # employer page asks US work authorization
        175: (4, False, ""),
        119: (4, False, ""),
        201: (4, False, ""),
        202: (4, False, ""),
        203: (4, False, ""),
        204: (4, False, ""),
        205: (4, False, ""),
        206: (5, True, "You must be authorized to work in the United States."),
        207: (4, False, ""),
    }

    def fake_llm(*, system_instruction, user_text, response_model, purpose="scoring"):
        m = re.search(r"job_id:\s*(\d+)", user_text)
        jid = int(m.group(1)) if m else -1
        if response_model is FitDecisionOutput:
            fit_called.append(jid)
            seen_bundles[jid] = user_text
            fit_systems.append(system_instruction)
            score, restricted, evidence = fit_verdicts.get(jid, (4, False, ""))
            return FitDecisionOutput(
                fit_score=score, reasoning="model reasoning", highlighted_project_names=[],
                location_restricted=restricted, location_evidence=evidence,
            )
        if response_model is CoverLetterOutput:
            calls.append(("cover_letter", jid))
            return CoverLetterOutput(cover_letter=_valid_letter(user_text))
        if response_model is CoverLetterCheckOutput:
            calls.append(("letter_check", jid))
            return CoverLetterCheckOutput(supported=True, problems=[])
        raise AssertionError(response_model)

    posting_check.read_employer_page = fake_read
    preflight.check_job_open = fake_preflight_with_209
    runner.pdf = FakePdf
    runner.llm.generate_structured = fake_llm
    os.environ.update(
        JOBO_BASE_RESUME_TEX=str(REPO / "personal.example" / "resume.tex"),
        JOBO_DEFAULT_RESUME_PDF=str(REPO / "personal.example" / "resume.pdf"),
        JOBO_ARTIFACTS_DIR=art.name, JOBO_TRIAGE_WORKERS="4",
    )
    os.environ.pop("JOBO_LLM_BACKEND", None)
    try:
        # the ten cases
        add_job(session, 186, "Harbor Health Example", "Associate Software Developer",
                "https://jobs.harborhealth.example/job/186", source="jobfound",
                meta=jf_meta("Associate Software Developer. Remote opportunity. " + "x" * 250))
        add_job(session, 187, "Acme Security Example", "Associate Security Engineer",
                "https://www.linkedin.com/jobs/view/4504898627/", source="jobfound",
                meta=jf_meta("Location: United States, REMOTE\n" + "x" * 250))
        add_job(session, 177, "Staffing Example", "ReactJS Frontend Developer",
                "https://jobs.staffingco.example/jobs/177", source="jobfound",
                meta=jf_meta("ReactJS Frontend Developer, full-time. Build React applications. " + "x" * 250))
        add_job(session, 178, "Northwind Example", "Software Engineer, Frontend",
                "https://ats.rippling.com/example/jobs/0000-1111", source="jobfound",
                meta=jf_meta("Work setup\nHybrid role based in New York City.\nOR Remote US\nBenefits\nUnlimited PTO. " + "x" * 200))
        add_job(session, 188, "Dune Example", "Solutions Engineer",
                "https://jobs.ashbyhq.com/example/00000000-0000-4000-8000-000000000188", source="jobfound",
                meta=jf_meta("Solutions Engineer. Fully remote global role. Work with SQL and APIs.", location="Global Remote"))
        add_job(session, 193, "Parts House Example", "Software Engineer, Fulfillment Ecosystem",
                "https://jobs.partshouse.example/apply/193", source="jobfound",
                meta=jf_meta("Software Engineer, Fulfillment Ecosystem. Remote global role. " + "x" * 250))
        add_job(session, 185, "Harbor Market Example", "CDN Engineer",
                "https://jobs.harbormarket.example/us/en/job/185", source="jobfound",
                meta=jf_meta("CDN Engineer. Remote roles are not eligible for U.S. visa sponsorship. " + "x" * 250))
        add_job(session, 169, "Northwind Review Example", "Software Engineer",
                "https://www.linkedin.com/jobs/view/4503131209/", source="jobfound",
                meta=jf_meta("Software Engineer. Employment Type: Full-Time or Long-Term Contract. " + "x" * 250, location="India"))
        add_job(session, 175, "Example Bio", "Scientist, Scientific Data Engineer",
                "https://jobs.examplebio.example/external/job/Research-Lab/Scientist_R3918", source="jobfound",
                meta=jf_meta("Scientist, Scientific Data Engineer. Build data pipelines. " + "x" * 250, location="USA"))
        add_job(session, 119, "Apex Cloud Example", "Python Agentic AI Engineer",
                "https://www.linkedin.com/jobs/view/4503489536/", source="linkedin",
                meta={"employment_type": "Full-time", "description_full":
                      "Python Agentic AI Engineer.\nLocation: Remote (PAN India)\nJob Type: Full-time\n" + "x" * 250})

        # opposite-mistake rows
        add_job(session, 201, "US Remote Good Co", "Backend Engineer", "https://jobs.example201.example/1",
                source="jobfound", meta=jf_meta(
                    "Example Cloud is a US-based company paying USD, with offices in New York and London. "
                    "We are a global remote-first team hiring from anywhere. "
                    "Some overlap hours with US Pacific time expected. " + "x" * 200, location="USA"))
        add_job(session, 202, "Global Remote Co", "Backend Engineer", "https://jobs.example202.example/1",
                source="jobfound", meta=jf_meta("Global remote, hiring from anywhere. " + "x" * 250, location="Global Remote"))
        add_job(session, 203, "India Remote Co", "Backend Engineer", "https://jobs.example203.example/1",
                source="jobfound", meta=jf_meta("Remote, India only. Work from anywhere in India. " + "x" * 250, location="India"))
        add_job(session, 204, "Unreadable Page Co", "Backend Engineer", "https://jobs.unreadable.example/job/204",
                source="jobfound", meta=jf_meta("Backend Engineer, remote. " + "x" * 250))
        add_job(session, 205, "Temporary Error Co", "Backend Engineer", "https://www.linkedin.com/jobs/view/205/",
                source="linkedin", meta={"description_full": "Backend Engineer, remote. " + "x" * 250})
        add_job(session, 206, "Model Restriction Co", "Backend Engineer", "https://jobs.example206.example/1",
                source="linkedin", meta={"description_full": "You must be authorized to work in the United States. " + "x" * 250})
        add_job(session, 207, "Bare Label Co", "Backend Engineer", "https://jobs.example207.example/1",
                source="jobfound", meta=jf_meta("Backend Engineer, remote. " + "x" * 250, location="USA"))
        add_job(session, 208, "Expired VT Co", "Backend Engineer", "https://jobs.example208.example/1",
                source="jobfound", meta=jf_meta("Backend Engineer, remote. " + "x" * 250, valid_through="2020-01-01"))
        add_job(session, 209, "Phase2 Closed Co", "Backend Engineer", "https://www.linkedin.com/jobs/view/209/",
                source="linkedin", meta={"description_full": "Backend Engineer, remote."},
                fit_score=4, should_apply=True)

        # phase 1 only covers unscored rows; job 209 is scored and only needs its letter check
        result = runner.run_module3(session)

        rows = {j.id: j for j in session.query(JobModel).all()}
        closed_186 = {186, 187, 177, 178, 188, 193, 185, 169}
        check("out: the historical bad picks are not queued",
              all(rows[j].should_apply is False for j in closed_186),
              str({j: (rows[j].module3_fit_score, rows[j].should_apply) for j in closed_186}))
        check("185/187/169 closed before any model call",
              all(rows[j].module4_closed_at is not None and rows[j].module4_outcome == "closed"
                  and str(rows[j].module4_last_status).startswith("closed:posting_closed:")
                  and j not in fit_called for j in (185, 187, 169)),
              str({j: (rows[j].module4_last_status, j in fit_called) for j in (185, 187, 169)}))
        check("186/177/178/188/193 rejected on location, score <= 1, reasoning names it",
              all(rows[j].module3_fit_score is not None and rows[j].module3_fit_score <= 1
                  and "Location restriction" in (rows[j].module3_fit_reasoning or "")
                  for j in (186, 177, 178, 188, 193)),
              str({j: (rows[j].module3_fit_score, (rows[j].module3_fit_reasoning or "")[:70]) for j in (186, 177, 178, 188, 193)}))
        check("186 reasoning quotes the employer-page phrase (US anywhere)",
              "anywhere within the United States" in rows[186].module3_fit_reasoning, rows[186].module3_fit_reasoning[:160])
        check("177 reasoning quotes Remote - US from the visible page text",
              "Remote - US" in rows[177].module3_fit_reasoning, rows[177].module3_fit_reasoning[:160])
        check("178 reasoning quotes Remote US (from the board summary; page was unreadable)",
              "Remote US" in rows[178].module3_fit_reasoning, rows[178].module3_fit_reasoning[:160])
        check("188 reasoning quotes the US east or Europe must-have the board dropped",
              "US east or Europe" in rows[188].module3_fit_reasoning, rows[188].module3_fit_reasoning[:160])
        check("193 reasoning quotes Remote-eligible (US-based) or the US question",
              ("Remote-eligible (US-based)" in rows[193].module3_fit_reasoning
               or "authorized to work in the United States" in rows[193].module3_fit_reasoning),
              rows[193].module3_fit_reasoning[:160])

        check("119 passes (foreign org, remote India, no pay stated)",
              rows[119].should_apply is True and rows[119].module3_fit_score >= 3,
              repr((rows[119].should_apply, rows[119].module3_fit_score, rows[119].module3_fit_reasoning)))
        check("175 passes and is NOT rejected for location",
              rows[175].should_apply is True and rows[175].module3_fit_score >= 3
              and rows[175].module4_closed_at is None,
              repr((rows[175].should_apply, rows[175].module3_fit_score, rows[175].module3_fit_reasoning)))
        for jid, label in ((201, "US company with no restriction"), (202, "global remote"), (203, "India named"),
                           (204, "unreadable employer page"), (205, "temporary error"), (207, "bare USA board label")):
            check(f"{label} passes and is scored by the model",
                  rows[jid].should_apply is True and jid in fit_called
                  and rows[jid].module4_closed_at is None,
                  repr((rows[jid].should_apply, rows[jid].module3_fit_score, jid in fit_called)))
        check("206 model-flagged restriction is clamped to score 1 and names the quote",
              rows[206].module3_fit_score == 1 and rows[206].should_apply is False
              and "must be authorized to work in the United States" in rows[206].module3_fit_reasoning,
              repr((rows[206].module3_fit_score, rows[206].module3_fit_reasoning[:120])))
        check("208 expired validThrough closes before any fetch/model",
              rows[208].module4_closed_at is not None and rows[208].module4_outcome == "closed"
              and 208 not in fit_called and "validThrough" in (rows[208].module4_last_status or ""),
              repr((rows[208].module4_last_status, 208 in fit_called)))
        check("209 closed at the letter check: no materials, closed recorded",
              rows[209].module4_closed_at is not None and not rows[209].module3_resume_pdf_path
              and rows[209].module4_outcome == "closed"
              and str(rows[209].module4_last_status).startswith("closed:posting_closed:"),
              repr((rows[209].module4_last_status, rows[209].module3_resume_pdf_path)))

        check("result counters",
              (result.phase1_run, result.phase1_closed, result.phase2_closed, result.failed)
              == (len(fit_called), 4, 1, 0),
              repr((result.phase1_run, result.phase1_closed, result.phase2_closed, result.failed, result.errors)))
        check("no letters for the rejected or closed jobs",
              not any(r.module3_cover_pdf_path for j, r in rows.items() if j in closed_186 or j in (206, 208, 209)),
              str({j: rows[j].module3_cover_pdf_path for j in list(closed_186) + [206, 208, 209] if rows[j].module3_cover_pdf_path}))
        check("letters exist for passing jobs", all(rows[j].module3_cover_pdf_path for j in (119, 175, 201, 207)))

        # bundles: employer page wins and is kept apart
        b188 = seen_bundles.get(188, "")
        head, _, tail = b188.partition("employer_page (read from the employer's own page")
        check("188 model bundle keeps the board rewrite apart from the employer page",
              "Global Remote" in head and "US east or Europe" not in head and "US east or Europe" in tail,
              b188[:300])
        check("186 model bundle includes the employer page text",
              "employer_page" in seen_bundles.get(186, "") and "anywhere within the United States" in seen_bundles.get(186, ""))
        check("178 unreadable page still scored with what we have (no closed, no fake restriction text)",
              "employer_page" in seen_bundles.get(178, "") and "http_403" in seen_bundles.get(178, ""))
        check("fit system prompt used by the run carries the location eligibility rule",
              any("Location eligibility (hard exclusion)" in s for s in fit_systems))
        check("no model call at all for the closed rows",
              not (set(fit_called) & {185, 187, 169, 208, 209}), str(sorted(set(fit_called) & {185, 187, 169, 208, 209})))

        # An old pick scored before the location rules (fit 5, should_apply 1, no
        # cover letter yet) must be capped and dequeued at the letter check, not
        # get a letter from its stale high score.
        add_job(session, 210, "Stale Pick Example", "Backend Engineer",
                "https://jobs.stalepick.example/job/210", source="jobfound",
                fit_score=5, should_apply=True, paths=("/x/r.pdf", None),
                meta=jf_meta("Backend Engineer. This role is Fully Remote - US and based in the United States. " + "x" * 200))
        session.commit()
        calls.clear()
        stale = runner.run_module3(session, job_id=210)
        session.expire_all()
        r210 = session.get(JobModel, 210)
        check("phase 2 caps and dequeues an old restricted pick without a letter",
              (r210.module3_fit_score or 0) <= 1 and r210.should_apply is False
              and not r210.module3_cover_pdf_path
              and not any(jid == 210 for _, jid in calls),
              repr((r210.module3_fit_score, r210.should_apply, r210.module3_cover_pdf_path, calls)))
        check("phase 2 restriction cap names the restriction",
              "Remote - US" in (r210.module3_fit_reasoning or ""),
              (r210.module3_fit_reasoning or "")[:160])

        # re-run without force: closed rows stay closed and are never selected
        fit_called.clear()
        rerun = runner.run_module3(session)
        check("closed rows are never re-scored on a later run",
              not (set(fit_called) & {185, 187, 169, 208, 209}) and rerun.phase1_closed == 0,
              str(sorted(set(fit_called) & {185, 187, 169, 208, 209})))
    finally:
        posting_check.read_employer_page, preflight.check_job_open, runner.pdf, \
            runner.llm.generate_structured = saved
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        personal.reload()
        india_tmp.cleanup()
        session.close()
        os.unlink(db_path)
        art.cleanup()


# ---------------------------------------------------------------------------
# [7] direct helpers
# ---------------------------------------------------------------------------


def test_verdict_helper() -> None:
    print("\n[7] location verdict enforcement")
    fit_restricted = FitDecisionOutput(fit_score=5, reasoning="great fit", location_restricted=True,
                                       location_evidence="Remote - US")
    score, reasoning = runner._apply_location_verdict(fit_restricted, None)
    check("model-restricted fit is clamped to 1 and names the restriction",
          score == 1 and "Remote - US" in reasoning and "Location restriction" in reasoning, repr((score, reasoning)))

    fit_good = FitDecisionOutput(fit_score=4, reasoning="great fit")
    score, reasoning = runner._apply_location_verdict(fit_good, 'posting says "US-based only"')
    check("code evidence clamps an unrestricted model verdict too",
          score == 1 and "US-based only" in reasoning, repr((score, reasoning)))
    score, reasoning = runner._apply_location_verdict(fit_good, None)
    check("no restriction: unchanged", score == 4 and reasoning == "great fit")

    fit_one = FitDecisionOutput(fit_score=1, reasoning="location restricted: Remote - US")
    score, reasoning = runner._apply_location_verdict(fit_one, None)
    check("model score already 0-1 stays", score == 1 and "Remote - US" in reasoning)


# ---------------------------------------------------------------------------
# [8] Part C: honest cover letters (code checks, prompt hygiene, fact-check, retries)
# ---------------------------------------------------------------------------

GOOD_LETTER = (
    "Dear hiring team,\n\nI am based in India and work remotely. I am applying for the "
    "Backend Engineer role at RetryCo. I build backend services and data pipelines."
)


def test_honest_letters() -> None:
    print("\n[8] cover letters: code checks, prompt hygiene, fact-check and retries")
    sources = (
        "Alex Example worked at Example Corp (Jun 2023 - present) building a Python/PostgreSQL order "
        "service and an event-driven reporting pipeline. Budget Bot cached lookups cut page loads."
    )
    ok = letter_check.code_problems(
        GOOD_LETTER, company="RetryCo", title="Backend Engineer", country="India", sources=sources
    )
    check("compliant letter passes the code checks", ok == [], str(ok))

    cases = [
        ("missing greeting", GOOD_LETTER.replace("Dear hiring team,\n\n", ""), "greeting"),
        ("missing company", GOOD_LETTER.replace("RetryCo", "the company"), "company name"),
        ("missing role title", GOOD_LETTER.replace("Backend Engineer", "engineering"), "role title"),
        ("missing country", GOOD_LETTER.replace("based in India and ", ""), "based"),
        ("mentions country but not based there",
         GOOD_LETTER.replace("I am based in India and work remotely.", "I work remotely and saw your India office."),
         "based/living"),
        ("missing remote", GOOD_LETTER.replace(" and work remotely", ""), "works remotely"),
        ("banned 'I'll be upfront'", GOOD_LETTER + " I'll be upfront: I like your team.", "banned phrase"),
        ("banned 'excited to apply'", GOOD_LETTER + " I am excited to apply.", "banned phrase"),
        ("banned 'passionate about'", GOOD_LETTER + " I am passionate about payments.", "banned phrase"),
        ("currency USD", GOOD_LETTER + " I would like a USD salary.", "pay/currency"),
        ("currency LPA", GOOD_LETTER + " I am targeting 30 LPA.", "pay/currency"),
        ("dollar sign", GOOD_LETTER + " Expect $150k.", "pay/currency"),
        ("company nationality claim", GOOD_LETTER + " RetryCo is a US company.", "nationality"),
        ("placeholder [Company]", GOOD_LETTER.replace("RetryCo", "[Company]"), "company name"),
        ("placeholder {{role}}", GOOD_LETTER + " {{role}}", "placeholder"),
        ("placeholder TODO", GOOD_LETTER + " TODO add a story.", "placeholder"),
        ("automated mention", GOOD_LETTER + " This letter was generated automatically.", "automated"),
        ("AI mention", GOOD_LETTER + " It was written by an AI.", "automated"),
        ("project named as the sender", GOOD_LETTER + " I applied through jobo, my own pipeline.", "automated"),
        ("project wrote this letter", GOOD_LETTER + " Jobo wrote this letter.", "automated"),
        ("frequency claim not in sources", GOOD_LETTER + " I write Python daily.", "duration/frequency"),
        ("duration claim not in sources", GOOD_LETTER + " I spent the last year on security.", "duration/frequency"),
    ]
    for label, text, needle in cases:
        probs = letter_check.code_problems(
            text, company="RetryCo", title="Backend Engineer", country="India", sources=sources
        )
        check(f"code check catches: {label}", any(needle in p for p in probs), f"{needle!r} in {probs}")

    allowed = letter_check.code_problems(
        GOOD_LETTER + " At Example Corp I worked on the order service.",
        company="RetryCo", title="Backend Engineer", country="India",
        sources=sources + " daily",
    )
    check("a duration word the sources do state is allowed", allowed == [], str(allowed))
    for text in ("I built jobo, a pipeline with a browser agent and its own MCP tool server.",
                 "I fixed a production AI agent that repeated tool calls."):
        probs = letter_check.code_problems(
            GOOD_LETTER + " " + text, company="RetryCo", title="Backend Engineer", country="India", sources=sources
        )
        check(f"AI and agent work is allowed: {text[:32]}", probs == [], str(probs))
    check("the letter prompt does not ban AI experience", "no mention of AI" not in prompts.COVER_LETTER_SYSTEM)
    # Company/title words that look like banned categories must not trip the checks.
    for label, comp, title, text in (
        ("company Amazon Pay", "Amazon Pay", "Backend Engineer",
         "Dear hiring team,\n\nI am based in India and work remotely. I am applying for the Backend Engineer role at Amazon Pay. I build services."),
        ("title Compensation Platform Engineer", "RetryCo", "Compensation Platform Engineer",
         "Dear hiring team,\n\nI am based in India and work remotely. I am applying for the Compensation Platform Engineer role at RetryCo. I build services."),
        ("title LLM Engineer", "RetryCo", "LLM Engineer",
         "Dear hiring team,\n\nI am based in India and work remotely. I am applying for the LLM Engineer role at RetryCo. I build services."),
    ):
        probs = letter_check.code_problems(text, company=comp, title=title, country="India", sources=sources)
        check(f"names do not trip checks: {label}", probs == [], str(probs))
    title_remote = letter_check.code_problems(
        "Dear hiring team,\n\nI am based in India and work remotely. I am applying for a remote role at RetryCo. I build services.",
        company="RetryCo", title="Senior Backend Engineer (Remote)", country="India", sources=sources,
    )
    check("the generic suffix 'Remote' does not satisfy the role-title check",
          any("role title" in p for p in title_remote), str(title_remote))
    title_ok = letter_check.code_problems(
        "Dear hiring team,\n\nI am based in India and work remotely. I am applying for the Senior Backend Engineer role at RetryCo. I build services.",
        company="RetryCo", title="Senior Backend Engineer (Remote)", country="India", sources=sources,
    )
    check("the first role part of a long title satisfies the role-title check", title_ok == [], str(title_ok))

    # India is the real candidate's country: code checks use whatever personal settings say.
    india_letter = (
        "Dear hiring team,\n\nI am based in Bengaluru, India and work remotely from India. "
        "I am applying for the Backend Engineer role at RetryCo. I build Go and MongoDB services."
    )
    check("India letter passes with country 'India'",
          letter_check.code_problems(india_letter, company="RetryCo", title="Backend Engineer",
                                     country="India", sources="Go, MongoDB") == [])
    check("India letter without India fails",
          any("India" in p for p in letter_check.code_problems(
              india_letter.replace("India", "home"), company="RetryCo", title="Backend Engineer",
              country="India", sources="Go, MongoDB")))

    # Prompt hygiene: the profile's "What I'm Looking For" and job search rules never reach the letter prompt.
    old_env = os.environ.get("JOBO_PERSONAL_DIR")
    tmp = tempfile.TemporaryDirectory()
    try:
        pdir = Path(tmp.name)
        (pdir / "candidate.json").write_text(json.dumps({"full_name": "Asha Example", "first_name": "Asha",
                                                          "location": "Pune, Maharashtra, India"}), encoding="utf-8")
        os.environ["JOBO_PERSONAL_DIR"] = str(pdir)
        personal.reload()
        profile = """# Introduction

Hi, I'm Asha Example, a backend engineer in Pune, India.

**What I'm Looking For**

My highest priority is a US-based organisation paid in USD. For India-based organisations I want 40 LPA.

**Characteristic Traits**

- Detail-oriented

# Job search criteria

**Hard exclusions:** any India-based role below 40 LPA; no USD means no.

# Experience

Backend Engineer at Example Corp.
"""
        safe = context_loader.get_letter_intro_markdown(profile)
        check("letter intro keeps the factual first paragraph", "Pune, India" in safe)
        check("letter intro drops What I'm Looking For and its pay/nationality text",
              "What I'm Looking For" not in safe and "40 LPA" not in safe and "USD" not in safe
              and "highest priority" not in safe, safe)
        system = prompts.cover_letter_system(
            introduction_markdown=profile,
            resume_latex="\\section{Experience} Example Corp \\& Co -- built Go services.",
        )
        check("letter prompt has no What I'm Looking For / job search criteria / pay or currency text",
              all(x not in system for x in ("What I'm Looking For", "Job search criteria", "40 LPA", "USD", "highest priority")),
              [x for x in ("What I'm Looking For", "Job search criteria", "40 LPA", "USD", "highest priority") if x in system])
        check("letter prompt names the candidate's country and requires the based-in + remote statement",
              "based in India and works remotely from India" in system and "Asha" in system)
        for label, needle in (
            ("prompt requires greeting", "Start with a greeting line"),
            ("prompt requires exact company and title", "Name the company exactly"),
            ("prompt forbids pay/currency", "No pay, salary, CTC, currency"),
            ("prompt forbids automation mention", "never say or hint that this letter or this application was written"),
            ("prompt forbids duration claims", "No duration or frequency claims"),
            ("prompt requires claims tied to right employer/dates", "Tie each result, tool and language to the employer and dates"),
            ("prompt forbids employer nationality claims", "Do not guess or state the company's nationality"),
        ):
            check(label, needle in system, needle)
        check("fact-check prompt names the country and demands source support",
              "strict factual checker" in prompts.letter_check_system() and "based in India" in prompts.letter_check_system())
        check("fact-check user prompt includes letter, sources and posting",
              "Cover letter to check" in prompts.letter_check_user_prompt(letter="L", sources="S", job_bundle="J")
              and "Candidate sources" in prompts.letter_check_user_prompt(letter="L", sources="S", job_bundle="J"))
    finally:
        if old_env is None:
            os.environ.pop("JOBO_PERSONAL_DIR", None)
        else:
            os.environ["JOBO_PERSONAL_DIR"] = old_env
        personal.reload()
        tmp.cleanup()

    # PDF header and no page number (fake pandoc captures the args and the written temp files).
    saved_which, saved_run = pdf.shutil.which, pdf.subprocess.run
    captured = {}

    def fake_which(name):
        return "/fake/pandoc"

    def fake_run(args, **kw):
        captured["args"] = list(args)
        md = Path(args[1]).read_text(encoding="utf-8")
        hdr = Path(args[args.index("--include-in-header") + 1]).read_text(encoding="utf-8")
        captured["md"], captured["hdr"] = md, hdr
        Path(args[args.index("-o") + 1]).write_bytes(b"%PDF-fake")
        return type("CP", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    out_pdf = Path(tempfile.mkdtemp()) / "cover.pdf"
    try:
        pdf.shutil.which, pdf.subprocess.run = fake_which, fake_run
        pdf.cover_to_pdf("Dear hiring team,\n\nBody.", out_pdf)
    finally:
        pdf.shutil.which, pdf.subprocess.run = saved_which, saved_run
    check("PDF document starts with the candidate's name from personal settings",
          captured.get("md", "").startswith("**Alex Example**"), captured.get("md", "")[:80])
    check("PDF contact line comes from personal settings",
          "alex.example@example.com" in captured.get("md", "") and "Springfield, USA" in captured.get("md", ""))
    check("PDF turns page numbering off", "\\pagenumbering{gobble}" in captured.get("hdr", ""), captured.get("hdr"))
    check("PDF passes the header include to pandoc",
          "--include-in-header" in captured.get("args", []))
    check("PDF keeps the letter text after the header", "Dear hiring team" in captured.get("md", ""))
    import shutil as _shutil
    _shutil.rmtree(out_pdf.parent, ignore_errors=True)

    # Runner: code failures retry with the problems named; a fact-check failure retries too;
    # three failures produce no PDF and leave the job queued.
    session, db_path = temp_db()
    art = tempfile.TemporaryDirectory()
    india_tmp2, india_dir2 = india_personal_dir()
    saved = (posting_check.read_employer_page, preflight.check_job_open, runner.pdf,
             runner.llm.generate_structured)
    saved_env = {k: os.environ.get(k) for k in (
        "JOBO_BASE_RESUME_TEX", "JOBO_DEFAULT_RESUME_PDF", "JOBO_ARTIFACTS_DIR",
        "JOBO_TRIAGE_WORKERS", "JOBO_LLM_BACKEND",
        "JOBO_PERSONAL_DIR")}
    calls: list[tuple] = []
    letter_attempts: dict[int, int] = {}
    check_attempts: dict[int, int] = {}
    check_prompts: dict[int, list[str]] = {}
    retry_prompts: dict[int, list[str]] = {}
    code_valid_other = (
        "Dear hiring team,\n\nI am based in USA and work remotely. I am applying for the "
        "Backend Engineer role at RetryCo. I built backend systems."
    )

    def fake_llm_letters(*, system_instruction, user_text, response_model, purpose="scoring"):
        m = re.search(r"job_id:\s*(\d+)", user_text or "")
        jid = int(m.group(1)) if m else -1
        calls.append((response_model.__name__, jid, system_instruction, user_text))
        if response_model is FitDecisionOutput:
            return FitDecisionOutput(fit_score=4, reasoning="ok", highlighted_project_names=[])
        if response_model is CoverLetterOutput:
            n = letter_attempts.get(jid, 0) + 1
            letter_attempts[jid] = n
            if n > 1:
                retry_prompts.setdefault(jid, []).append(user_text or "")
            if jid == 301 and n == 1:
                return CoverLetterOutput(
                    cover_letter="I am excited to apply for this role. I write Python daily."
                )
            if jid == 302 and n == 1:
                return CoverLetterOutput(
                    cover_letter=GOOD_LETTER + " At Initech Example I led the payments platform rebuild."
                )
            if jid == 303:
                return CoverLetterOutput(cover_letter=code_valid_other)
            return CoverLetterOutput(cover_letter=GOOD_LETTER)
        if response_model is CoverLetterCheckOutput:
            n = check_attempts.get(jid, 0) + 1
            check_attempts[jid] = n
            check_prompts.setdefault(jid, []).append(user_text or "")
            if jid == 303 or (jid == 302 and n == 1):
                return CoverLetterCheckOutput(
                    supported=False,
                    problems=["the sources do not mention leading a payments platform rebuild"],
                )
            return CoverLetterCheckOutput(supported=True, problems=[])
        raise AssertionError(response_model)

    posting_check.read_employer_page = lambda url, **kw: (_ for _ in ()).throw(AssertionError("not called"))
    preflight.check_job_open = lambda url, **kw: preflight.PreflightResult(closed=False, reason="open", checked=True)
    runner.pdf = FakePdf
    runner.llm.generate_structured = fake_llm_letters
    os.environ.update(
        JOBO_BASE_RESUME_TEX=str(REPO / "personal.example" / "resume.tex"),
        JOBO_DEFAULT_RESUME_PDF=str(REPO / "personal.example" / "resume.pdf"),
        JOBO_ARTIFACTS_DIR=art.name, JOBO_TRIAGE_WORKERS="2",
    )
    os.environ.pop("JOBO_LLM_BACKEND", None)
    os.environ["JOBO_PERSONAL_DIR"] = str(india_dir2)
    personal.reload()
    try:
        for jid in (301, 302, 303):
            add_job(session, jid, "RetryCo", "Backend Engineer", f"https://www.linkedin.com/jobs/view/{jid}/",
                    source="linkedin", meta={"description_full": "Backend Engineer. Remote role. Build services. " + "x" * 200})
        result = runner.run_module3(session)
        rows = {j.id: j for j in session.query(JobModel).all()}
        check("code-failing letter was retried and the second letter was saved",
              rows[301].module3_cover_pdf_path and Path(rows[301].module3_cover_pdf_path).is_file()
              and letter_attempts.get(301) == 2 and check_attempts.get(301) == 1,
              repr((rows[301].module3_cover_pdf_path, letter_attempts, check_attempts)))
        check("retry prompt for the code failure names the problem",
              any("greeting" in x or "excited" in x or "banned phrase" in x for x in retry_prompts.get(301, [])),
              str(retry_prompts.get(301, []))[:200])
        check("fact-check failure retried with the problem named and the corrected letter saved",
              rows[302].module3_cover_pdf_path and Path(rows[302].module3_cover_pdf_path).is_file()
              and letter_attempts.get(302) == 2 and check_attempts.get(302) == 2
              and "payments platform rebuild" in " ".join(retry_prompts.get(302, [])),
              repr((rows[302].module3_cover_pdf_path, letter_attempts, check_attempts, retry_prompts.get(302, []))))
        check("fact-check prompt carries the letter, the candidate sources and the job posting",
              all(("Cover letter to check" in x and "Candidate sources" in x and "Job posting" in x)
                  for x in check_prompts.get(302, [])),
              str(check_prompts.get(302, []))[:100])
        check("fact-check system prompt is the strict checker",
              any("strict factual checker" in c[2] for c in calls if c[0] == "CoverLetterCheckOutput"))
        check("three failed attempts produce no PDF, keep the job queued and count a failure",
              not rows[303].module3_cover_pdf_path and rows[303].should_apply is True
              and letter_attempts.get(303) == 3 and result.failed == 1
              and any("cover letter failed checks after 3 attempt(s)" in e for e in result.errors),
              repr((rows[303].module3_cover_pdf_path, letter_attempts.get(303), result.failed, result.errors[:2])))
        check("only the two passed letters count as phase 2 work",
              result.phase2_run == 2, str((result.phase2_run, result.phase2_closed)))
        # Old unchecked letter (pre-checks row): triage selects it, clears the old path and
        # regenerates; apply refuses a path without the current check version.
        check("old unchecked letter is treated as missing by the checked-letter gate",
              letter_check.is_checked_metadata(None) and letter_check.is_checked_metadata("{}")
              and not letter_check.is_checked_metadata(json.dumps({"description_full": "x"}))
              and letter_check.is_checked_metadata(json.dumps({"_letter_checked_version": 1})))
        old_job = add_job(session, 304, "RetryCo", "Backend Engineer", "https://www.linkedin.com/jobs/view/304/",
                          source="linkedin", fit_score=4, should_apply=True,
                          paths=("/tmp/r.pdf", "/tmp/old-cover.pdf"),
                          meta={"description_full": "Backend Engineer. Remote role. " + "x" * 200})
        session.commit()
        selected = [j.id for j in m3query.list_jobs_for_module3(session)]
        check("an enriched job with an old unchecked cover path is selected for regeneration",
              304 in selected, str(selected))
        old_job.metadata_json = json.dumps({"description_full": "x", "_letter_checked_version": 1})
        session.commit()
        selected = [j.id for j in m3query.list_jobs_for_module3(session)]
        check("a checked letter is not redone", 304 not in selected, str(selected))
    finally:
        posting_check.read_employer_page, preflight.check_job_open, runner.pdf, \
            runner.llm.generate_structured = saved
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        personal.reload()
        india_tmp2.cleanup()
        session.close()
        os.unlink(db_path)
        art.cleanup()


def main() -> int:
    print("India-fit location rules, closed postings, employer page and cover letter regressions")
    test_location_rules()
    test_employer_pages()
    test_ats_apis()
    test_bundle_and_prompts()
    test_eligibility_guards()
    test_runner_ten_cases()
    test_verdict_helper()
    test_honest_letters()
    total = PASS + FAIL
    print(f"\n{PASS}/{total} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
