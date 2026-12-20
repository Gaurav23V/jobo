"""Where reply mail comes from: Gmail (read-only) or a local JSON dump.

READ-ONLY GUARANTEE. Reply tracking never changes the mailbox. The only Gmail
calls this package can make are ``users().messages().list`` and
``users().messages().get(format="full")``. That is enforced in code, not by
convention: ``GmailApiSource`` wraps the Gmail service in a proxy that exposes
only ``users().messages()`` and, on it, only the names in ``ALLOWED_GMAIL_CALLS``.
Anything else (modify, batchModify, trash, delete, send, labels, drafts,
threads, ...) raises ``ReadOnlyViolation`` before a request is built.

DUMP FORMAT (``jobo replies --dump FILE``). A JSON list; every element is one
mail, shaped like a trimmed Gmail message with the body already decoded:

    [
      {
        "id": "m-001",                       // unique message id (string)
        "threadId": "t-001",                 // optional
        "internalDate": "1790000000000",     // epoch milliseconds, string or int
        "labelIds": ["INBOX"],               // optional; "SENT"/"DRAFT" are skipped
        "headers": {                         // header names are case-insensitive
          "From": "Treyco Recruiting <no-reply@example.com>",
          "To": "candidate@example.org",
          "Subject": "Thank you for applying to Treyco",
          "Date": "Mon, 21 Sep 2026 10:00:00 +0000"   // used only if internalDate is missing
        },
        "text": "plain text body ..."        // HTML already stripped
      }
    ]

The dump source ignores the Gmail query except for its ``after:YYYY/MM/DD``
date bound (applied to UTC midnight), and it skips mail the user sent (label
SENT or DRAFT, or a From address given in ``own_addresses``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

# The complete list of Gmail API calls reply tracking is allowed to make.
ALLOWED_GMAIL_CALLS = frozenset({"list", "get"})
# Mail the user wrote: never an employer reply.
OWN_MAIL_LABELS = frozenset({"SENT", "DRAFT"})
MAX_TEXT_CHARS = 30_000
_AFTER_RE = re.compile(r"\bafter:(\d{4})/(\d{1,2})/(\d{1,2})\b")


class ReadOnlyViolation(RuntimeError):
    """Something tried to call a Gmail method outside ALLOWED_GMAIL_CALLS."""


@dataclass
class ReplyMail:
    message_id: str
    thread_id: str
    received_at: datetime  # aware or naive UTC
    from_hdr: str
    to_hdr: str
    subject: str
    text: str
    label_ids: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_own_mail(self) -> bool:
        return bool(OWN_MAIL_LABELS & set(self.label_ids))


class MailSource:
    """Two steps so already-recorded mail is never fetched again.

    ``list_ids`` is cheap (ids only); ``get`` fetches one mail. ``search`` is
    the one-call form for callers that do not track what they have seen.
    """

    def list_ids(self, query: str, max_messages: int) -> list[str]:
        raise NotImplementedError

    def get(self, message_id: str) -> ReplyMail | None:
        raise NotImplementedError

    def search(
        self, query: str, max_messages: int, skip_ids: Iterable[str] = ()
    ) -> Iterator[ReplyMail]:
        skip = set(skip_ids)
        for mid in self.list_ids(query, max_messages):
            if mid in skip:
                continue
            mail = self.get(mid)
            if mail is not None:
                yield mail


# ------------------------------------------------------------------- Gmail


class _ReadOnlyMessages:
    def __init__(self, messages):
        self._messages = messages

    def __getattr__(self, name):
        if name not in ALLOWED_GMAIL_CALLS:
            raise ReadOnlyViolation(
                f"users().messages().{name}() is not allowed: reply tracking is "
                f"read-only (allowed: {sorted(ALLOWED_GMAIL_CALLS)})"
            )
        return getattr(self._messages, name)


class _ReadOnlyUsers:
    def __init__(self, users):
        self._users = users

    def messages(self):
        return _ReadOnlyMessages(self._users.messages())

    def __getattr__(self, name):
        raise ReadOnlyViolation(
            f"users().{name}() is not allowed: reply tracking only reads messages"
        )


class ReadOnlyGmail:
    """A Gmail service that can only list and get messages."""

    def __init__(self, service):
        self._service = service

    def users(self):
        return _ReadOnlyUsers(self._service.users())

    def __getattr__(self, name):
        raise ReadOnlyViolation(f"{name}() is not allowed: reply tracking is read-only")


def _headers(payload: dict) -> dict[str, str]:
    return {
        h.get("name", "").lower(): h.get("value", "")
        for h in (payload or {}).get("headers", []) or []
    }


def _ms_to_dt(value) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=UTC)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


class GmailApiSource(MailSource):
    """Reads mail through the Gmail API with list + get only."""

    def __init__(self, service=None):
        self._raw_service = service
        self._service: ReadOnlyGmail | None = None

    def _gmail(self) -> ReadOnlyGmail:
        if self._service is None:
            raw = self._raw_service
            if raw is None:
                from module4 import otp_lookup

                raw = otp_lookup._gmail_service()  # same stored login as the collector
            self._service = ReadOnlyGmail(raw)
        return self._service

    def list_ids(self, query: str, max_messages: int) -> list[str]:
        ids: list[str] = []
        page_token = None
        while len(ids) < max_messages:
            kwargs = {
                "userId": "me",
                "q": query,
                "maxResults": min(500, max_messages - len(ids)),
            }
            if page_token:
                kwargs["pageToken"] = page_token
            resp = self._gmail().users().messages().list(**kwargs).execute()
            ids.extend(m["id"] for m in resp.get("messages", []) or [] if m.get("id"))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return ids[:max_messages]

    def get(self, message_id: str) -> ReplyMail | None:
        from module4 import otp_lookup

        msg = (
            self._gmail()
            .users()
            .messages()
            .get(userId="me", id=message_id, format="full")
            .execute()
        )
        received = _ms_to_dt(msg.get("internalDate"))
        if received is None:
            return None
        payload = msg.get("payload", {}) or {}
        hdrs = _headers(payload)
        text = otp_lookup._walk_body(payload) or msg.get("snippet", "") or ""
        return ReplyMail(
            message_id=msg.get("id", message_id),
            thread_id=msg.get("threadId", "") or "",
            received_at=received,
            from_hdr=hdrs.get("from", ""),
            to_hdr=hdrs.get("to", ""),
            subject=hdrs.get("subject", ""),
            text=text[:MAX_TEXT_CHARS],
            label_ids=tuple(msg.get("labelIds", []) or []),
        )


# -------------------------------------------------------------------- dump


def after_bound(query: str) -> datetime | None:
    """The ``after:YYYY/MM/DD`` date of a Gmail query as UTC midnight, if any."""
    m = _AFTER_RE.search(query or "")
    if not m:
        return None
    try:
        return datetime(int(m[1]), int(m[2]), int(m[3]), tzinfo=UTC)
    except ValueError:
        return None


class JsonDumpSource(MailSource):
    """Mail from a local JSON dump (format in the module docstring)."""

    def __init__(self, path, own_addresses: Iterable[str] = ()):
        self.path = Path(path)
        self.own = {a.strip().lower() for a in own_addresses if a and a.strip()}
        data = json.loads(self.path.read_text())
        if not isinstance(data, list):
            raise TypeError(f"{self.path}: a mail dump must be a JSON list")
        self._mails: dict[str, ReplyMail] = {}
        for raw in data:
            mail = self._parse(raw)
            if mail is not None:
                self._mails[mail.message_id] = mail

    @staticmethod
    def _parse(raw: dict) -> ReplyMail | None:
        if not isinstance(raw, dict) or not raw.get("id"):
            return None
        hdrs = {str(k).lower(): str(v) for k, v in (raw.get("headers") or {}).items()}
        received = _ms_to_dt(raw.get("internalDate"))
        if received is None and hdrs.get("date"):
            try:
                received = parsedate_to_datetime(hdrs["date"])
                if received.tzinfo is None:
                    received = received.replace(tzinfo=UTC)
            except (TypeError, ValueError):
                received = None
        if received is None:
            return None
        return ReplyMail(
            message_id=str(raw["id"]),
            thread_id=str(raw.get("threadId") or ""),
            received_at=received,
            from_hdr=hdrs.get("from", ""),
            to_hdr=hdrs.get("to", ""),
            subject=hdrs.get("subject", ""),
            text=str(raw.get("text") or "")[:MAX_TEXT_CHARS],
            label_ids=tuple(raw.get("labelIds") or ()),
        )

    def _is_own(self, mail: ReplyMail) -> bool:
        if mail.is_own_mail:
            return True
        return parseaddr(mail.from_hdr)[1].lower() in self.own if self.own else False

    def list_ids(self, query: str, max_messages: int) -> list[str]:
        bound = after_bound(query)
        picked = [
            m
            for m in self._mails.values()
            if (bound is None or m.received_at >= bound) and not self._is_own(m)
        ]
        picked.sort(key=lambda m: (m.received_at, m.message_id), reverse=True)
        return [m.message_id for m in picked[:max_messages]]

    def get(self, message_id: str) -> ReplyMail | None:
        return self._mails.get(message_id)
