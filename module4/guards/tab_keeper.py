"""Keep the apply agent on ONE browser tab once it leaves the job listing.

LinkedIn's "Apply on company website" opens the employer's ATS in a new tab.
The jobo flow never needs the listing tab again once the agent is on the
employer's site, so the tool server closes it (ToolServer._close_listing_tab):
with a single page left, every later view lands on the right one. Only tabs
showing the job's own listing URL are ever closed, never while the agent is
still on the listing, and never the last page.

Pure functions only.
"""

from __future__ import annotations

from urllib.parse import urlsplit


def _page_key(url: str) -> tuple[str, str, str]:
    p = urlsplit(url or "")
    return (p.scheme, (p.hostname or "").lower(), p.path.rstrip("/"))


def same_page(a: str, b: str) -> bool:
    """Same scheme, host and path; query strings (tracking params) ignored."""
    return bool(a and b) and _page_key(a) == _page_key(b)


def tabs_to_close(page_targets: list[dict], active_url: str, source_url: str) -> list[str]:
    """Target ids of listing tabs that can go, given where the agent is now.

    Nothing is closed unless the agent is demonstrably elsewhere, and the
    last remaining page is never closed.
    """
    if not active_url or not source_url or same_page(active_url, source_url):
        return []
    listing = [t["id"] for t in page_targets if same_page(t.get("url", ""), source_url)]
    others = [t for t in page_targets if not same_page(t.get("url", ""), source_url)]
    if not others:
        return []
    return listing
