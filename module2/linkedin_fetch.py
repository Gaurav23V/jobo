import logging
import os
import random
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, Optional
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

from module2.jsonld import StructuredJob, structured_from_html
from module2.linkedin_guest import criteria_employment_type
from module2.title_check import is_site_text, title_from_page_title
from policy import host, quiet_browser, work_mode

logger = logging.getLogger(__name__)

_SCRAPE_COMPLETE_MAX_ATTEMPTS = 3
# Milliseconds to wait on the same page before attempt 2 and attempt 3 (lazy-loaded content).
_SCRAPE_RETRY_DELAYS_MS = (5_000, 10_000)

# Node 22+ emits DEP0169 for legacy `url.parse()`; Playwright's Node driver still hits that
# path. Child processes inherit NODE_OPTIONS (see node --disable-warning=).
_NODE_DEP0169_FLAG = "--disable-warning=DEP0169"


def _suppress_node_dep0169_for_playwright() -> None:
    cur = os.environ.get("NODE_OPTIONS", "").strip()
    parts = cur.split() if cur else []
    if _NODE_DEP0169_FLAG in parts:
        return
    os.environ["NODE_OPTIONS"] = " ".join([*parts, _NODE_DEP0169_FLAG])


@dataclass
class ExtractedPageText:
    """What code read from a job posting page: plain-text fields plus any JSON-LD it embeds."""

    title: Optional[str] = None
    company: Optional[str] = None
    location: Optional[str] = None
    description: Optional[str] = None
    error: Optional[str] = None
    # Parsed schema.org JobPosting from the page HTML, when it has one (module2/jsonld.py).
    structured: Optional[StructuredJob] = None
    # LinkedIn's "Employment type" job criterion, verbatim; None on pages without it.
    employment_type: Optional[str] = None
    # LinkedIn's own work-mode label near the title (Remote / Hybrid / On-site);
    # None when the signed-in page has none (signed out, unreadable, other layout).
    work_mode: Optional[str] = None


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name, "").lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    return default


def maybe_perform_linkedin_login(context: BrowserContext) -> None:
    """Vanilla launch only: sign in if email/password env vars are set."""
    email = (os.environ.get("JOBO_LINKEDIN_EMAIL") or "").strip()
    password = (os.environ.get("JOBO_LINKEDIN_PASSWORD") or "").strip()
    if not email or not password:
        return

    page = context.new_page()
    try:
        page.goto(
            "https://www.linkedin.com/login",
            wait_until="domcontentloaded",
            timeout=45_000,
        )
        if "/feed" in page.url:
            logger.info("LinkedIn session already active (feed URL).")
            return
        page.fill('input[name="session_key"]', email)
        page.fill('input[name="session_password"]', password)
        page.click('button[type="submit"]')
        page.wait_for_load_state("domcontentloaded", timeout=45_000)
        logger.info("LinkedIn login form submitted (check for 2FA/CAPTCHA manually if needed).")
    finally:
        page.close()


def _first_text(page: Page, selectors: list[str], timeout: float = 3_000, reject=None) -> Optional[str]:
    for sel in selectors:
        loc = page.locator(sel).first
        try:
            if loc.count() == 0:
                continue
            t = loc.inner_text(timeout=timeout)
            t = re.sub(r"\s+", " ", t).strip()
            if t and not (reject and reject(t)):
                return t
        except Exception:
            continue
    return None


def _expand_show_more(page: Page) -> None:
    """Click 'Show more' buttons that clamp long descriptions (public + logged-in layouts)."""
    for handle in (
        lambda: page.locator("button.show-more-less-html__button").first,
        lambda: page.get_by_role("button", name=re.compile("show more", re.I)).first,
    ):
        try:
            btn = handle()
            if btn.count() and btn.is_visible():
                btn.click(timeout=2_000)
                page.wait_for_timeout(500)
        except Exception:
            continue


def _linkedin_description_text(page: Page) -> Optional[str]:
    _expand_show_more(page)
    selectors = [
        ".show-more-less-html__markup",  # public job view
        '[data-testid="expandable-text-box"]',
        ".jobs-description-content__text",
        ".jobs-description__content",
        "[class*='job-details-about-the-job']",
        "article.jobs-description",
    ]
    for sel in selectors:
        loc = page.locator(sel).first
        try:
            if loc.count() == 0:
                continue
            t = loc.inner_text(timeout=5_000)
            t = t.strip()
            if len(t) > 50:
                return t
        except Exception:
            continue
    return None


