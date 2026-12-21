"""Shrink a page's accessibility tree to what a form-filling agent acts on.

Why: on the 2026-09 apply runs, page snapshots were ~59% of every token the
apply agent spent. Each one is the page's whole accessibility tree (~11k
chars, ~4.5k tokens), and because every model call re-sends the full history,
a snapshot taken at step 3 is paid for again at steps 4, 5, ... 60. Most of
that tree is job-description prose, list markers and empty wrappers.

Measured on real forms an "interactive elements only" view is 3-9x smaller
(Greenhouse 20,975 -> 2,413 chars). This filter gives that view from the
rendered tree and keeps a little more:

  * every line carrying a ref (anything the agent can click or type into),
    with its accessible name - which is where the field label and the full
    question text live
  * headings, dialogs, alerts and status regions (where am I, did it work)
  * static text that reads like an error, a requirement or a confirmation
    ("required", "invalid", "thank you", "submitted", "no longer accepting")

Long option lists (a 250-country <select>) are cut to the first few options.
view_page(full=true) is never filtered, so the agent can always read
the whole page when it needs to.

Pure functions only.
"""

from __future__ import annotations

import re

MARKER = (
    "[jobo: form view - interactive elements, headings and status text only. "
    "Call view_page with full=true to read the page's full text.]"
)

# Roles kept even without a ref: they orient the agent or report outcomes.
_ALWAYS_KEEP_ROLES = {
    "heading", "dialog", "alertdialog", "alert", "status",
    "group", "radiogroup", "tablist", "form", "legend", "iframe",
}
_TEXT_ROLES = {"StaticText", "paragraph", "LabelText", "generic", "strong", "emphasis", "text"}
_SIGNAL_RE = re.compile(
    r"\brequired\b|\binvalid\b|\berror\b|\bfailed\b|"
    r"please (?:enter|select|fill|provide|complete|upload|choose|correct)|"
    r"thank you|thanks for applying|application (?:has been |was )?(?:submitted|received|sent)|"
    r"successfully (?:submitted|applied|sent|received)|already applied|"
    r"no longer (?:accepting|available)|not (?:currently )?accepting|"
    r"\bverif(?:y|ication)\b|(?:enter|sent|resend) (?:the |a |your )?(?:code|otp)|"
    r"captcha|not a robot|step \d+ of \d+|page \d+ of \d+",
    re.I,
)
# Status text is short; job-description prose that happens to contain
# "required" or "verify" is long. Only short text lines are kept.
MAX_SIGNAL_TEXT_CHARS = 160
_LINE_RE = re.compile(r"^(\s*)- (\S+)(.*)$")
MAX_OPTIONS = 12
# Below this the filter is not worth the risk of hiding something.
MIN_FILTER_CHARS = 1500


def filter_snapshot(snapshot: str) -> str:
    """Return the reduced view of an agent-browser compact snapshot."""
    out: list[str] = []
    option_run = 0
    skipped_options = 0

    def flush_options() -> None:
        nonlocal skipped_options
        if skipped_options:
            out.append(f"  - ... {skipped_options} more options (type to search, or full=true to list)")
            skipped_options = 0

    for line in snapshot.splitlines():
        m = _LINE_RE.match(line)
        if not m:
            continue
        _indent, role, rest = m.groups()
        has_ref = "ref=e" in rest
        if role == "option":
            option_run += 1
            if option_run > MAX_OPTIONS:
                skipped_options += 1
                continue
        else:
            flush_options()
            option_run = 0

        keep = False
        if has_ref or role == "option":
            keep = True
        elif role in _ALWAYS_KEEP_ROLES and (rest.strip() or role in {"dialog", "alertdialog", "alert"}):
            keep = True
        elif role in _TEXT_ROLES and len(rest) <= MAX_SIGNAL_TEXT_CHARS and _SIGNAL_RE.search(rest):
            keep = True
        if keep:
            # Flat list like agent-browser's own `snapshot -i`: indentation
            # costs tokens and the refs already identify each element.
            out.append(f"- {role}{rest}")
    flush_options()
    return "\n".join([MARKER, *out])
