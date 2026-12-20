#!/usr/bin/env python
"""Module 2 reads schema.org JobPosting JSON-LD with code first; Ollama is the fallback.

  * module2/jsonld.py finds the JobPosting (any <script type=application/ld+json>,
    top level, list or @graph, @type string or list; broken blocks skipped) and
    maps it to title/company/location/date/employment/salary/experience/description;
  * a page with complete JSON-LD never calls Ollama (module2_model 'jsonld');
    partial JSON-LD runs Ollama and JSON-LD wins where it has a value
    ('jsonld+<model>'); no JSON-LD is the old Ollama-only path; an Ollama failure
    with JSON-LD present still saves the JSON-LD result;
  * `_facts` from JSON-LD feed the prefilter (INR LPA pay, years of experience,
    internship) and replace an older `_facts` on re-enrich;
  * jobfound's page parser uses the same finder (gains @graph / list support).

Fixtures: scripts/fixtures/jsonld/ (anonymized real Lever/Ashby/Greenhouse/LinkedIn
guest pages plus synthetic ones). Offline: no browser, no network, no Ollama, temp
SQLite DB.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
import threading
import queue
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import httpx  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from db.models import Base, JobModel  # noqa: E402
from module2 import jsonld, linkedin_fetch, linkedin_guest, page_fetch  # noqa: E402
from module2 import runner as m2runner  # noqa: E402
from module2.enrichment_schema import EnrichmentOutput  # noqa: E402
from module2.persist import save_enrichment_result  # noqa: E402
from policy import job_filters  # noqa: E402
from sources import jobfound as jf  # noqa: E402

FIX = REPO / "scripts" / "fixtures" / "jsonld"
JF_FIX = REPO / "scripts" / "fixtures" / "jobfound"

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


def parse(name: str) -> "jsonld.StructuredJob | None":
    return jsonld.structured_from_html(fx(name))


def test_find() -> None:
    print("\n[1] find_job_posting")
    found = {n: jsonld.find_job_posting(fx(n)) for n in (
        "lever_posting.html", "ashby_posting.html", "greenhouse_posting.html",
        "linkedin_guest_api.html", "no_jsonld.html", "malformed_only.html",
        "malformed_one_bad.html", "graph_multi.html")}
    check("Lever page has a JobPosting", found["lever_posting.html"] is not None
          and found["lever_posting.html"]["title"] == "Solutions Engineer")
    check("Ashby page has a JobPosting", found["ashby_posting.html"] is not None)
    check("Greenhouse page: none (data is in a script blob, no ld+json)", found["greenhouse_posting.html"] is None)
    check("LinkedIn guest page: none", found["linkedin_guest_api.html"] is None)
    check("page without JSON-LD: none", found["no_jsonld.html"] is None)
    check("only malformed blocks: none, no exception", found["malformed_only.html"] is None)
    check("broken block skipped, valid one used",
          found["malformed_one_bad.html"] is not None and found["malformed_one_bad.html"]["title"] == "Backend Engineer")
    g = found["graph_multi.html"]
    check("JobPosting inside @graph with @type as a list (after WebSite/BreadcrumbList blocks, odd attr case/order)",
          g is not None and g["title"] == "Backend Engineer (graph)", repr(g and g.get("title")))

    html_list = '<script type="application/ld+json">[{"@type":"WebSite"},{"@type":"JobPosting","title":"L"}]</script>'
    check("top-level list", (jsonld.find_job_posting(html_list) or {}).get("title") == "L")
    html_full = '<script type=application/ld+json>{"@type":"https://schema.org/JobPosting","title":"U"}</script>'
    check("unquoted attribute and schema URL type", (jsonld.find_job_posting(html_full) or {}).get("title") == "U")
    raw_nl = '<script type="application/ld+json">{"@type":"JobPosting","title":"N","description":"a\nb\tc"}</script>'
    check("raw newline/tab inside a string tolerated (strict=False)",
          (jsonld.find_job_posting(raw_nl) or {}).get("description") == "a\nb\tc")
    wrapped = '<script type="application/ld+json"><!--\n{"@type":"JobPosting","title":"W"}\n--></script>'
    check("comment-wrapped block", (jsonld.find_job_posting(wrapped) or {}).get("title") == "W")
    two = ('<script type="application/ld+json">{"@type":"JobPosting","title":"first"}</script>'
           '<script type="application/ld+json">{"@type":"JobPosting","title":"second"}</script>')
    check("first JobPosting wins", jsonld.find_job_posting(two)["title"] == "first")
    check("None / empty / junk never raise",
          jsonld.find_job_posting(None) is None and jsonld.find_job_posting("") is None
          and jsonld.find_job_posting("<script type='application/ld+json'>[1, 2, null, \"x\"]</script>") is None)
    check("non-JobPosting type ignored",
          jsonld.find_job_posting('<script type="application/ld+json">{"@type":"Organization"}</script>') is None)


def test_parse() -> None:
    print("\n[2] parse_job_posting mapping")
    lv = parse("lever_posting.html")
    check("Lever: title/company/date", (lv.title, lv.company, lv.date_released)
          == ("Solutions Engineer", "Initech Analytics", "2024-03-22"), repr(lv))
    check("Lever: whole locality string kept, null region/country skipped", lv.location == "Springfield, Northshire", repr(lv.location))
    check("Lever: 'Full-time' -> full-time; no salary/experience",
          (lv.employment_type, lv.salary, lv.salary_lpa, lv.experience) == ("full-time", None, None, None))
    check("Lever: description is text (no tags, no entity noise), complete",
          lv.is_complete() and "<" not in lv.description and "&nbsp;" not in lv.description
          and "The Role" in lv.description and len(lv.description) > 1500)

    ab = parse("ashby_posting.html")
    check("Ashby: company/title/date", (ab.title, ab.company, ab.date_released)
          == ("Software Engineer, Platform", "Globex", "2026-10-05"), repr(ab))
    check("Ashby: two jobLocation Places joined with '; '",
          ab.location == "Springfield, Northshire, United States; Shelbyville, Southshire, United States", repr(ab.location))
    check("Ashby: FULL_TIME -> full-time", ab.employment_type == "full-time")
    check("Ashby: USD salary kept as text, no LPA fact",
          ab.salary == "USD 150,000-230,000 per year" and ab.salary_lpa is None, repr((ab.salary, ab.salary_lpa)))
    check("Ashby: description text keeps paragraphs", ab.is_complete() and "\n" in ab.description and "<p" not in ab.description)

    en = ab.to_enrichment()
    check("to_enrichment: columns", (en.company_name, en.job_title, en.date_released)
          == ("Globex", "Software Engineer, Platform", "2026-10-05"))
    check("to_enrichment: metadata keys", en.job_metadata["employment_type"] == "full-time"
          and en.job_metadata["salary"] == "USD 150,000-230,000 per year" and "remote_hybrid_onsite" not in en.job_metadata
          and "description_full" not in en.job_metadata)
    check("to_enrichment: _facts shape",
          en.job_metadata["_facts"] == {"job_type": "full-time", "categories": [], "salary": None, "experience": None},
          repr(en.job_metadata["_facts"]))

    yr = parse("inr_per_year.html")
    check("INR per year: LPA fact + human text", (yr.salary_lpa, yr.salary) == ("6-8 LPA", "INR 600,000-800,000 per year"), repr(yr))
    check("monthsOfExperience 36 -> '3+ years' in the filter's form",
          (yr.experience, yr.experience_years) == ("3+ years", "3+ years") and job_filters.min_years(yr.experience_years) == 3)
    check("TELECOMMUTE -> remote; applicant locations -> location",
          yr.remote == "remote" and yr.applicant_locations == "India, Karnataka" and yr.location == "Remote (India, Karnataka)",
          repr((yr.remote, yr.applicant_locations, yr.location)))
    check("valid_through date only", yr.valid_through == "2026-12-31")

    mo = parse("inr_per_month.html")
    check("INR per month x12 -> 14.4-18 LPA", mo.salary_lpa == "14.4-18 LPA", repr(mo.salary_lpa))
    check("72 months -> '6+ years'", mo.experience_years == "6+ years")

    es = parse("escaped_description.html")
    plain = parse("malformed_one_bad.html")
    check("entity-escaped description becomes the same text as the plain one",
          es.description == plain.description and "&lt;" not in es.description and "<" not in es.description,
          repr(es.description[:80]))

    pa = parse("partial_posting.html")
    check("partial posting: not complete, missing fields None",
          not pa.is_complete() and pa.company is None and pa.salary is None and pa.title == "Backend Engineer")

    it = parse("internship.html").to_enrichment()
    check("INTERN -> internship job_type fact", it.job_metadata["_facts"]["job_type"] == "internship")

    multi = jsonld.parse_job_posting({"@type": "JobPosting", "employmentType": ["INTERN", "FULL_TIME"]})
    check("internship next to another type is not a drop signal",
          multi.employment_type == "internship, full-time" and "_facts" not in multi.to_enrichment().job_metadata)
    check("INR one-sided range: no LPA fact",
          jsonld.parse_job_posting({"baseSalary": {"currency": "INR", "value": {"minValue": 500000, "unitText": "YEAR"}}}).salary_lpa is None)
    inr = lambda lo, hi, unit="YEAR": jsonld.parse_job_posting(
        {"baseSalary": {"currency": "INR", "value": {"minValue": lo, "maxValue": hi, "unitText": unit}}})
    check("INR '6'-'8' per year (not rupees): text kept, no LPA fact",
          (inr(6, 8).salary_lpa, inr(6, 8).salary) == (None, "INR 6-8 per year"), repr(inr(6, 8)))
    check("INR 8,000-9,000 per month (96k-108k a year, one end under 1 lakh): no LPA fact", inr(8000, 9000, "MONTH").salary_lpa is None)
    check("INR 100,000 per year is the lower bound of a plausible rupee amount",
          inr(100000, 150000).salary_lpa == "1-1.5 LPA")
    huge = 10 ** 400
    try:
        h = inr(huge, huge + 1)
        check("400-digit salary: no crash, no fact", h.salary_lpa is None and h.salary is None, repr(h.salary))
        h2 = jsonld.parse_job_posting({"baseSalary": {"currency": "INR", "value": {"minValue": "1e999", "maxValue": 5, "unitText": "YEAR"}},
                                       "experienceRequirements": {"monthsOfExperience": huge}})
        check("inf / huge experience months: no crash, no fact", h2.salary_lpa is None and h2.experience_years is None)
    except Exception as e:  # noqa: BLE001
        check("400-digit salary: no crash, no fact", False, repr(e))
    inf_both = jsonld.parse_job_posting({"baseSalary": json.loads(
        '{"currency": "INR", "value": {"minValue": 1e999, "maxValue": 1e999, "unitText": "YEAR"}}')})
    check("1e999 at both salary ends: no fact, no text", (inf_both.salary_lpa, inf_both.salary) == (None, None), repr(inf_both.salary))
    big = jsonld.parse_job_posting({"baseSalary": {"currency": "INR", "value": {"minValue": 1e308, "maxValue": 1e308, "unitText": "YEAR"}}})
    check("1e308 yearly INR: over the 10 crore cap, no fact", big.salary_lpa is None, repr(big.salary_lpa))
    big_m = jsonld.parse_job_posting({"baseSalary": {"currency": "INR", "value": {"minValue": 1e308, "maxValue": 1e308, "unitText": "MONTH"}}})
    check("1e308 monthly INR: no fact", big_m.salary_lpa is None)
    check("INR 5 crore a year is still a fact, 11 crore is not",
          inr(40000000, 50000000).salary_lpa == "400-500 LPA" and inr(90000000, 110000000).salary_lpa is None)
    exp = lambda m: jsonld.parse_job_posting({"experienceRequirements": {"monthsOfExperience": m}})
    check("monthsOfExperience 1e308 / 1e999 / 601 / -5: no fact; 600 ok",
          all(exp(m).experience_years is None for m in (1e308, json.loads("1e999"), 601, -5))
          and exp(600).experience_years == "50+ years")
    check("no fact value -> no _facts key at all",
          "_facts" not in jsonld.parse_job_posting({"title": "T", "employmentType": ["INTERN", "FULL_TIME"]}).to_enrichment().job_metadata)
    check("plain-string company and address",
          jsonld.parse_job_posting({"hiringOrganization": "Acme", "jobLocation": {"address": "Pune, India"}}).company == "Acme"
          and jsonld.parse_job_posting({"jobLocation": {"address": "Pune, India"}}).location == "Pune, India")
    check("duplicate address parts and places collapse",
          jsonld.parse_job_posting({"jobLocation": [
              {"address": {"addressLocality": "Pune", "addressRegion": "Pune", "addressCountry": {"name": "India"}}},
              {"address": {"addressLocality": "Pune", "addressRegion": "Pune", "addressCountry": "India"}}]}).location == "Pune, India")
    check("non-ISO datePosted ignored", jsonld.parse_job_posting({"datePosted": "last week"}).date_released is None)
    check("string experience kept raw, no fact when not a years form",
          (lambda j: (j.experience, j.experience_years))(
              jsonld.parse_job_posting({"experienceRequirements": "Strong fundamentals"})) == ("Strong fundamentals", None))


class _Logs(list):
    def __init__(self, name):
        super().__init__()
        import logging
        self._logger = logging.getLogger(name)

        class H(logging.Handler):
            def emit(h, record):
                self.append(record.getMessage())

        self._h = H(level=logging.DEBUG)
        self._prev = self._logger.level
        self._logger.setLevel(logging.DEBUG)
        self._logger.addHandler(self._h)

    def detach(self):
        self._logger.removeHandler(self._h)
        self._logger.setLevel(self._prev)


def _capture(name):
    return _Logs(name)


class _NoMatch:
    first = None  # set below: a locator whose .first is itself and never matches

    def count(self):
        return 0


_NoMatch.first = property(lambda self: self)


class _Page:
    """Fake Playwright page serving saved HTML through content()."""

    url = "https://www.linkedin.com/jobs/view/4000000202/"

    def __init__(self, html=None, content_raises=False):
        self._html, self._raises, self.closed = html, content_raises, False

    def goto(self, *a, **k):
        return type("R", (), {"status": 200})()

    def wait_for_timeout(self, ms):
        pass

    def content(self):
        if self._raises:
            raise RuntimeError("navigating")
        return self._html

    def locator(self, sel):
        raise AssertionError("CSS scrape must not run when JSON-LD is complete")

    def title(self):
        return ""

    def close(self):
        self.closed = True


def test_fetch() -> None:
    print("\n[3] fetch side")
    g = linkedin_guest.parse_guest_posting(fx("linkedin_guest_api.html"))
    check("LinkedIn guest page: fields parse, no JSON-LD (falls to Ollama)",
          g.title == "Senior Software Engineer" and g.company == "Contoso Identity"
          and g.location == "Springfield, Northshire" and len(g.description or "") > 500 and g.structured is None,
          repr((g.title, g.company, g.location, g.structured)))
    lv = linkedin_guest.parse_guest_posting(fx("lever_posting.html"))
    check("guest parser carries JSON-LD when a page has it", lv.structured is not None and lv.structured.is_complete())

    page = _Page(fx("lever_posting.html"))
    ctx = type("C", (), {"new_page": lambda self: page})()
    saved = (linkedin_fetch._linkedin_title_text, linkedin_fetch._linkedin_description_text)
    try:
        out = linkedin_fetch.extract_linkedin_job(ctx, page.url)
        check("complete JSON-LD in the browser page: returned without the CSS scrape or retries",
              out.error is None and out.structured is not None and out.company == "Initech Analytics"
              and out.title == "Solutions Engineer", repr(out.error))
        check("page closed", page.closed)

        part = _Page(fx("partial_posting.html"))
        ctx2 = type("C", (), {"new_page": lambda self: part})()
        part.locator = lambda sel: _NoMatch()
        linkedin_fetch._linkedin_title_text = lambda p: None
        linkedin_fetch._linkedin_company_text = lambda p: "Scraped Co"
        linkedin_fetch._linkedin_location_text = lambda p: "Pune"
        linkedin_fetch._linkedin_description_text = lambda p: None
        out2 = linkedin_fetch.extract_linkedin_job(ctx2, part.url)
        check("partial JSON-LD fills scrape gaps and rides along",
              out2.error is None and out2.title == "Backend Engineer" and out2.company == "Scraped Co"
              and out2.description and out2.structured is not None and not out2.structured.is_complete(), repr(out2))
    finally:
        linkedin_fetch._linkedin_title_text, linkedin_fetch._linkedin_description_text = saved

    # content() failing must not break the old path (fake page of test_enrich_recovery has none).
    check("content() raising -> no JSON-LD, no exception",
          linkedin_fetch._page_structured(_Page(content_raises=True)) is None
          and linkedin_fetch._page_structured(object()) is None)

    def getter(html, status=200):
        return lambda url: httpx.Response(status, text=html, request=httpx.Request("GET", url))

    url = "https://boards.example.com/initech/00000a01"
    r = page_fetch.extract_job_page(url, get=getter(fx("lever_posting.html")))
    check("non-LinkedIn page with JSON-LD: complete, no browser",
          r.error is None and r.structured.is_complete() and r.company == "Initech Analytics")
    r2 = page_fetch.extract_job_page(url, get=getter(fx("no_jsonld.html")))
    check("non-LinkedIn page without JSON-LD: body text for Ollama",
          r2.error is None and r2.structured is None and "Kubernetes" in r2.description
          and r2.title == "Platform Engineer at Hooli Cloud", repr(r2))
    r3 = page_fetch.extract_job_page(url, get=getter("<html><body><div id=root></div></body></html>"))
    check("JS shell page -> empty_page error", r3.error == "empty_page")
    check("404 / 500 / network error",
          page_fetch.extract_job_page(url, get=getter("", 404)).error == "posting_not_found_404"
          and page_fetch.extract_job_page(url, get=getter("", 500)).error == "http_500"
          and page_fetch.extract_job_page(url, get=lambda u: (_ for _ in ()).throw(httpx.ConnectError("down"))).error.startswith("fetch_failed"))
    def getter_at(html, final, status=200):
        return lambda u: httpx.Response(status, text=html, request=httpx.Request("GET", final))

    gh = "https://boards.example.com/acme/jobs/4000000303"
    ok_html = fx("lever_posting.html")
    closed_cases = {
        "board listing with ?error=true (Greenhouse dead id)": "https://boards.example.com/acme?error=true",
        "board listing, different path": "https://boards.example.com/acme",
        "same path with ?error=true": gh + "?error=true",
    }
    for label, final in closed_cases.items():
        check(f"redirect away: {label} -> posting_closed",
              page_fetch.extract_job_page(gh, get=getter_at(ok_html, final)).error == "posting_closed", final)
    for label, final in {"same url": gh, "trailing slash": gh + "/", "tracking query": gh + "?utm_source=x",
                         "http -> https": gh.replace("https", "http"), "deeper path (/apply)": gh + "/apply"}.items():
        r4 = page_fetch.extract_job_page(gh, get=getter_at(ok_html, final))
        check(f"no real redirect: {label} -> read normally", r4.error is None and r4.structured is not None, repr(r4.error))
    cafe = "https://boards.example.com/jobs/caf%C3%A9-1"
    for label, req, final in (
        ("non-ASCII path, final percent-encoded differently", "https://boards.example.com/jobs/café-1", cafe),
        ("non-ASCII path, requested encoded, final raw", cafe, "https://boards.example.com/jobs/café-1"),
        ("space in path (%20 vs +-less raw)", "https://boards.example.com/jobs/a b", "https://boards.example.com/jobs/a%20b"),
        ("request already carried ?error=1", gh + "?error=1", gh + "?error=1"),
    ):
        r7 = page_fetch.extract_job_page(req, get=getter_at(ok_html, final))
        check(f"no redirect: {label} -> not closed", r7.error is None, repr((r7.error, req, final)))
    check("bare ?error= after a redirect -> closed",
          page_fetch.extract_job_page(gh, get=getter_at(ok_html, gh + "?error=")).error == "posting_closed")
    num = "https://boards.example.com/jobs/12"
    check("/jobs/12 -> /jobs/123 is another page -> closed",
          page_fetch.extract_job_page(num, get=getter_at(ok_html, num + "3")).error == "posting_closed")
    check("/jobs/12 -> /jobs/12/apply and /jobs/12/ stay open",
          all(page_fetch.extract_job_page(num, get=getter_at(ok_html, f)).error is None for f in (num + "/apply", num + "/")))
    check("/jobs/12 -> /en/jobs/12 (language prefix) is reported closed (fails safe)",
          page_fetch.extract_job_page(num, get=getter_at(ok_html, "https://boards.example.com/en/jobs/12")).error == "posting_closed")
    check("requested trailing slash vs final without", page_fetch.extract_job_page(
        gh + "/", get=getter_at(ok_html, gh)).error is None)
    plog = _capture("module2.page_fetch")
    page_fetch.extract_job_page(gh, get=getter_at(ok_html, "https://boards.example.com/acme?error=true"))
    page_fetch.extract_job_page(gh, get=getter(" ", 500))
    check("page_fetch logs the fetch, the closed redirect and the HTTP error",
          any("plain fetch starting" in m for m in plog) and any("redirected away" in m for m in plog)
          and any("HTTP 500" in m for m in plog), repr(plog))
    plog.detach()

    utf8 = "<html><body><h1>Zürich – Café</h1><p>" + "Wir bauen Software für Teams. " * 12 + "</p></body></html>"
    rb = httpx.Response(200, content=utf8.encode("utf-8"),
                        headers={"content-type": "text/html; charset=iso-8859-1"}, request=httpx.Request("GET", url))
    r5 = page_fetch.extract_job_page(url, get=lambda u: rb)
    check("UTF-8 bytes served with a charset=iso-8859-1 header decode as UTF-8",
          "Zürich – Café" in (r5.description or "") and "Ã" not in (r5.description or ""), repr((r5.description or "")[:60]))
    latin = httpx.Response(200, content=utf8.replace("–", "-").encode("latin-1"),
                           headers={"content-type": "text/html; charset=iso-8859-1"}, request=httpx.Request("GET", url))
    r6 = page_fetch.extract_job_page(url, get=lambda u: latin)
    check("real latin-1 bytes still decode through the declared charset", "Zürich - Café" in (r6.description or ""), repr(r6.description))
    check("is_linkedin_url", page_fetch.is_linkedin_url("https://www.linkedin.com/jobs/view/1/")
          and page_fetch.is_linkedin_url("https://ie.linkedin.com/jobs/view/1")
          and not page_fetch.is_linkedin_url("https://boards.example.com/?u=linkedin.com")
          and not page_fetch.is_linkedin_url("https://notlinkedin.com/x"))


# ---------------------------------------------------------------------------
# runner / persist against a temp DB with a stubbed Ollama
# ---------------------------------------------------------------------------


class _Db:
    def __init__(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.engine = create_engine(f"sqlite:///{self.path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.factory = sessionmaker(bind=self.engine)
        self.session = self.factory()

    def add(self, jid, url=None, metadata=None, attempted=False):
        now = datetime(2026, 11, 3, 10, 0, 0)
        self.session.add(JobModel(
            id=jid, job_url=url or f"https://www.linkedin.com/jobs/view/{jid}/", applied=False,
            referred_json="[]", first_seen_at=now, last_seen_at=now,
            metadata_json=json.dumps(metadata or {}), module2_attempted=attempted, module4_attempts=0))
        self.session.commit()

    def row(self, jid) -> JobModel:
        self.session.expire_all()
        return self.session.get(JobModel, jid)

    def close(self):
        self.session.close()
        self.engine.dispose()
        os.unlink(self.path)


class _Ollama:
    """Stub for generate_json_enrichment_with_retry."""

    def __init__(self, fail=False, employment_type="contract"):
        self.calls = 0
        self.fail = fail
        self.employment_type = employment_type
        self.last_user = ""

    def __call__(self, system, user):
        self.calls += 1
        self.last_user = user
        if self.fail:
            return None, "ollama down", "raw-preview"
        return EnrichmentOutput(
            company_name="Ollama Co", job_title="Ollama Title", location="Ollama City",
            date_released="2020-01-01",
            job_metadata={"employment_type": self.employment_type, "responsibilities": ["from the model"]},
        ), None, "{}"


def ext_from(name: str) -> linkedin_fetch.ExtractedPageText:
    html = fx(name)
    return page_fetch.extract_job_page(
        "https://boards.example.com/x",
        get=lambda u: httpx.Response(200, text=html, request=httpx.Request("GET", u)))


def run_worker(db: _Db, jid: int, ext, *, dry_run=False) -> m2runner.EnrichResult:
    q: "queue.Queue" = queue.Queue()
    q.put((jid, ext))
    q.put(None)
    res = m2runner.EnrichResult()
    m2runner._worker(0, q, dry_run=dry_run, result=res, lock=threading.Lock())
    return res


def test_runner() -> None:
    print("\n[4] runner merge rules (temp DB, stubbed Ollama)")
    os.environ["OLLAMA_MODEL"] = "stub-model:1b"
    saved_llm, saved_sl = m2runner.generate_json_enrichment_with_retry, m2runner.SessionLocal
    db = _Db()
    m2runner.SessionLocal = db.factory
    try:
        # a. complete JSON-LD: Ollama never called
        llm = _Ollama()
        m2runner.generate_json_enrichment_with_retry = llm
        db.add(1, metadata={"_sources": ["linkedin"]})
        res = run_worker(db, 1, ext_from("ashby_posting.html"))
        r = db.row(1)
        meta = json.loads(r.metadata_json)
        check("complete JSON-LD: Ollama not called", llm.calls == 0)
        check("complete JSON-LD: module2_model = 'jsonld', success counted",
              r.module2_model == "jsonld" and res.succeeded == 1 and res.failed == 0 and r.module2_last_error is None
              and r.module2_enriched_at is not None, repr(r.module2_model))
        check("complete JSON-LD: columns from the page",
              (r.company_name, r.job_title, r.date_released) == (
                  "Globex", "Software Engineer, Platform", datetime(2026, 10, 5)), repr((r.company_name, r.job_title, r.date_released)))
        check("complete JSON-LD: location column", r.location.startswith("Springfield, Northshire"))
        check("complete JSON-LD: metadata has facts, description_full and old _sources",
              meta["employment_type"] == "full-time" and meta["_facts"]["job_type"] == "full-time"
              and meta["_sources"] == ["linkedin"] and "Platform team" in meta["description_full"]
              and len(meta["description_full"]) <= m2runner.FULL_DESCRIPTION_MAX_CHARS + 6, str(list(meta)))

        # b. partial JSON-LD: Ollama runs, JSON-LD wins where present
        llm = _Ollama()
        m2runner.generate_json_enrichment_with_retry = llm
        db.add(2)
        ext = ext_from("partial_posting.html")
        ext.company = "Scraped Co"
        run_worker(db, 2, ext)
        r, meta = db.row(2), json.loads(db.row(2).metadata_json)
        check("partial JSON-LD: Ollama called once", llm.calls == 1)
        check("partial JSON-LD: module2_model = 'jsonld+<model>'", r.module2_model == "jsonld+stub-model:1b", repr(r.module2_model))
        check("partial JSON-LD: JSON-LD title wins, Ollama fills company/location",
              (r.job_title, r.company_name, r.location) == ("Backend Engineer", "Ollama Co", "Ollama City"),
              repr((r.job_title, r.company_name, r.location)))
        check("partial JSON-LD: Ollama's date used only because JSON-LD has none", r.date_released == datetime(2020, 1, 1))
        check("partial JSON-LD: Ollama metadata kept, no _facts when JSON-LD has no fact value, description_full from JSON-LD",
              meta["responsibilities"] == ["from the model"] and "_facts" not in meta
              and meta["description_full"].startswith("About the role"), str(meta)[:300])

        # c. partial JSON-LD with a field both have: JSON-LD overrides Ollama's metadata
        llm = _Ollama()
        m2runner.generate_json_enrichment_with_retry = llm
        db.add(3)
        ext = ext_from("inr_per_year.html")
        ext.structured.description = None  # incomplete on purpose: description missing
        ext.description = "scraped description " * 20
        run_worker(db, 3, ext)
        meta = json.loads(db.row(3).metadata_json)
        check("JSON-LD metadata overrides Ollama's (employment_type) and carries salary",
              llm.calls == 1 and meta["employment_type"] == "full-time" and meta["salary"].startswith("INR")
              and meta["_facts"]["salary"] == "6-8 LPA", str(meta)[:300])

        # c2. all four columns come from JSON-LD when Ollama disagrees on each
        llm = _Ollama()
        m2runner.generate_json_enrichment_with_retry = llm
        db.add(30)
        ext = ext_from("inr_per_year.html")
        ext.structured.description = None
        ext.description = "scraped description " * 20
        run_worker(db, 30, ext)
        r = db.row(30)
        check("partial path: company/title/location/date all from JSON-LD, not Ollama",
              llm.calls == 1 and (r.company_name, r.job_title, r.location, r.date_released) == (
                  "Umbrella Scheduling", "Software Engineer", "Remote (India, Karnataka)", datetime(2026, 11, 2)),
              repr((r.company_name, r.job_title, r.location, r.date_released)))

        # c3. partial JSON-LD without employmentType + Ollama says Internship -> prefilter drops it
        def drops(jid):
            r = db.row(jid)
            return job_filters.drop_reasons(job_filters.facts_from_row(r.job_title, r.metadata_json))

        llm = _Ollama(employment_type="Internship")
        m2runner.generate_json_enrichment_with_retry = llm
        db.add(31)
        run_worker(db, 31, ext_from("partial_posting.html"))
        check("partial JSON-LD without facts + Ollama 'Internship': dropped as internship",
              drops(31) == ["internship"] and "_facts" not in json.loads(db.row(31).metadata_json), repr(drops(31)))
        db.add(32)
        no_type = jsonld.parse_job_posting({
            "@type": "JobPosting", "title": "Backend Engineer", "hiringOrganization": {"name": "Umbrella Scheduling"},
            "baseSalary": {"currency": "INR", "value": {"minValue": 1400000, "maxValue": 1800000, "unitText": "YEAR"}}})
        run_worker(db, 32, linkedin_fetch.ExtractedPageText(
            title="Backend Engineer", description="d" * 300, structured=no_type))
        meta = json.loads(db.row(32).metadata_json)
        check("JSON-LD salary fact present, job_type filled from Ollama's Internship (facts_from_row ignores employment_type once _facts exists)",
              meta["_facts"]["job_type"] == "Internship" and meta["_facts"]["salary"] == "14-18 LPA"
              and drops(32) == ["internship"], repr((meta.get("_facts"), drops(32))))
        # mixed JSON-LD type list (INTERN + FULL_TIME): Ollama must not decide, with or without a salary fact
        for jid, extra in ((34, {}), (35, {"baseSalary": {"currency": "INR", "value": {
                "minValue": 1400000, "maxValue": 1800000, "unitText": "YEAR"}}})):
            llm = _Ollama(employment_type="Internship")
            m2runner.generate_json_enrichment_with_retry = llm
            mixed = jsonld.parse_job_posting({"@type": "JobPosting", "title": "Backend Engineer",
                                              "hiringOrganization": {"name": "Umbrella Scheduling"},
                                              "employmentType": ["INTERN", "FULL_TIME"], **extra})
            db.add(jid)
            run_worker(db, jid, linkedin_fetch.ExtractedPageText(
                title="Backend Engineer", description="d" * 300, structured=mixed))
            mmeta = json.loads(db.row(jid).metadata_json)
            check(f"mixed INTERN+FULL_TIME {'with' if extra else 'without'} an INR salary fact: not dropped, job_type stays unknown",
                  llm.calls == 1 and drops(jid) == [] and mmeta["employment_type"] == "internship, full-time"
                  and (mmeta.get("_facts") or {}).get("job_type") is None, repr((drops(jid), mmeta.get("_facts"))))
        llm = _Ollama(employment_type="Full-time")
        m2runner.generate_json_enrichment_with_retry = llm
        db.add(33)
        run_worker(db, 33, linkedin_fetch.ExtractedPageText(
            title="Backend Engineer", description="d" * 300, structured=no_type))
        check("Ollama 'Full-time' is not turned into a job_type fact",
              json.loads(db.row(33).metadata_json)["_facts"]["job_type"] is None and drops(33) == [])

        # d. no JSON-LD: unchanged Ollama path
        llm = _Ollama()
        m2runner.generate_json_enrichment_with_retry = llm
        db.add(4)
        g = linkedin_guest.parse_guest_posting(fx("linkedin_guest_api.html"))
        ext = linkedin_fetch.ExtractedPageText(
            title=g.title, company=g.company, location=g.location, description=g.description)
        run_worker(db, 4, ext)
        r, meta = db.row(4), json.loads(db.row(4).metadata_json)
        check("no JSON-LD: Ollama called, model name only",
              llm.calls == 1 and r.module2_model == "stub-model:1b", repr(r.module2_model))
        check("no JSON-LD: Ollama values used, scrape would fill gaps only",
              (r.company_name, r.job_title) == ("Ollama Co", "Ollama Title") and "_facts" not in meta
              and meta["description_full"].startswith("Company Description"))
        check("no JSON-LD: prompt carries the scraped text", "Contoso Identity" in llm.last_user)

        # e. Ollama failure
        llm = _Ollama(fail=True)
        m2runner.generate_json_enrichment_with_retry = llm
        db.add(5)
        ext5 = ext_from("partial_posting.html")
        ext5.company = "Scraped Co"  # company from the page scrape counts too
        res = run_worker(db, 5, ext5)
        r = db.row(5)
        check("Ollama down + JSON-LD title/description + scraped company: saved as 'jsonld', not failed",
              llm.calls == 1 and r.module2_model == "jsonld" and res.succeeded == 1 and res.failed == 0
              and r.module2_last_error is None and r.job_title == "Backend Engineer", repr((r.module2_model, r.module2_last_error)))
        db.add(6)
        res = run_worker(db, 6, ext)
        r = db.row(6)
        check("Ollama down + no JSON-LD: job fails as before",
              res.failed == 1 and res.succeeded == 0 and "ollama down" in (r.module2_last_error or "")
              and r.module2_enriched_at is None and r.module2_model is None)
        db.add(9)
        res = run_worker(db, 9, ext_from("partial_posting.html"))
        r = db.row(9)
        check("Ollama down + JSON-LD with title and description but no company anywhere: error saved, not a row",
              res.failed == 1 and res.succeeded == 0 and "ollama down" in (r.module2_last_error or "")
              and r.module2_model is None and r.module2_enriched_at is None and r.module2_attempted)
        db.add(7)
        only_title = linkedin_fetch.ExtractedPageText(title="T", description="d" * 80,
                                                      structured=jsonld.StructuredJob(title="T"))
        res = run_worker(db, 7, only_title)
        check("Ollama down + JSON-LD without a description: job fails", res.failed == 1 and db.row(7).module2_model is None)

        # f. dry run writes nothing
        llm = _Ollama()
        m2runner.generate_json_enrichment_with_retry = llm
        db.add(8)
        res = run_worker(db, 8, ext_from("ashby_posting.html"), dry_run=True)
        check("dry run: counted, nothing persisted", res.succeeded == 1 and db.row(8).module2_model is None
              and db.row(8).company_name is None)
    finally:
        m2runner.generate_json_enrichment_with_retry, m2runner.SessionLocal = saved_llm, saved_sl
        db.close()


def test_run_enrich_end_to_end() -> None:
    print("\n[5] run_enrich: producer dispatch + workers")
    os.environ["OLLAMA_MODEL"] = "stub-model:1b"
    os.environ["JOBO_ENRICH_WORKERS"] = "1"
    os.environ.pop("JOBO_ENRICH_DELAY_MS_MAX", None)
    saved = (m2runner.generate_json_enrichment_with_retry, m2runner.SessionLocal,
             m2runner.playwright_browser_context, m2runner.extract_linkedin_job, m2runner.extract_job_page)
    db = _Db()
    llm = _Ollama()
    calls = {"linkedin": [], "page": []}
    g = linkedin_guest.parse_guest_posting(fx("linkedin_guest_api.html"))

    def li(ctx, url):
        calls["linkedin"].append(url)
        return linkedin_fetch.ExtractedPageText(title=g.title, company=g.company, location=g.location, description=g.description)

    def pg(url):
        calls["page"].append(url)
        return ext_from("lever_posting.html")

    @contextlib.contextmanager
    def fake_ctx():
        yield object()

    try:
        m2runner.generate_json_enrichment_with_retry, m2runner.SessionLocal = llm, db.factory
        m2runner.playwright_browser_context, m2runner.extract_linkedin_job, m2runner.extract_job_page = fake_ctx, li, pg
        db.add(1)
        db.add(2, url="https://boards.example.com/initech/00000a01")
        result = m2runner.run_enrich(db.session)
        check("both rows enriched", (result.attempted, result.succeeded, result.failed) == (2, 2, 0), repr(result))
        check("LinkedIn row went to the browser, other URL to the plain fetch",
              calls["linkedin"] == ["https://www.linkedin.com/jobs/view/1/"]
              and calls["page"] == ["https://boards.example.com/initech/00000a01"])
        check("only the page without JSON-LD used Ollama", llm.calls == 1)
        check("module2_model per row", (db.row(1).module2_model, db.row(2).module2_model) == ("stub-model:1b", "jsonld"),
              repr((db.row(1).module2_model, db.row(2).module2_model)))
        check("JSON-LD row stays re-enrichable (not a 'pre-enriched' source)",
              not __import__("module2.query", fromlist=["x"]).is_pre_enriched(db.row(2)))
    finally:
        (m2runner.generate_json_enrichment_with_retry, m2runner.SessionLocal,
         m2runner.playwright_browser_context, m2runner.extract_linkedin_job, m2runner.extract_job_page) = saved
        db.close()


def test_batch_robustness() -> None:
    print("\n[5b] one bad row does not stop the batch; browser only for LinkedIn rows; log prefix")
    os.environ["OLLAMA_MODEL"] = "stub-model:1b"
    os.environ["JOBO_ENRICH_WORKERS"] = "1"
    saved = (m2runner.generate_json_enrichment_with_retry, m2runner.SessionLocal,
             m2runner.playwright_browser_context, m2runner.extract_linkedin_job, m2runner.extract_job_page)
    db = _Db()
    g = linkedin_guest.parse_guest_posting(fx("linkedin_guest_api.html"))

    @contextlib.contextmanager
    def fake_ctx():
        yield object()

    def li(ctx, url):
        return linkedin_fetch.ExtractedPageText(title=g.title, company=g.company, location=g.location, description=g.description)

    try:
        m2runner.generate_json_enrichment_with_retry, m2runner.SessionLocal = _Ollama(), db.factory
        m2runner.playwright_browser_context, m2runner.extract_linkedin_job = fake_ctx, li
        # the REAL page fetch (no network is reached for a malformed URL), a stubbed browser
        m2runner.extract_job_page = saved[4]
        db.add(1, url="http://[bad/x")  # urlsplit raises ValueError
        db.add(2, url="http://example.com:abc/")  # httpx raises InvalidURL
        db.add(3)  # good LinkedIn row after the bad ones
        result = m2runner.run_enrich(db.session)
        check("malformed URLs fail their own rows only; the good row after them is enriched",
              (result.attempted, result.succeeded, result.failed) == (3, 1, 2) and db.row(3).module2_model == "stub-model:1b",
              repr(result))
        for jid in (1, 2):
            r = db.row(jid)
            check(f"bad row {jid}: marked attempted, error saved, not enriched",
                  r.module2_attempted and "scrape: fetch_failed" in (r.module2_last_error or "") and r.module2_enriched_at is None,
                  repr(r.module2_last_error))

        # LinkedIn rows: an extractor that raises (browser died) stops the run like main
        # did, and the rows from there on stay un-attempted for the next run
        seen = []

        def li_dies_at_3(ctx, url):
            seen.append(url)
            if len(seen) == 3:
                raise RuntimeError("browser has been closed")
            return li(ctx, url)

        m2runner.extract_linkedin_job = li_dies_at_3
        m2runner.playwright_browser_context = fake_ctx
        for jid in range(20, 26):
            db.add(jid, url=f"https://www.linkedin.com/jobs/view/{jid}/")
        result = m2runner.run_enrich(db.session)
        attempted = [jid for jid in range(20, 26) if db.row(jid).module2_attempted]
        check("LinkedIn extractor raising at row 3 of 6: rows 1-2 saved, rows 3-6 NOT marked attempted",
              attempted == [20, 21] and len(seen) == 3 and not any(db.row(j).module2_last_error for j in range(22, 26)),
              repr((attempted, len(seen))))
        m2runner.extract_linkedin_job = li
        # a malformed non-LinkedIn URL in the middle of LinkedIn rows still fails only itself
        db.add(40, url="https://www.linkedin.com/jobs/view/40/")
        db.add(41, url="http://[bad/x")
        db.add(42, url="https://www.linkedin.com/jobs/view/42/")
        m2runner.run_enrich(db.session, job_id=None)
        check("malformed URL between LinkedIn rows: only its own row fails",
              db.row(40).module2_enriched_at is not None and db.row(42).module2_enriched_at is not None
              and "fetch_failed" in (db.row(41).module2_last_error or "") and db.row(41).module2_attempted)
        db.add(43, url="https://boards.example.com/boom")

        def page_boom(url):
            raise RuntimeError("parser exploded")

        m2runner.extract_job_page = page_boom
        m2runner.run_enrich(db.session)
        check("unexpected error in the plain fetch fails only that row",
              "fetch_failed: parser exploded" in (db.row(43).module2_last_error or "") and db.row(43).module2_attempted)
        m2runner.extract_job_page = saved[4]

        # a batch with no LinkedIn row never opens the browser
        def boom():
            raise AssertionError("playwright must not open for a batch without LinkedIn rows")

        m2runner.playwright_browser_context = boom
        m2runner.extract_job_page = lambda url: ext_from("lever_posting.html")
        db.add(10, url="https://boards.example.com/a")
        db.add(11, url="https://boards.example.com/b")
        result = m2runner.run_enrich(db.session, job_id=None)
        check("only non-LinkedIn rows: browser never opened, rows enriched from JSON-LD",
              result.succeeded == 2 and result.failed == 0 and db.row(10).module2_model == "jsonld", repr(result))
        check("a malformed URL alone does not start the browser either", m2runner._is_linkedin("http://[bad/x") is False)
    finally:
        (m2runner.generate_json_enrichment_with_retry, m2runner.SessionLocal,
         m2runner.playwright_browser_context, m2runner.extract_linkedin_job, m2runner.extract_job_page) = saved
        db.close()

    # the worker hands its "[wN] job_id=N" prefix to build_enrichment
    db = _Db()
    prefixes = []
    real_build = m2runner.build_enrichment
    m2runner.build_enrichment = lambda ext, log_prefix="": (prefixes.append(log_prefix), real_build(ext, log_prefix))[1]
    saved_sl = m2runner.SessionLocal
    try:
        m2runner.SessionLocal = db.factory
        m2runner.generate_json_enrichment_with_retry = _Ollama()
        db.add(17)
        run_worker(db, 17, ext_from("partial_posting.html"))
    finally:
        m2runner.build_enrichment, m2runner.SessionLocal = real_build, saved_sl
        m2runner.generate_json_enrichment_with_retry = saved[0]
        db.close()
    check("worker passes '[w0] job_id=17' into build_enrichment", prefixes == ["[w0] job_id=17"], repr(prefixes))
    wl = _capture("module2.runner")
    db = _Db()
    try:
        m2runner.SessionLocal = db.factory
        m2runner.generate_json_enrichment_with_retry = _Ollama(fail=True)
        db.add(18)
        run_worker(db, 18, ext_from("no_jsonld.html"))
    finally:
        m2runner.SessionLocal = saved_sl
        m2runner.generate_json_enrichment_with_retry = saved[0]
        wl.detach()
        db.close()
    check("a worker-run Ollama failure is logged with its own prefix",
          any(m.startswith("[w0] job_id=18 Ollama failed") for m in wl), repr(wl))

    logs = _capture("module2.runner")
    try:
        m2runner.generate_json_enrichment_with_retry = _Ollama(fail=True)
        m2runner.build_enrichment(ext_from("no_jsonld.html"), log_prefix="[w2] job_id=17")
        m2runner.generate_json_enrichment_with_retry = _Ollama()
        m2runner.build_enrichment(ext_from("no_jsonld.html"), log_prefix="[w2] job_id=17")
    finally:
        m2runner.generate_json_enrichment_with_retry = saved[0]
        logs.detach()
    check("build_enrichment log lines carry the caller's prefix",
          any(m.startswith("[w2] job_id=17 Ollama enrichment starting") for m in logs)
          and any(m.startswith("[w2] job_id=17 Ollama failed") for m in logs), repr(logs))


def test_facts_and_prefilter() -> None:
    print("\n[6] _facts -> prefilter, and _facts replacement/removal on re-enrich")
    db = _Db()
    try:
        def saved_row(jid, name):
            db.add(jid)
            en = parse(name).to_enrichment()
            save_enrichment_result(db.session, db.row(jid), enrichment=en, model_name="jsonld")
            r = db.row(jid)
            return r, job_filters.drop_reasons(job_filters.facts_from_row(r.job_title, r.metadata_json))

        r, reasons = saved_row(1, "inr_per_year.html")
        check("INR 6-8 LPA -> low_pay drop", reasons == ["low_pay"], repr(reasons))
        r, reasons = saved_row(2, "inr_per_month.html")
        check("72 months -> too_senior drop (pay 14.4-18 LPA kept)", reasons == ["too_senior"], repr(reasons))
        r, reasons = saved_row(3, "ashby_posting.html")
        check("USD salary -> not dropped", reasons == [], repr(reasons))
        r, reasons = saved_row(4, "internship.html")
        check("INTERN employment type -> internship drop", reasons == ["internship"], repr(reasons))

        # re-enrich: new _facts replace old; other bookkeeping stays; no new _facts keeps old
        db.add(5, metadata={"_sources": ["linkedin", "gmail"], "_jobfound": {"id": "x"},
                            "_facts": {"job_type": None, "categories": ["Sales"], "salary": "1-2 LPA", "experience": None}})
        save_enrichment_result(db.session, db.row(5), enrichment=parse("ashby_posting.html").to_enrichment(), model_name="jsonld")
        meta = json.loads(db.row(5).metadata_json)
        check("fresh _facts replace the old ones", meta["_facts"] == {
            "job_type": "full-time", "categories": [], "salary": None, "experience": None}, repr(meta["_facts"]))
        check("other old '_' keys kept", meta["_sources"] == ["linkedin", "gmail"] and meta["_jobfound"] == {"id": "x"})
        save_enrichment_result(db.session, db.row(5), enrichment=EnrichmentOutput(job_metadata={"a": 1}), model_name="m")
        meta = json.loads(db.row(5).metadata_json)
        check("re-enrich without _facts of its own REMOVES the old _facts; other '_' keys stay",
              "_facts" not in meta and meta["a"] == 1 and meta["_sources"] == ["linkedin", "gmail"]
              and meta["_jobfound"] == {"id": "x"}, repr(meta))

        # row first read from JSON-LD as an internship, later re-enriched by Ollama as full-time
        db.add(6)
        save_enrichment_result(db.session, db.row(6), enrichment=parse("internship.html").to_enrichment(), model_name="jsonld")
        r = db.row(6)
        first = job_filters.drop_reasons(job_filters.facts_from_row(r.job_title, r.metadata_json))
        llm = _Ollama(employment_type="Full-time")
        saved = (m2runner.generate_json_enrichment_with_retry, m2runner.SessionLocal)
        m2runner.generate_json_enrichment_with_retry, m2runner.SessionLocal = llm, db.factory
        try:
            ext = linkedin_fetch.ExtractedPageText(title="Backend Engineering Intern", company="Umbrella Scheduling",
                                                   location="Pune", description="d" * 300)
            run_worker(db, 6, ext)
        finally:
            m2runner.generate_json_enrichment_with_retry, m2runner.SessionLocal = saved
        r = db.row(6)
        again = job_filters.drop_reasons(job_filters.facts_from_row(r.job_title, r.metadata_json))
        check("INTERN from JSON-LD, then Ollama 'Full-time' on re-enrich: no longer dropped as internship",
              first == ["internship"] and again == [] and "_facts" not in json.loads(r.metadata_json)
              and r.module2_model == "stub-model:1b", repr((first, again, r.module2_model)))
    finally:
        db.close()


def test_jobfound() -> None:
    print("\n[7] jobfound page parser uses the shared finder")
    ident = {"identifier": {"@type": "PropertyValue", "name": "Jobfound", "value": "f00d0000000000000099"}}
    posting = jsonld.find_job_posting(fx("graph_multi.html"))
    graph_page = ("<html><head><script type=\"application/ld+json\">"
                  + json.dumps({"@context": "https://schema.org", "@graph": [
                      {"@type": "WebSite", "name": "Jobfound"}, dict(posting, **ident, **{
                          "baseSalary": {"currency": "INR", "value": {"minValue": 1400000, "maxValue": 1800000, "unitText": "YEAR"}},
                          "experienceRequirements": {"monthsOfExperience": 30},
                          "jobLocation": [posting["jobLocation"], {"address": {"addressLocality": "Pune", "addressCountry": "IN"}}]})]})
                  + "</script></head><body></body></html>")
    p = jf.parse_job_page(graph_page, "https://jobfound.org/job/x")
    check("JobPosting inside @graph (type list) parses", (p.id, p.title, p.company) == (
        "f00d0000000000000099", "Backend Engineer (graph)", "Umbrella Scheduling"), repr((p.id, p.title, p.company)))
    check("JSON-LD fills Job Type / Salary / Experience labels",
          "Job Type: full-time" in p.labels and "Salary: 14-18 LPA" in p.labels and "Experience: 2.5+ years" in p.labels,
          repr(p.labels))
    check("list-valued jobLocation (old parser saw none)", p.location == "Springfield, Northshire, IN; Pune, IN", repr(p.location))
    check("jobfound's html_to_text is the shared one", jf.html_to_text is jsonld.html_to_text)

    page_gap = (JF_FIX / "page_gap.html").read_text()
    m = re.search(r'(<script type="application/ld\+json">)(\{"@context": "https://schema.org/", "@type": "JobPosting".*?)(</script>)', page_gap, re.S)
    ld = json.loads(m.group(2))
    ld["baseSalary"] = {"currency": "USD", "value": {"minValue": 90000, "maxValue": 120000, "unitText": "YEAR"}}
    ld["employmentType"] = "INTERN"
    page = page_gap.replace(m.group(2), json.dumps(ld))
    p2 = jf.parse_job_page(page, "https://jobfound.org/job/y")
    check("initialJob payload still wins over JSON-LD (salary, job type)",
          "Salary: 12-16 LPA" in p2.labels and "Job Type: Full-time" in p2.labels
          and not any("USD" in lb or "intern" in lb.lower() for lb in p2.labels), repr(p2.labels))


def main() -> int:
    print("module 2 JSON-LD enrichment")
    test_find()
    test_parse()
    test_fetch()
    test_runner()
    test_run_enrich_end_to_end()
    test_batch_robustness()
    test_facts_and_prefilter()
    test_jobfound()
    total = PASS + FAIL
    print(f"\n{PASS}/{total} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