def _linkedin_title_text(page: Page) -> Optional[str]:
    """Verified row, then legacy h1/classes, then new top-card ``data-display-contents`` title,
    then the role in the page's <title>. A sign-up box heading ("Join LinkedIn") is never a title."""
    found = _first_text(
        page,
        [
            'p:has([aria-label="Verified job"])',
            "main h1",
            "h1",
            ".job-details-jobs-unified-top-card__job-title",
            "[data-test-job-card-title]",
            'main [data-display-contents="true"] > p',
        ],
        reject=is_site_text,
    )
    if found:
        return found
    try:
        return title_from_page_title(page.title())
    except Exception:
        return None


def _linkedin_company_text(page: Page) -> Optional[str]:
    """Company name link in top card; avoid hashed BEM-only classes."""
    selectors = [
        ".job-details-jobs-unified-top-card__company-name a",
        "a[data-tracking-control-name='public_jobs_topcard-org-name']",
        'a[href*="linkedin.com/company/"][href*="/life"]',
        'main a[href*="linkedin.com/company/"]',
        'a[href*="linkedin.com/company/"]',
        ".job-details-jobs-unified-top-card__company-name",
        ".topcard__org-name-link",  # public job view
    ]
    for sel in selectors:
        loc = page.locator(sel).first
        try:
            if loc.count() == 0:
                continue
            t = loc.inner_text(timeout=3_000)
            t = re.sub(r"\s+", " ", t).strip()
            if t and len(t) < 200:
                return t
        except Exception:
            continue
    return None


def _location_from_page_title(page: Page) -> Optional[str]:
    """Public pages embed location in <title>: 'Title at Company — City, Region | LinkedIn Jobs'."""
    try:
        t = page.title() or ""
    except Exception:
        return None
    m = re.search(r"\s+[—–-]\s+(.+?)\s+\|\s*LinkedIn", t)
    if not m:
        return None
    loc = re.sub(r"\s+", " ", m.group(1)).strip()
    return loc or None


def _linkedin_location_text(page: Page) -> Optional[str]:
    """Location from top metadata line 'Place · time ago · applicants' or legacy bullets."""
    t = _first_text(
        page,
        [
            ".job-details-jobs-unified-top-card__bullet",
            ".job-details-jobs-unified-top-card__primary-description-container",
            ".sub-nav-cta__meta-text",  # public job view
            ".topcard__flavor-meta",  # public job view (alternate)
        ],
    )
    if t:
        # The logged-in line is "Place · 3 weeks ago · 100 applicants": keep the place.
        place = t.split("·")[0].strip()
        if place:
            return place

    try:
        cands = page.locator("p").filter(
            has_text=re.compile(r"ago|applicant", re.IGNORECASE)
        )
        n = min(cands.count(), 40)
        for i in range(n):
            try:
                raw = cands.nth(i).inner_text(timeout=2_000)
            except Exception:
                continue
            raw = re.sub(r"\s+", " ", raw).strip()
            if "·" not in raw:
                continue
            part = raw.split("·")[0].strip()
            if part and len(part) > 2 and not part.lower().startswith("http"):
                return part
    except Exception:
        pass

    return _location_from_page_title(page)


def _scrape_field_present(value: Optional[str]) -> bool:
    return bool(value and str(value).strip())


def _missing_scrape_fields(
    title: Optional[str],
    company: Optional[str],
    location: Optional[str],
    description: Optional[str],
) -> list[str]:
    """Stable order: title, company, location, description."""
    missing: list[str] = []
    if not _scrape_field_present(title):
        missing.append("title")
    if not _scrape_field_present(company):
        missing.append("company")
    if not _scrape_field_present(location):
        missing.append("location")
    if not _scrape_field_present(description):
        missing.append("description")
    return missing


def _page_work_mode(page: Page) -> Optional[str]:
    """The job's own work-mode label from the rendered page (shared JS), or None."""
    try:
        raw = page.evaluate(work_mode.WORK_MODE_JS)
    except Exception:
        return None
    return work_mode.normalize_label(raw) or None


def _page_facts(page: Page) -> tuple[Optional[StructuredJob], Optional[str]]:
    """(JSON-LD JobPosting, employment-type criterion) from the rendered HTML.

    Either is None when the page does not carry it or the HTML is unreadable.
    """
    try:
        html = page.content()
        return (
            structured_from_html(html),
            criteria_employment_type(BeautifulSoup(html, "html.parser")),
        )
    except Exception:
        return None, None


