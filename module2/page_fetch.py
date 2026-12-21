"""Read a job page that is not on LinkedIn (a company job board) without a browser.

Today every row module 1 creates is a LinkedIn link, so this is the path for
the company job boards planned as sources: one plain GET (no cookies, no
login), then the page's schema.org JobPosting JSON-LD if it has one, otherwise
the visible text of the page for the Ollama step.
"""

from __future__ import annotations

import logging
import re
from typing import Callable, Optional
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
from bs4 import BeautifulSoup

from module2.jsonld import StructuredJob, html_to_text, structured_from_html
from module2.linkedin_fetch import ExtractedPageText

logger = logging.getLogger(__name__)

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0 Safari/537.36"
)
MIN_BODY_CHARS = 200  # less visible text than this is a JS shell or an error page
MAX_BODY_CHARS = 20_000  # bounds the Ollama prompt for long pages


def is_linkedin_url(job_url: str) -> bool:
    host = (urlsplit(job_url or "").hostname or "").lower()
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def _http_get(url: str, *, timeout: float = 20.0) -> httpx.Response:
    return httpx.get(
        url,
        headers={"User-Agent": _USER_AGENT},
        timeout=timeout,
        follow_redirects=True,
    )


def _page_text_and_title(page_html: str) -> tuple[str, Optional[str]]:
    soup = BeautifulSoup(page_html, "html.parser")
    title = None
    og = soup.find("meta", attrs={"property": "og:title"})
    if og and og.get("content"):
        title = re.sub(r"\s+", " ", og["content"]).strip() or None
    if not title and soup.title and soup.title.string:
        title = re.sub(r"\s+", " ", soup.title.string).strip() or None
    for tag in soup(["script", "style", "noscript", "template", "nav", "header", "footer", "svg"]):
        tag.decompose()
    body = soup.body or soup
    return html_to_text(str(body))[:MAX_BODY_CHARS], title


def _final_url(r: httpx.Response, requested: str) -> str:
    try:
        return str(r.url)
    except RuntimeError:  # a response built without its request (tests)
        return requested


def _redirected_away(requested: str, final: str) -> bool:
    """True when the GET ended on a different page: another path, or an ``error=`` query.

    Greenhouse answers a dead job id with the board listing (200, ``?error=true``).
    A legitimate cross-path redirect (a careers link forwarding to an ATS) is reported
    closed too: it fails safe, revisit when company-board sources land.
    """
    req, fin = urlsplit(requested), urlsplit(final)
    if "error" in parse_qs(fin.query, keep_blank_values=True) and "error" not in parse_qs(
        req.query, keep_blank_values=True
    ):
        return True
    # Whole path segments, percent-decoded: /jobs/12 -> /jobs/123 is another page, and the
    # requested segments must appear in order as a prefix of the final path (/apply may follow).
    rs = [x for x in unquote(req.path).split("/") if x]
    fs = [x for x in unquote(fin.path).split("/") if x]
    return bool(rs) and fs[: len(rs)] != rs


def _decode(r: httpx.Response) -> str:
    """UTF-8 when the bytes are valid UTF-8 (job boards lie about charset), else httpx's guess."""
    try:
        return r.content.decode("utf-8")
    except UnicodeDecodeError:
        return r.text


def extract_job_page(
    job_url: str, *, get: Callable[[str], httpx.Response] = _http_get
) -> ExtractedPageText:
    """JSON-LD fields when the page has a JobPosting, else the page text; ``error`` on failure."""
    logger.info(f"plain fetch starting url={job_url}")
    try:
        r = get(job_url)
    except httpx.HTTPError as e:
        logger.warning(f"plain fetch failed url={job_url}: {e}")
        return ExtractedPageText(error=f"fetch_failed: {e}")
    if r.status_code == 404:
        logger.warning(f"plain fetch: 404 url={job_url}")
        return ExtractedPageText(error="posting_not_found_404")
    if r.status_code != 200:
        logger.warning(f"plain fetch: HTTP {r.status_code} url={job_url}")
        return ExtractedPageText(error=f"http_{r.status_code}")
    final = _final_url(r, job_url)
    if _redirected_away(job_url, final):
        logger.warning(f"plain fetch: redirected away, posting closed url={job_url} -> {final}")
        return ExtractedPageText(error="posting_closed")

    body = _decode(r)
    sj: Optional[StructuredJob] = structured_from_html(body)
    text, page_title = _page_text_and_title(body)
    description = (sj.description if sj and sj.description else None) or text
    if len(description or "") < MIN_BODY_CHARS and not (sj and sj.is_complete()):
        logger.warning(f"plain fetch: page has no readable posting url={job_url}")
        return ExtractedPageText(error="empty_page", structured=sj)
    return ExtractedPageText(
        title=(sj.title if sj else None) or page_title,
        company=sj.company if sj else None,
        location=sj.location if sj else None,
        description=description,
        structured=sj,
    )
