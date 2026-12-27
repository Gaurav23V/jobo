import base64
import email.utils
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from bs4 import BeautifulSoup
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError


logger = logging.getLogger(__name__)

# Hardcoded file locations
CLIENT_SECRETS_FILE = "credentials/client_secret.json"  # Download from Google Cloud
TOKEN_FILE = "credentials/token.json"  # Generated after OAuth flow

# Gmail API scopes needed
SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]

# The only mail jobo collects: the query asks for this sender, and mail from
# anyone else is never marked as read. The parser imports it from here.
LINKEDIN_JOB_ALERT_SENDER = "jobalerts-noreply@linkedin.com"


@dataclass
class RawEmail:
    message_id: str
    sender: str
    subject: str
    date: str
    body_text: Optional[str] = None
    body_html: Optional[str] = None
    links: Optional[list[str]] = None

    def __post_init__(self):
        if self.links is None:
            self.links = []


def _run_oauth_flow():
    """Run OAuth flow to get credentials from user authorization."""
    logger.info("Running OAuth flow to authorize Gmail access...")

    if not os.path.exists(CLIENT_SECRETS_FILE):
        raise FileNotFoundError(
            f"Client secrets file not found at {CLIENT_SECRETS_FILE}. "
            "Please download it from Google Cloud Console."
        )

    flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRETS_FILE, SCOPES)
    creds = flow.run_local_server(port=0)

    # Save the credentials for future runs
    _save_credentials(creds)
    logger.info(f"Credentials saved to {TOKEN_FILE}")

    return creds


def _save_credentials(creds) -> None:
    """Save credentials to token file."""
    token_data = {
        "token": creds.token,
        "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "scopes": creds.scopes,
    }

    with open(TOKEN_FILE, "w") as f:
        json.dump(token_data, f)


def _env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    return value not in ("0", "false", "no", "off")


def _load_credentials():
    """Load OAuth2 credentials from the token file.

    The browser sign-in blocks until someone completes it, so it runs only when
    there is no token file, or when JOBO_GMAIL_REAUTH=1 asks for it because the
    token is unusable. JOBO_GMAIL_INTERACTIVE=0 (unattended runs) never starts it.
    """
    interactive = _env_flag("JOBO_GMAIL_INTERACTIVE", True)

    if os.path.exists(TOKEN_FILE):
        cause = None
        try:
            creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)

            # Refresh if expired
            if creds and creds.expired and creds.refresh_token:
                logger.info("Refreshing expired token...")
                creds.refresh(Request())
                _save_credentials(creds)

            if creds and creds.valid:
                return creds
            reason = "it is not valid and cannot be refreshed"
        except Exception as e:
            cause = e
            reason = f"{type(e).__name__}: {e}"

        message = f"Cannot use the Gmail token at {TOKEN_FILE}: {reason}"
        if not (interactive and _env_flag("JOBO_GMAIL_REAUTH", False)):
            raise RuntimeError(
                f"{message}. After a network error, just run again. To re-authorise, "
                "run `uv run python auth_manual.py`."
            ) from cause
        logger.warning(f"{message}. JOBO_GMAIL_REAUTH is set, signing in again.")
    elif not interactive:
        raise RuntimeError(
            f"No Gmail token at {TOKEN_FILE} and JOBO_GMAIL_INTERACTIVE=0, so the "
            "browser sign-in was not started. Run `uv run python auth_manual.py`."
        )

    return _run_oauth_flow()


def _build_query(hours: int) -> str:
    """Build Gmail search query for job alerts newer than specified hours."""
    return f"from:{LINKEDIN_JOB_ALERT_SENDER} newer_than:{hours}h"


def _is_job_alert(sender: str) -> bool:
    """True only when the From *address* is the alert sender, whatever the display name says."""
    return email.utils.parseaddr(sender)[1].lower() == LINKEDIN_JOB_ALERT_SENDER


def _parse_date_to_iso(date_str: str) -> str:
    """Convert RFC 2822 date string to ISO format."""
    try:
        # Use email.utils.parsedate_to_datetime which handles various RFC 2822 formats
        # including timezone names like "(UTC)" at the end
        dt = email.utils.parsedate_to_datetime(date_str)
        return dt.isoformat()
    except Exception as e:
        logger.warning(f"Failed to parse date '{date_str}': {e}")
        return date_str  # Return original if parsing fails


def _decode_base64url(data: str) -> str:
    """Decode base64url encoded string."""
    # Add padding if necessary
    padding = 4 - len(data) % 4
    if padding != 4:
        data += "=" * padding

    decoded = base64.urlsafe_b64decode(data)
    return decoded.decode("utf-8", errors="replace")


def _extract_body_parts(payload: dict) -> tuple[Optional[str], Optional[str]]:
    """Extract text and HTML body parts from message payload."""
    body_text = None
    body_html = None

    def extract_from_part(part: dict):
        nonlocal body_text, body_html

        mime_type = part.get("mimeType", "")

        # Check if this part has body data
        if "body" in part and "data" in part["body"]:
            data = part["body"]["data"]
            decoded = _decode_base64url(data)

            if mime_type == "text/plain" and not body_text:
                body_text = decoded
            elif mime_type == "text/html" and not body_html:
                body_html = decoded

        # Recursively check sub-parts
        if "parts" in part:
            for sub_part in part["parts"]:
                extract_from_part(sub_part)

    extract_from_part(payload)
    return body_text, body_html