def _from_structured(
    sj: StructuredJob,
    employment_type: Optional[str] = None,
    work_mode_label: Optional[str] = None,
) -> ExtractedPageText:
    return ExtractedPageText(
        title=sj.title,
        company=sj.company,
        location=sj.location,
        description=sj.description,
        structured=sj,
        employment_type=employment_type,
        work_mode=work_mode_label,
    )


def _fill_from_guest(
    job_url: str,
    title: Optional[str],
    company: Optional[str],
    location: Optional[str],
    description: Optional[str],
    *,
    fetch=None,
    structured: Optional[StructuredJob] = None,
    employment_type: Optional[str] = None,
    work_mode_label: Optional[str] = None,
) -> Optional[ExtractedPageText]:
    """Complete a partial browser scrape from LinkedIn's guest endpoint.

    Returns a complete ExtractedPageText, a `posting_closed` error when the
    guest page says the job no longer takes applications, or None when the
    guest page cannot fill the gap either (the caller keeps its own error).
    """
    if fetch is None:
        from module2.linkedin_guest import fetch_guest_posting as fetch
    guest = fetch(job_url)
    if guest is None:
        return None
    if guest.closed:
        logger.info("LinkedIn guest page says closed url=%s", job_url)
        return ExtractedPageText(
            error='posting_closed: LinkedIn says "no longer accepting applications"'
        )
    structured = getattr(guest, "structured", None) or structured
    merged = dict(
        title=title if _scrape_field_present(title) else (
            None if is_site_text(guest.title) else guest.title),
        company=company if _scrape_field_present(company) else guest.company,
        location=location if _scrape_field_present(location) else guest.location,
        description=description if _scrape_field_present(description) else guest.description,
    )
    still = _missing_scrape_fields(**merged)
    if still:
        logger.info("LinkedIn guest page also missing %s url=%s", ",".join(still), job_url)
        return None
    logger.info("LinkedIn scrape completed from the guest page url=%s", job_url)
    return ExtractedPageText(
        **merged,
        structured=structured,
        employment_type=employment_type or getattr(guest, "employment_type", None),
        # The guest page has no signed-in label: only the signed-in page's label carries.
        work_mode=work_mode_label,
    )


def _background_page(context: BrowserContext) -> Optional[Page]:
    """A new tab that does not bring an already open browser window forward."""
    try:
        cdp = context.new_cdp_session(context.pages[0])
        # Without its context id the tab would open outside this (not the default) context.
        own = cdp.send("Target.getTargetInfo")["targetInfo"].get("browserContextId")
        target = {"url": "about:blank", "background": True}
        if own:
            target["browserContextId"] = own
        with context.expect_page(timeout=10_000) as opened:
            cdp.send("Target.createTarget", target)
        page = opened.value
        cdp.detach()
        return page
    except Exception as e:
        logger.debug("Could not open a background tab: %s", e)
        return None


def _answer_dialog(dialog) -> None:
    # A page that asks "leave this site?" must let us leave: the next job needs the tab.
    if dialog.type == "beforeunload":
        dialog.accept()
    else:
        dialog.dismiss()


class JobTab:
    """The one browser tab an enrich run reads its LinkedIn jobs in.

    A new page per job is a new window on macOS, and a new window takes the focus.
    ``blank()`` hands the tab out empty: nothing of the job before is left in it,
    so a job whose page does not load can never be read from the previous one.
    """

    def __init__(self, context: Optional[BrowserContext]) -> None:
        self.context = context
        self.page: Optional[Page] = None

    def blank(self) -> Page:
        """Raises when no tab can be opened (the browser is gone): the run stops there."""
        old = self.page
        if old is not None:
            if self._emptied(old):
                return old
            logger.warning("The enrich tab cannot be reused; opening another.")
        # Open before closing: a browser must not be left without a page.
        self.page = self._open()
        self._close(old)
        return self.page

    @staticmethod
    def _emptied(page: Page) -> bool:
        # A tab keeps these across pages; a new one (as each job had) starts without.
        # wait_for_function, not evaluate: it gives up on a hung or crashed tab.
        try:
            if not page.is_closed():
                page.wait_for_function(
                    "() => { window.name = ''; sessionStorage.clear(); return true; }",
                    timeout=3_000, polling=50,
                )
        except Exception as e:  # about:blank below decides whether the tab still works
            logger.debug("Could not clear the tab's storage: %s", e)
        for _ in range(3):
            try:
                if page.is_closed():
                    break
                page.goto("about:blank", timeout=15_000)
                if page.url == "about:blank":
                    return True
            except Exception as e:
                # After a failed load, Chrome's error page can still be arriving and
                # interrupts this navigation: give it a moment and ask again.
                logger.debug("about:blank did not load: %s", e)
                try:
                    page.wait_for_timeout(500)
                except Exception:
                    break
        return False

    def _open(self) -> Page:
        page = None
        if quiet_browser.enabled() and getattr(self.context, "pages", None):
            page = _background_page(self.context)
        if page is None:
            page = self.context.new_page()
        if hasattr(page, "on"):
            page.on("dialog", _answer_dialog)
            page.on("popup", self._close)
        return page

    @staticmethod
    def _close(page: Optional[Page]) -> None:
        if page is None:
            return
        try:
            page.close()
        except Exception as e:
            logger.debug("Could not close a tab: %s", e)

    def close(self) -> None:
        self._close(self.page)
        self.page = None


