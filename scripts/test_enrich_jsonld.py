#!/usr/bin/env python
"""Module 2 reads job pages with code: schema.org JobPosting JSON-LD first, then the page itself.

  * module2/jsonld.py finds the JobPosting (any <script type=application/ld+json>,
    top level, list or @graph, @type string or list; broken blocks skipped) and
    maps it to title/company/location/date/employment/salary/experience/description;
  * JSON-LD wins field by field, the scraped fields fill the rest, and
    module2_model records which was used ('jsonld', 'scrape', 'jsonld+scrape');
  * LinkedIn's "Employment type" job criterion is copied verbatim (so the
    prefilter still drops internships), and no date is taken from a page that
    only says "3 weeks ago";
  * `_facts` from JSON-LD feed the prefilter (INR LPA pay, years of experience,
    internship) and replace an older `_facts` on re-enrich;
  * one bad row fails only itself; a dead browser stops the run;
  * jobfound's page parser uses the same finder (gains @graph / list support).

Fixtures: scripts/fixtures/jsonld/ (anonymized real Lever/Ashby/Greenhouse/LinkedIn
guest pages plus synthetic ones) and linkedin_public_view_intern.html. Offline: no
browser, no network, temp SQLite DB.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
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
    check("INR per month x12 -> 26.4-30 LPA", mo.salary_lpa == "26.4-30 LPA", repr(mo.salary_lpa))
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
    check("LinkedIn guest page: fields and the employment-type criterion parse, no JSON-LD",
          g.title == "Senior Software Engineer" and g.company == "Contoso Identity"
          and g.location == "Springfield, Northshire" and len(g.description or "") > 500 and g.structured is None
          and g.employment_type == "Full-time",
          repr((g.title, g.company, g.location, g.structured)))
    lv = linkedin_guest.parse_guest_posting(fx("lever_posting.html"))
    check("guest parser carries JSON-LD when a page has it", lv.structured is not None and lv.structured.is_complete())

    page = _Page(fx("lever_posting.html"))
    ctx = type("C", (), {"new_page": lambda self: page})()
    readers = ("_linkedin_title_text", "_linkedin_company_text", "_linkedin_location_text",
               "_linkedin_description_text")
    saved = [getattr(linkedin_fetch, n) for n in readers]
    try:
        out = linkedin_fetch.extract_linkedin_job(linkedin_fetch.JobTab(ctx), page.url)
        check("complete JSON-LD in the browser page: returned without the CSS scrape or retries",
              out.error is None and out.structured is not None and out.company == "Initech Analytics"
              and out.title == "Solutions Engineer", repr(out.error))
        check("the tab is left open for the next job", not page.closed)

        part = _Page(fx("partial_posting.html"))
        ctx2 = type("C", (), {"new_page": lambda self: part})()
        part.locator = lambda sel: _NoMatch()
        linkedin_fetch._linkedin_title_text = lambda p: None
        linkedin_fetch._linkedin_company_text = lambda p: "Scraped Co"
        linkedin_fetch._linkedin_location_text = lambda p: "Pune"
        linkedin_fetch._linkedin_description_text = lambda p: None
        out2 = linkedin_fetch.extract_linkedin_job(linkedin_fetch.JobTab(ctx2), part.url)
        check("partial JSON-LD fills scrape gaps and rides along",
              out2.error is None and out2.title == "Backend Engineer" and out2.company == "Scraped Co"
              and out2.description and out2.structured is not None and not out2.structured.is_complete(), repr(out2))
    finally:
        for n, fn in zip(readers, saved):
            setattr(linkedin_fetch, n, fn)

    # content() failing must not break the old path (fake page of test_enrich_recovery has none).
    check("content() raising -> no JSON-LD or criteria, no exception",
          linkedin_fetch._page_facts(_Page(content_raises=True)) == (None, None)
          and linkedin_fetch._page_facts(object()) == (None, None))

    def getter(html, status=200):
        return lambda url: httpx.Response(status, text=html, request=httpx.Request("GET", url))

    url = "https://boards.example.com/initech/00000a01"
    r = page_fetch.extract_job_page(url, get=getter(fx("lever_posting.html")))
    check("non-LinkedIn page with JSON-LD: complete, no browser",
          r.error is None and r.structured.is_complete() and r.company == "Initech Analytics")
    r2 = page_fetch.extract_job_page(url, get=getter(fx("no_jsonld.html")))
    check("non-LinkedIn page without JSON-LD: body text",
          r2.error is None and r2.structured is None and "Kubernetes" in r2.description
          and r2.title == "Platform Engineer at Hooli Cloud", repr(r2))
    r3 = page_fetch.extract_job_page(url, get=getter("<html><body><div id=root></div></body></html>"))
    check("JS shell page -> empty_page error", r3.error == "empty_page")
    check("404 / 410 are posting_closed with evidence; 500 / network error are not closed",
          page_fetch.extract_job_page(url, get=getter("", 404)).error
          == "posting_closed: employer page answered HTTP 404"
          and page_fetch.extract_job_page(url, get=getter("", 410)).error
          == "posting_closed: employer page answered HTTP 410"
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
    check("redirect away with ?error=true is a second sign -> posting_closed",
          page_fetch.extract_job_page(gh, get=getter_at(
              ok_html, "https://boards.example.com/acme?error=true")).error.startswith("posting_closed:"))
    check("redirect to a general careers page alone -> redirected_away, NOT closed",
          page_fetch.extract_job_page(gh, get=getter_at(
              ok_html, "https://boards.example.com/acme")).error == "redirected_away")
    check("redirect to a general careers page that says the job is filled -> posting_closed",
          page_fetch.extract_job_page(gh, get=getter_at(
              ok_html.replace("</body>", "<p>This position has been filled.</p></body>"),
              "https://boards.example.com/acme")).error.startswith("posting_closed:"))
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
          page_fetch.extract_job_page(gh, get=getter_at(ok_html, gh + "?error=")).error.startswith("posting_closed:"))
    num = "https://boards.example.com/jobs/12"
    check("/jobs/12 -> /jobs/123 is another page without a second sign -> not closed",
          page_fetch.extract_job_page(num, get=getter_at(ok_html, num + "3")).error == "redirected_away")
    check("/jobs/12 -> /jobs/12/apply and /jobs/12/ stay open",
          all(page_fetch.extract_job_page(num, get=getter_at(ok_html, f)).error is None for f in (num + "/apply", num + "/")))
    check("/jobs/12 -> /en/jobs/12 (language prefix) alone is redirected_away, not closed",
          page_fetch.extract_job_page(num, get=getter_at(ok_html, "https://boards.example.com/en/jobs/12")).error == "redirected_away")
    check("requested trailing slash vs final without", page_fetch.extract_job_page(
        gh + "/", get=getter_at(ok_html, gh)).error is None)
    plog = _capture("module2.page_fetch")
    page_fetch.extract_job_page(gh, get=getter_at(ok_html, "https://boards.example.com/acme"))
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
# what the page said -> the saved row
# ---------------------------------------------------------------------------


def test_criteria() -> None:
    print("\n[3b] LinkedIn's job criteria and posting date")
    view = (REPO / "scripts" / "fixtures" / "linkedin_public_view_intern.html").read_text(encoding="utf-8")
    g = linkedin_guest.parse_guest_posting(view)
    check("public view page: 'Employment type' verbatim, not the seniority entry above it",
          g.employment_type == "Internship", repr(g.employment_type))

    def criteria(html):
        return linkedin_guest.parse_guest_posting(html).employment_type

    item = ('<li class="description__job-criteria-item">'
            '<h3 class="description__job-criteria-subheader">{}</h3>'
            '<span class="description__job-criteria-text">{}</span></li>')
    check("no criteria list, or no employment-type entry: None",
          criteria("<p>This is a full-time internship.</p>") is None
          and criteria(item.format("Seniority level", "Internship")) is None)

    page = _Page(view)
    page.locator = lambda sel: _NoMatch()
    names = ("_linkedin_title_text", "_linkedin_company_text", "_linkedin_location_text",
             "_linkedin_description_text")
    saved = [getattr(linkedin_fetch, n) for n in names]
    for n, value in zip(names, ("Backend Developer", "Scraped Co", "Pune", "x" * 300)):
        setattr(linkedin_fetch, n, lambda p, value=value: value)
    try:
        ctx = type("C", (), {"new_page": lambda self: page})()
        out = linkedin_fetch.extract_linkedin_job(linkedin_fetch.JobTab(ctx), page.url)
    finally:
        for n, fn in zip(names, saved):
            setattr(linkedin_fetch, n, fn)
    check("browser read carries the criterion", out.error is None and out.employment_type == "Internship", repr(out))
    _, read_by = m2runner.build_enrichment(out)
    check("dates on other jobs' cards are not this job's posting date",
          "datetime=" in view and m2runner.build_enrichment(out)[0].date_released is None and read_by == "scrape")

    filled = linkedin_fetch._fill_from_guest(
        "https://www.linkedin.com/jobs/view/1/", "T", None, None, None, fetch=lambda u: g)
    check("guest fallback supplies the criterion when the browser page had none",
          filled.employment_type == "Internship", repr(filled))

    # the browser saw the criteria list but no location, and the guest page has no list
    bare = linkedin_guest.GuestPosting(title="T", company="C", location="Pune", description="d" * 300)
    saved = [getattr(linkedin_fetch, n) for n in names], linkedin_guest.fetch_guest_posting
    for n, value in zip(names, ("Backend Developer", "Scraped Co", None, "x" * 300)):
        setattr(linkedin_fetch, n, lambda p, value=value: value)
    linkedin_guest.fetch_guest_posting = lambda url: bare
    try:
        out = linkedin_fetch.extract_linkedin_job(
            linkedin_fetch.JobTab(type("C", (), {"new_page": lambda self: page})()), page.url)
    finally:
        for n, fn in zip(names, saved[0]):
            setattr(linkedin_fetch, n, fn)
        linkedin_guest.fetch_guest_posting = saved[1]
    check("the browser's criterion survives the guest fallback",
          out.error is None and out.location == "Pune" and out.employment_type == "Internship", repr(out))

    both = _Page(fx("lever_posting.html") + view[view.index('<ul class="description__job-criteria-list">'):])
    out = linkedin_fetch.extract_linkedin_job(linkedin_fetch.JobTab(type("C", (), {"new_page": lambda self: both})()), both.url)
    check("a page with complete JSON-LD still carries the criterion",
          out.structured is not None and out.employment_type == "Internship", repr(out.employment_type))

    real_first = linkedin_fetch._first_text
    linkedin_fetch._first_text = lambda p, sels: "Pune, Maharashtra, India · 3 weeks ago · Over 100 applicants"
    try:
        place = linkedin_fetch._linkedin_location_text(object())
    finally:
        linkedin_fetch._first_text = real_first
    check("the logged-in metadata line is cut to the place", place == "Pune, Maharashtra, India", repr(place))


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

    def meta(self, jid) -> dict:
        return json.loads(self.row(jid).metadata_json)

    def drops(self, jid) -> list[str]:
        r = self.row(jid)
        return job_filters.drop_reasons(job_filters.facts_from_row(r.job_title, r.metadata_json))

    def close(self):
        self.session.close()
        self.engine.dispose()
        os.unlink(self.path)


def ext_from(name: str) -> linkedin_fetch.ExtractedPageText:
    html = fx(name)
    return page_fetch.extract_job_page(
        "https://boards.example.com/x",
        get=lambda u: httpx.Response(200, text=html, request=httpx.Request("GET", u)))


def ext_guest(**overrides) -> linkedin_fetch.ExtractedPageText:
    g = linkedin_guest.parse_guest_posting(fx("linkedin_guest_api.html"))
    fields = dict(title=g.title, company=g.company, location=g.location, description=g.description,
                  employment_type=g.employment_type)
    return linkedin_fetch.ExtractedPageText(**{**fields, **overrides})


@contextlib.contextmanager
def stubbed(*, linkedin=None, page=None, browser=None):
    """run_enrich with the browser and the two readers replaced."""
    names = ("playwright_browser_context", "extract_linkedin_job", "extract_job_page")
    saved = [getattr(m2runner, n) for n in names]
    m2runner.playwright_browser_context = browser or (lambda: contextlib.nullcontext(object()))
    m2runner.extract_linkedin_job = linkedin or saved[1]
    m2runner.extract_job_page = page or saved[2]
    try:
        yield
    finally:
        for n, value in zip(names, saved):
            setattr(m2runner, n, value)


def run_one(db: _Db, jid: int, ext, *, dry_run=False) -> m2runner.EnrichResult:
    with stubbed(linkedin=lambda ctx, url: ext, page=lambda url: ext):
        return m2runner.run_enrich(db.session, job_id=jid, force=True, dry_run=dry_run)


def test_runner() -> None:
    print("\n[4] what is saved (temp DB)")
    db = _Db()
    try:
        # a. complete JSON-LD
        db.add(1, metadata={"_sources": ["linkedin"]})
        res = run_one(db, 1, ext_from("ashby_posting.html"))
        r, meta = db.row(1), db.meta(1)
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

        # b. partial JSON-LD: the page fills the gaps
        db.add(2)
        ext = ext_from("partial_posting.html")
        ext.company, ext.location = "Scraped Co", "Pune"
        run_one(db, 2, ext)
        r, meta = db.row(2), db.meta(2)
        check("partial JSON-LD: module2_model = 'jsonld+scrape'", r.module2_model == "jsonld+scrape", repr(r.module2_model))
        check("partial JSON-LD: JSON-LD title, scraped company/location, no date",
              (r.job_title, r.company_name, r.location, r.date_released) == ("Backend Engineer", "Scraped Co", "Pune", None),
              repr((r.job_title, r.company_name, r.location, r.date_released)))
        check("partial JSON-LD: description_full from JSON-LD, no _facts without a fact value",
              "_facts" not in meta and meta["description_full"].startswith("About the role"), str(meta)[:300])

        # c. both have every field: JSON-LD wins each one
        db.add(3)
        ext = ext_from("inr_per_year.html")
        ext.title, ext.company, ext.location = "Scraped Title", "Scraped Co", "Scraped City"
        ext.description, ext.employment_type = "scraped description " * 20, "Internship"
        run_one(db, 3, ext)
        r, meta = db.row(3), db.meta(3)
        check("JSON-LD wins company/title/location/date over the scraped fields",
              (r.company_name, r.job_title, r.location, r.date_released) == (
                  "Umbrella Scheduling", "Software Engineer", "Remote (India, Karnataka)", datetime(2026, 11, 2)),
              repr((r.company_name, r.job_title, r.location, r.date_released)))
        check("... and description and employment type; nothing came from the page: 'jsonld'",
              "scraped description" not in meta["description_full"] and meta["employment_type"] == "full-time"
              and db.drops(3) == ["low_pay"] and r.module2_model == "jsonld", repr((r.module2_model, db.drops(3))))

        # d. no JSON-LD (the usual LinkedIn row): exactly what was read, nothing else
        db.add(4, metadata={"_sources": ["linkedin"]})
        res = run_one(db, 4, ext_guest())
        r, meta = db.row(4), db.meta(4)
        check("no JSON-LD: 'scrape', columns from the page",
              res.succeeded == 1 and r.module2_model == "scrape"
              and (r.company_name, r.job_title, r.location) == ("Contoso Identity", "Senior Software Engineer", "Springfield, Northshire"),
              repr((r.module2_model, r.company_name, r.job_title, r.location)))
        check("no JSON-LD: metadata is the description, the employment type and jobo's own keys",
              sorted(meta) == ["_sources", "description_full", "employment_type"] and meta["employment_type"] == "Full-time"
              and meta["description_full"] == ext_guest().description.strip() and r.date_released is None, str(sorted(meta)))
        db.add(5)
        run_one(db, 5, ext_guest(structured=jsonld.StructuredJob()))
        check("an empty JobPosting block contributed nothing: 'scrape'", db.row(5).module2_model == "scrape")

        # e. a field nobody has is left empty; the row is still enriched
        db.add(9)
        res = run_one(db, 9, ext_from("partial_posting.html"))
        r = db.row(9)
        check("no company anywhere: still saved, column empty",
              res.succeeded == 1 and r.company_name is None and r.module2_enriched_at is not None, repr(r.company_name))

        # f. internships: LinkedIn's criterion, with and without JSON-LD facts
        db.add(31)
        run_one(db, 31, ext_guest(employment_type="Internship"))
        check("criterion 'Internship' drops the row although the title says nothing",
              db.drops(31) == ["internship"] and db.meta(31)["employment_type"] == "Internship", repr(db.drops(31)))
        salaried = {"@type": "JobPosting", "title": "Backend Engineer", "hiringOrganization": {"name": "Umbrella Scheduling"},
                    "baseSalary": {"currency": "INR", "value": {"minValue": 2600000, "maxValue": 3200000, "unitText": "YEAR"}}}
        db.add(32)
        run_one(db, 32, ext_guest(employment_type="Internship", structured=jsonld.parse_job_posting(salaried)))
        meta = db.meta(32)
        check("JSON-LD salary fact without a type: job_type filled from the criterion, row dropped",
              meta["_facts"]["job_type"] == "Internship" and meta["_facts"]["salary"] == "26-32 LPA"
              and db.drops(32) == ["internship"] and db.row(32).module2_model == "jsonld+scrape",
              repr((meta.get("_facts"), db.drops(32))))
        db.add(33)
        run_one(db, 33, ext_guest(employment_type="Full-time", structured=jsonld.parse_job_posting(salaried)))
        check("criterion 'Full-time' is not turned into a job_type fact",
              db.meta(33)["_facts"]["job_type"] is None and db.drops(33) == [])
        # mixed JSON-LD type list (INTERN + FULL_TIME): the page criterion must not decide
        for jid, extra in ((34, {}), (35, {"baseSalary": salaried["baseSalary"]})):
            mixed = jsonld.parse_job_posting({"@type": "JobPosting", "title": "Backend Engineer",
                                              "employmentType": ["INTERN", "FULL_TIME"], **extra})
            db.add(jid)
            run_one(db, jid, ext_guest(employment_type="Internship", structured=mixed))
            mmeta = db.meta(jid)
            check(f"mixed INTERN+FULL_TIME {'with' if extra else 'without'} an INR salary fact: not dropped",
                  db.drops(jid) == [] and mmeta["employment_type"] == "internship, full-time"
                  and (mmeta.get("_facts") or {}).get("job_type") is None, repr((db.drops(jid), mmeta)))

        # g. scrape failure and dry run
        db.add(7)
        res = run_one(db, 7, linkedin_fetch.ExtractedPageText(error="posting_closed"))
        r = db.row(7)
        check("page error: counted failed, saved on the row",
              res.failed == 1 and res.succeeded == 0 and r.module2_last_error == "scrape: posting_closed"
              and r.module2_attempted and r.module2_enriched_at is None and r.module2_model is None)
        db.add(8)
        res = run_one(db, 8, ext_from("ashby_posting.html"), dry_run=True)
        check("dry run: counted, nothing persisted", res.succeeded == 1 and db.row(8).module2_model is None
              and db.row(8).company_name is None and not db.row(8).module2_attempted)
    finally:
        db.close()


def test_run_enrich_end_to_end() -> None:
    print("\n[5] run_enrich: browser for LinkedIn, plain fetch for the rest")
    os.environ.pop("JOBO_ENRICH_DELAY_MS_MAX", None)
    db = _Db()
    calls = {"linkedin": [], "page": []}

    def li(ctx, url):
        calls["linkedin"].append(url)
        return ext_guest()

    def pg(url):
        calls["page"].append(url)
        return ext_from("lever_posting.html")

    try:
        db.add(1)
        db.add(2, url="https://boards.example.com/initech/00000a01")
        with stubbed(linkedin=li, page=pg):
            result = m2runner.run_enrich(db.session)
        check("both rows enriched", (result.attempted, result.succeeded, result.failed) == (2, 2, 0), repr(result))
        check("LinkedIn row went to the browser, other URL to the plain fetch",
              calls["linkedin"] == ["https://www.linkedin.com/jobs/view/1/"]
              and calls["page"] == ["https://boards.example.com/initech/00000a01"])
        check("module2_model per row", (db.row(1).module2_model, db.row(2).module2_model) == ("scrape", "jsonld"),
              repr((db.row(1).module2_model, db.row(2).module2_model)))
        check("JSON-LD row stays re-enrichable (not a 'pre-enriched' source)",
              not __import__("module2.query", fromlist=["x"]).is_pre_enriched(db.row(2)))
    finally:
        db.close()


def test_batch_robustness() -> None:
    print("\n[5b] one bad row does not stop the batch; browser only for LinkedIn rows")
    db = _Db()

    def li(ctx, url):
        return ext_guest()

    try:
        db.add(1, url="http://[bad/x")  # urlsplit raises ValueError
        db.add(2, url="http://example.com:abc/")  # httpx raises InvalidURL
        db.add(3)  # good LinkedIn row after the bad ones
        # the REAL page fetch (no network is reached for a malformed URL), a stubbed browser
        with stubbed(linkedin=li):
            result = m2runner.run_enrich(db.session)
        check("malformed URLs fail their own rows only; the good row after them is enriched",
              (result.attempted, result.succeeded, result.failed) == (3, 1, 2) and db.row(3).module2_model == "scrape",
              repr(result))
        for jid in (1, 2):
            r = db.row(jid)
            check(f"bad row {jid}: marked attempted, error saved, not enriched",
                  r.module2_attempted and "scrape: fetch_failed" in (r.module2_last_error or "") and r.module2_enriched_at is None,
                  repr(r.module2_last_error))

        # LinkedIn rows: an extractor that raises (browser died) stops the run, and the
        # rows from there on stay un-attempted for the next run
        seen = []

        def li_dies_at_3(ctx, url):
            seen.append(url)
            if len(seen) == 3:
                raise RuntimeError("browser has been closed")
            return li(ctx, url)

        for jid in range(20, 26):
            db.add(jid)
        try:
            with stubbed(linkedin=li_dies_at_3):
                m2runner.run_enrich(db.session)
            stopped = False
        except RuntimeError:
            stopped = True
        attempted = [jid for jid in range(20, 26) if db.row(jid).module2_attempted]
        check("browser dies at row 3 of 6: run raises, rows 1-2 saved, rows 3-6 NOT marked attempted",
              stopped and attempted == [20, 21] and len(seen) == 3
              and not any(db.row(j).module2_last_error for j in range(22, 26)), repr((stopped, attempted, len(seen))))

        def page_boom(url):
            raise RuntimeError("parser exploded")

        db.add(43, url="https://boards.example.com/boom")
        with stubbed(linkedin=li, page=page_boom):
            m2runner.run_enrich(db.session)
        check("unexpected error in the plain fetch fails only that row",
              "fetch_failed: parser exploded" in (db.row(43).module2_last_error or "") and db.row(43).module2_attempted)

        # a row that cannot be saved is rolled back and left for the next run; the rest go on
        real_save = m2runner.save_enrichment_result

        def save(session, job, **kw):
            if job.id == 51:
                job.job_title = "half written"
                raise RuntimeError("disk says no")
            return real_save(session, job, **kw)

        for jid in (50, 51, 52):
            db.add(jid)
        m2runner.save_enrichment_result = save
        try:
            with stubbed(linkedin=li):
                result = m2runner.run_enrich(db.session)
        finally:
            m2runner.save_enrichment_result = real_save
        check("unsaveable row counted failed, its neighbours saved",
              (result.attempted, result.succeeded, result.failed) == (3, 2, 1)
              and db.row(50).module2_enriched_at and db.row(52).module2_enriched_at
              and "job_id=51 not saved" in result.errors[0], repr(result))
        r = db.row(51)
        check("... rolled back and still pending", not r.module2_attempted and r.job_title is None, repr(r.job_title))

        # a batch with no LinkedIn row never opens the browser
        def boom():
            raise AssertionError("playwright must not open for a batch without LinkedIn rows")

        db.add(10, url="https://boards.example.com/a")
        db.add(11, url="https://boards.example.com/b")
        with stubbed(page=lambda url: ext_from("lever_posting.html"), browser=boom):
            result = m2runner.run_enrich(db.session, job_id=10)
            result2 = m2runner.run_enrich(db.session, job_id=11)
        check("only non-LinkedIn rows: browser never opened, rows enriched from JSON-LD",
              result.succeeded == 1 and result2.succeeded == 1 and db.row(10).module2_model == "jsonld", repr(result))
        check("a malformed URL alone does not start the browser either", m2runner._is_linkedin("http://[bad/x") is False)
    finally:
        db.close()


def test_facts_and_prefilter() -> None:
    print("\n[6] _facts -> prefilter, and _facts replacement/removal on re-enrich")
    db = _Db()
    try:
        def saved_row(jid, name):
            db.add(jid)
            en = parse(name).to_enrichment()
            save_enrichment_result(db.session, db.row(jid), enrichment=en, model_name="jsonld")
            return db.drops(jid)

        reasons = saved_row(1, "inr_per_year.html")
        check("INR 6-8 LPA -> low_pay drop", reasons == ["low_pay"], repr(reasons))
        reasons = saved_row(2, "inr_per_month.html")
        check("72 months -> too_senior drop (pay 26.4-30 LPA kept)", reasons == ["too_senior"], repr(reasons))
        reasons = saved_row(3, "ashby_posting.html")
        check("USD salary -> not dropped", reasons == [], repr(reasons))
        reasons = saved_row(4, "internship.html")
        check("INTERN employment type -> internship drop", reasons == ["internship"], repr(reasons))

        # re-enrich: new _facts replace old; other bookkeeping stays; no new _facts keeps old
        db.add(5, metadata={"_sources": ["linkedin", "gmail"], "_jobfound": {"id": "x"},
                            "_facts": {"job_type": None, "categories": ["Sales"], "salary": "1-2 LPA", "experience": None}})
        save_enrichment_result(db.session, db.row(5), enrichment=parse("ashby_posting.html").to_enrichment(), model_name="jsonld")
        meta = db.meta(5)
        check("fresh _facts replace the old ones", meta["_facts"] == {
            "job_type": "full-time", "categories": [], "salary": None, "experience": None}, repr(meta["_facts"]))
        check("other old '_' keys kept", meta["_sources"] == ["linkedin", "gmail"] and meta["_jobfound"] == {"id": "x"})
        save_enrichment_result(db.session, db.row(5), enrichment=EnrichmentOutput(job_metadata={"a": 1}), model_name="m")
        meta = db.meta(5)
        check("re-enrich without _facts of its own REMOVES the old _facts; other '_' keys stay",
              "_facts" not in meta and meta["a"] == 1 and meta["_sources"] == ["linkedin", "gmail"]
              and meta["_jobfound"] == {"id": "x"}, repr(meta))

        # row first read from JSON-LD as an internship, later re-enriched from a full-time page
        db.add(6)
        save_enrichment_result(db.session, db.row(6), enrichment=parse("internship.html").to_enrichment(), model_name="jsonld")
        first = db.drops(6)
        run_one(db, 6, ext_guest(title="Backend Engineering", employment_type="Full-time"))
        r = db.row(6)
        check("re-enrich from a page without JSON-LD removes the old internship _facts",
              first == ["internship"] and "_facts" not in db.meta(6) and db.meta(6)["employment_type"] == "Full-time",
              repr((first, db.meta(6))))

        # a row saved by the earlier model-based step: old label, old free-form keys
        db.add(7, metadata={"employment_type": "Internship", "responsibilities": ["ship"], "description_full": "d"},
               attempted=True)
        old = db.row(7)
        old.module2_model, old.module2_enriched_at = "some-model:3b", datetime(2026, 10, 1)
        db.session.commit()
        check("old row still reads: prefilter drops it, enrich leaves it alone",
              db.drops(7) == ["internship"]
              and 7 not in [j.id for j in m2runner.list_jobs_for_enrichment(db.session)])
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
          "Salary: 28-36 LPA" in p2.labels and "Job Type: Full-time" in p2.labels
          and not any("USD" in lb or "intern" in lb.lower() for lb in p2.labels), repr(p2.labels))


def main() -> int:
    print("module 2 JSON-LD enrichment")
    test_find()
    test_parse()
    test_fetch()
    test_criteria()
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