def _extract_links_from_html(html: str) -> list[str]:
    """Extract all href links from HTML content."""
    if not html:
        return []

    soup = BeautifulSoup(html, "html.parser")
    links = []

    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"]
        if href and href not in links:
            links.append(href)

    return links


def _fetch_message_with_retry(service, message_id: str, max_retries: int = 5) -> dict:
    """Fetch a single message with exponential backoff retry."""
    retry_count = 0
    base_delay = 1

    while retry_count < max_retries:
        try:
            return (
                service.users()
                .messages()
                .get(userId="me", id=message_id, format="full")
                .execute()
            )
        except HttpError as e:
            if e.resp.status == 429:  # Rate limited
                retry_count += 1
                if retry_count >= max_retries:
                    raise

                delay = base_delay * (2 ** (retry_count - 1))
                logger.warning(
                    f"Rate limited. Retrying in {delay}s... "
                    f"(attempt {retry_count}/{max_retries})"
                )
                time.sleep(delay)
            else:
                raise
        except Exception:
            raise

    raise Exception(f"Failed to fetch message {message_id} after {max_retries} retries")


def fetch_emails(hours: int = 24, mark_read: bool = True) -> list[RawEmail]:
    """
    Fetch raw job-alert emails from Gmail for the specified time range.

    Args:
        hours: Number of hours to look back for emails
        mark_read: Mark each returned alert as read; False leaves the mailbox untouched

    Returns:
        List of RawEmail objects containing email data

    Raises:
        RuntimeError: If the Gmail token is unusable, or missing with
            JOBO_GMAIL_INTERACTIVE=0
    """
    logger.info(f"Fetching emails from past {hours} hours...")

    # Load credentials
    creds = _load_credentials()
    service = build("gmail", "v1", credentials=creds)

    # Build query
    query = _build_query(hours)
    logger.info(f"Using query: {query}")

    # Get all message IDs with pagination
    message_ids = []
    page_token = None
    page_count = 0

    while True:
        page_count += 1
        logger.info(f"Fetching page {page_count} of message list...")

        try:
            results = (
                service.users()
                .messages()
                .list(userId="me", q=query, maxResults=100, pageToken=page_token)
                .execute()
            )

            messages = results.get("messages", [])
            message_ids.extend([msg["id"] for msg in messages])

            page_token = results.get("nextPageToken")
            if not page_token:
                break

        except HttpError as e:
            logger.error(f"Failed to list messages: {e}")
            raise

    total_messages = len(message_ids)
    logger.info(f"Found {total_messages} messages to process")

    # Fetch full content for each message. A single malformed email must never
    # abort the whole window (2026-08-26: one empty-body email stopped the
    # collector at 14/253 and starved enrich/triage/apply for that slot), so
    # per-message failures are logged, counted, and skipped.
    raw_emails = []
    skipped = 0

    for idx, message_id in enumerate(message_ids, 1):
        logger.info(f"Processing message {idx}/{total_messages}: {message_id}")

        try:
            # Fetch message with retry
            msg = _fetch_message_with_retry(service, message_id)

            # Extract headers
            payload = msg.get("payload", {})
            headers = {
                h["name"].lower(): h["value"] for h in payload.get("headers", [])
            }

            sender = headers.get("from", "")
            # Gmail's `from:` search is looser than an exact address match.
            if not _is_job_alert(sender):
                logger.info(f"Leaving message {message_id} alone: not a job alert")
                continue

            subject = headers.get("subject", "")
            date_str = headers.get("date", "")
            date_iso = _parse_date_to_iso(date_str) if date_str else ""

            # Extract body parts
            body_text, body_html = _extract_body_parts(payload)

            # Skip emails with no usable body; a job alert without text or
            # HTML cannot yield links, and failing hard here loses the rest
            # of the window's mail.
            if not body_text and not body_html:
                logger.warning(
                    f"Skipping message {message_id} (empty body, no text or "
                    f"HTML). Subject: {subject!r}, from: {sender!r}"
                )
                skipped += 1
                continue

            # Extract links from HTML
            links = _extract_links_from_html(body_html or "")

            # Mark the alert email as read (best-effort; never fail the run)
            if mark_read:
                try:
                    service.users().messages().modify(
                        userId="me",
                        id=message_id,
                        body={"removeLabelIds": ["UNREAD"]},
                    ).execute()
                except Exception as mark_err:
                    logger.warning(
                        f"Could not mark message {message_id} as read: {mark_err}"
                    )

            # Create RawEmail
            raw_email = RawEmail(
                message_id=message_id,
                sender=sender,
                subject=subject,
                date=date_iso,
                body_text=body_text,
                body_html=body_html,
                links=links,
            )

            raw_emails.append(raw_email)

        except Exception as e:
            logger.error(f"Failed to process message {message_id}: {e}")
            skipped += 1
            continue

    logger.info(
        f"Successfully fetched {len(raw_emails)} emails with "
        f"{sum(len(e.links) for e in raw_emails)} total links extracted"
    )
    if skipped:
        logger.warning(f"Skipped {skipped} unreadable message(s) out of {total_messages}")

    return raw_emails