def _closed_page_phrase(page: Page) -> Optional[str]:
    """LinkedIn's closed-posting wording on the rendered page, if present."""
    try:
        raw = page.content()
    except Exception:
        return None
    from module2 import posting_check

    return posting_check.linkedin_closed_phrase(raw)


def _left_the_job_page(url: str) -> bool:
    """A linkedin.com address that is not a job listing."""
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    return (host == "linkedin.com" or host.endswith(".linkedin.com")) and "/jobs/view/" not in parts.path


def extract_linkedin_job(tab: JobTab, job_url: str) -> ExtractedPageText:
    page = tab.blank()
    try:
        resp = page.goto(job_url, wait_until="domcontentloaded", timeout=90_000)
        page.wait_for_timeout(2_500)

        u = page.url.lower()
        if "login" in u and "jobs/view" not in u:
            return ExtractedPageText(error="redirected_to_login")
        if "challenge" in u or "checkpoint" in u:
            return ExtractedPageText(error="linkedin_checkpoint_or_challenge")

        # Dead postings: LinkedIn's closed wording (also on a 404 page), an expired-job
        # redirect, or a plain 404. Closed wording is recorded as posting_closed with the
        # evidence, apart from a bare posting_not_found_404.
        closed_phrase = _closed_page_phrase(page)
        if closed_phrase:
            return ExtractedPageText(error=f'posting_closed: LinkedIn page says "{closed_phrase}"')
        status = resp.status if resp is not None else None
        if status == 404:
            return ExtractedPageText(error="posting_not_found_404")
        if "expired_jd_redirect" in page.url:
            return ExtractedPageText(error="posting_closed: LinkedIn expired-job redirect")

        if _left_the_job_page(page.url):
            # LinkedIn sent a signed-out visitor to its home or sign-up page. Nothing on
            # it is about this job ("Welcome to your professional community" was saved
            # as a title this way), so only the guest endpoint may fill the fields.
            filled = _fill_from_guest(job_url, None, None, None, None)
            return filled or ExtractedPageText(
                error="incomplete_extraction: missing title, company, location, description "
                      "(LinkedIn showed another page instead of the job)"
            )

        title: Optional[str] = None
        company: Optional[str] = None
        location: Optional[str] = None
        description: Optional[str] = None
        work_mode_label: Optional[str] = None

        for attempt in range(1, _SCRAPE_COMPLETE_MAX_ATTEMPTS + 1):
            # LinkedIn's work-mode label is read from the job's own top card on the
            # rendered signed-in page (the shared JS scopes it; similar jobs are excluded).
            label = work_mode_label or _page_work_mode(page)
            if label:
                work_mode_label = label
            # A JobPosting embedded in the page beats the CSS scrape: exact values, no waiting.
            sj, employment_type = _page_facts(page)
            if sj is not None and sj.is_complete():
                logger.info("LinkedIn page carries complete JSON-LD url=%s", job_url)
                return _from_structured(sj, employment_type, work_mode_label)
            title = _linkedin_title_text(page) or (sj.title if sj else None)
            company = _linkedin_company_text(page) or (sj.company if sj else None)
            location = _linkedin_location_text(page) or (sj.location if sj else None)
            description = _linkedin_description_text(page) or (sj.description if sj else None)
            missing = _missing_scrape_fields(title, company, location, description)
            if not missing:
                if attempt > 1:
                    logger.info(
                        "LinkedIn scrape complete url=%s attempt=%s/%s",
                        job_url,
                        attempt,
                        _SCRAPE_COMPLETE_MAX_ATTEMPTS,
                    )
                return ExtractedPageText(
                    title=title,
                    company=company,
                    location=location,
                    description=description,
                    structured=sj,
                    employment_type=employment_type,
                    work_mode=work_mode_label,
                )

            miss = ",".join(missing)
            if attempt >= _SCRAPE_COMPLETE_MAX_ATTEMPTS:
                filled = _fill_from_guest(
                    job_url,
                    title,
                    company,
                    location,
                    description,
                    structured=sj,
                    employment_type=employment_type,
                    work_mode_label=work_mode_label,
                )
                if filled is not None:
                    return filled
                logger.warning(
                    "LinkedIn scrape failed url=%s after %s attempts missing=%s",
                    job_url,
                    _SCRAPE_COMPLETE_MAX_ATTEMPTS,
                    miss,
                )
                return ExtractedPageText(
                    error=(
                        "incomplete_extraction: missing "
                        f"{', '.join(missing)} (after {_SCRAPE_COMPLETE_MAX_ATTEMPTS} attempts)"
                    ),
                    title=title,
                    company=company,
                    location=location,
                    description=description,
                    work_mode=work_mode_label,
                )

            delay_ms = _SCRAPE_RETRY_DELAYS_MS[attempt - 1]
            wait_sec = delay_ms // 1000
            logger.info(
                "LinkedIn scrape incomplete url=%s attempt=%s/%s missing=%s — "
                "waiting %ds for lazy-loaded job content then retrying",
                job_url,
                attempt,
                _SCRAPE_COMPLETE_MAX_ATTEMPTS,
                miss,
                wait_sec,
            )
            page.wait_for_timeout(delay_ms)
    except Exception as e:
        logger.exception(f"LinkedIn fetch failed for {job_url}")
        return ExtractedPageText(error=str(e))


