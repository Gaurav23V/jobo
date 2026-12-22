"""Durable per-attempt submission audit trail for Module 4 (apply).

the user asked directly: "how do we know what was actually filled into these job
postings?" The live application form is gone the moment the browser
navigates away, so the only source of truth is the agent's own report at the
end of its session. This module persists that report to disk in a form
that's cheap to query later:

  data/logs/apply_audit/job<id>_<timestamp>.json

Each record captures the agent's self-reported FIELDS_FILLED_JSON (see
module4/prompts_tools.py's mandatory final-answer contract), plus which resume/
cover PDF paths were used and their content hashes (so a later resume-
template fix can be cross-referenced against "which submitted applications
used the OLD resume" the same way module3/manifest.py's hash lets you do it
for materials generation).

IMPORTANT CAVEAT (documented, not silently glossed over): this is the agent's
self-report, not independently verified against the live page. An agent can
mis-transcribe a value it actually typed, or (rarely) hallucinate a field it
never touched. Treat this as strong circumstantial evidence for "what was
probably submitted," not as ground truth on the level of a server-side
confirmation email. For anything the user needs bulletproof certainty on, the
company's own confirmation email/portal is still the authority.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

AUDIT_DIR = Path(__file__).parent.parent / "data" / "logs" / "apply_audit"


_PASSWORD_KEY = re.compile(r"pass\s*word|passcode|\bpwd\b", re.I)
REDACTED = "[redacted]"


# Passwords THIS PROCESS fetched from Bitwarden or generated (tool_server.fill_password). The set lives
# only in the tool-server process: it makes the scrubbers below redact them in what that process
# returns to the model (replies, page views, field listings), writes to its call log, state file and
# finish result. The driver process never learns a password (the tool server does not send one back),
# so its own scrub_passwords calls are a no-op for them: the guarantee there is that no password ever
# reaches the driver, not that the driver scrubs one. Memory only, for the life of the process.
_SECRETS: set[str] = set()


def register_secret(pw: str) -> None:
    """Add a password to the in-memory scrub set. Empty values are ignored."""
    if isinstance(pw, str) and pw:
        _SECRETS.add(pw)


def forget_secrets() -> None:
    _SECRETS.clear()


def _known_passwords() -> list[str]:
    """Every password this process has handled, longest first (so a shorter one that is a
    substring of a longer one cannot cut it)."""
    return sorted(_SECRETS, key=len, reverse=True)


def _password_variants(pw: str) -> list[str]:
    """The ways a password shows up in text: as is, URL-encoded (a mailto or query
    string), HTML- and JSON-escaped, base64 (standard and URL-safe, with and without padding),
    longest first so a variant is not cut by a shorter one."""
    import base64
    import html
    from urllib.parse import quote, quote_plus

    # the cleaned-up forms a page view or listing can show: quotes swapped, whitespace collapsed
    squashed = re.sub(r"\s+", " ", pw).strip().replace('"', "'")
    found = {pw, squashed, quote(pw, safe=""), quote(pw), quote_plus(pw), html.escape(pw), html.escape(pw, quote=False),
             json.dumps(pw)[1:-1], json.dumps(pw, ensure_ascii=False)[1:-1]}
    raw = pw.encode("utf-8", "replace")
    for enc in (base64.b64encode, base64.urlsafe_b64encode):
        text = enc(raw).decode("ascii")
        found.update((text, text.rstrip("=")))
    return sorted((v for v in found if v), key=len, reverse=True)


def scrub_passwords(text: str) -> str:
    """The agent's DETAIL line names the password it signed in with (Wingtip
    1481, GHO-62: "signed in ... (reset password <recorded>)"). That line goes
    to the DB, the run log, the audit and from there into run reviews.

    Matching ignores case (a model that echoes a password in another case still
    leaks it) and also covers the URL-encoded, HTML- and JSON-escaped forms."""
    if not text:
        return text
    for pw in _known_passwords():
        for variant in _password_variants(pw):
            text = re.sub(re.escape(variant), REDACTED, text, flags=re.I)
    return text


def safe_text(text: str) -> str:
    """Text that can be written as UTF-8 and stored: a lone surrogate (a half of an emoji
    cut apart, or one a page or a model produced) becomes "?". Left in, it raises in
    `str.encode`, in the audit/log writers and in the database layer."""
    return text.encode("utf-8", "replace").decode("utf-8") if isinstance(text, str) else text


def safe_obj(value):
    """safe_text over every string (and dict key) inside a JSON-like value."""
    if isinstance(value, str):
        return safe_text(value)
    if isinstance(value, dict):
        return {safe_text(str(k)): safe_obj(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [safe_obj(v) for v in value]
    return value


def scrub_obj(value):
    """scrub_passwords over every string (and dict key) inside a JSON-like value.
    Scrub BEFORE serializing: in a JSON string a quote or backslash of the
    password is escaped, so the plain text no longer matches."""
    if isinstance(value, str):
        return scrub_passwords(value)
    if isinstance(value, dict):
        return {scrub_passwords(str(k)): scrub_obj(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_obj(v) for v in value]
    return value


def _redact_passwords(fields: dict) -> dict:
    """The agent's report lists the account password it typed (Workday
    2219, GHO-78). Keep the field, never the value."""
    if not isinstance(fields, dict):
        return fields
    known = _known_passwords()
    out = {}
    for key, value in fields.items():
        if _PASSWORD_KEY.search(str(key)) and value:
            out[key] = REDACTED
        elif isinstance(value, str) and any(pw in value for pw in known):
            for pw in known:
                value = value.replace(pw, REDACTED)
            out[key] = value
        else:
            out[key] = value
    return out


def _sha256_file(path: str) -> str | None:
    p = Path(path)
    if not p.is_file():
        return None
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    except Exception:
        return None


def write_audit_record(
    *,
    job_id: int,
    company: str,
    title: str,
    url: str,
    status: str,
    detail: str,
    fields_filled: dict,
    resume_path: str,
    cover_path: str | None,
    attempt_number: int,
    resume_evidence: dict | None = None,
    agent_model: str = "",
) -> Path | None:
    """Best-effort: never raises into the caller, just logs and returns None.

    resume_evidence (TODO item 18): what the DRIVER verified, as opposed to
    the agent's self-report: the job's upload file name, verified resume
    uploads, whether an Easy Apply modal was seen and our card verified as
    selected, and any resume-rule violation.
    """
    try:
        record = {
            "job_id": job_id,
            "company": company,
            "title": title,
            "url": url,
            "attempt_number": attempt_number,
            "recorded_at": datetime.now().isoformat(),
            "status": status,
            "detail": scrub_passwords(detail),
            "fields_filled_by_agent": _redact_passwords(fields_filled),
            "resume_pdf_path": resume_path,
            "resume_pdf_hash": _sha256_file(resume_path),
            "cover_pdf_path": cover_path,
            "cover_pdf_hash": _sha256_file(cover_path) if cover_path else None,
            "resume_evidence": resume_evidence or {},
        }
        if agent_model:
            record["agent_model"] = agent_model
        AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = AUDIT_DIR / f"job{job_id}_{stamp}.json"
        out_path.write_text(json.dumps(record, indent=2))
        return out_path
    except Exception as e:  # pragma: no cover - audit trail must never block a run
        logger.warning("Failed to write submission audit record for job %s: %s", job_id, e)
        return None