def _browser_binary() -> dict[str, str]:
    """macOS: start the installed Chrome/Chromium (JOBO_CHROME_BIN wins), so no
    Playwright browser download is needed. Elsewhere, Playwright's own browser."""
    if not host.is_macos():
        return {}
    path = host.find_chrome(os.environ.get("JOBO_CHROME_BIN", ""))
    return {"executable_path": path} if path else {}


@contextmanager
def playwright_browser_context() -> Iterator[BrowserContext]:
    """
    CDP > persistent user dir > vanilla launch.
    Caller must run on main thread (sync Playwright).
    """
    headless = _env_bool("JOBO_PLAYWRIGHT_HEADLESS", False)
    cdp = (os.environ.get("JOBO_PLAYWRIGHT_CDP_URL") or "").strip()
    user_data = (os.environ.get("JOBO_PLAYWRIGHT_USER_DATA_DIR") or "").strip()

    _suppress_node_dep0169_for_playwright()

    # A browser attached over CDP is not jobo's to hide, and a headless one has no window.
    guard = quiet_browser.OFF
    quiet: dict[str, list[str]] = {}
    if not cdp and not headless:
        guard = quiet_browser.watch(quiet_browser.ENRICH)
        if args := quiet_browser.launch_args(quiet_browser.ENRICH):
            quiet = {"args": args}

    with sync_playwright() as p:
        browser: Optional[Browser] = None
        context: Optional[BrowserContext] = None
        used_cdp = False
        try:
            guard.launching()
            if cdp:
                used_cdp = True
                logger.info(f"Playwright: connect_over_cdp({cdp})")
                browser = p.chromium.connect_over_cdp(cdp)
                if browser.contexts:
                    context = browser.contexts[0]
                else:
                    context = browser.new_context()
            elif user_data:
                logger.info(f"Playwright: launch_persistent_context({user_data})")
                context = p.chromium.launch_persistent_context(
                    user_data,
                    headless=headless,
                    **(_browser_binary() or {"channel": "chromium"}),
                    **quiet,
                )
            else:
                logger.info(f"Playwright: vanilla chromium.launch(headless={headless})")
                browser = p.chromium.launch(headless=headless, **_browser_binary(), **quiet)
                context = browser.new_context()
                maybe_perform_linkedin_login(context)

            assert context is not None
            guard.launched()
            yield context
        finally:
            try:
                if used_cdp and browser is not None:
                    browser.close()
                else:
                    if context is not None:
                        context.close()
                    if browser is not None:
                        browser.close()
            finally:
                guard.stop()


def enrich_delay_jitter() -> None:
    """Sleep a random 0..JOBO_ENRICH_DELAY_MS_MAX ms between job URLs; no-op if unset/invalid."""
    raw = os.environ.get("JOBO_ENRICH_DELAY_MS_MAX", "").strip()
    if not raw:
        return
    try:
        ms_max = int(raw)
    except ValueError:
        return
    if ms_max <= 0:
        return
    time.sleep(random.uniform(0, ms_max / 1000.0))
