"""Offline tests for what ``jobo collector`` does to the mailbox.

It must ask Gmail only for LinkedIn job alerts, mark nothing else as read, and
change nothing on ``--dry-run``. A token that cannot be refreshed must raise, not
wait on a browser sign-in nobody will complete. Gmail is a fake that ignores the query and
hands back a mixed inbox, so the in-code sender check is tested on its own. All
mail is invented; the database is a throwaway SQLite file.

Run: bash scripts/run_regression_tests.sh test_collector_mailbox
"""

from __future__ import annotations

import base64
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
_TMP = Path(tempfile.mkdtemp(prefix="jobo-collector-test-"))
os.environ["JOBO_DB_PATH"] = str(_TMP / "unused.db")  # nothing may reach data/jobs.db

from google.auth.exceptions import TransportError  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import module1.collector as collector  # noqa: E402
import module1.runner as runner  # noqa: E402
from db.models import Base, JobModel  # noqa: E402

PASS = FAIL = 0
SENDER = "jobalerts-noreply@linkedin.com"

# id -> From header. Only the first two are job alerts.
INBOX = {
    "alert": f"LinkedIn Job Alerts <{SENDER}>",
    "alert-caps": "JobAlerts-NoReply@LinkedIn.com",
    "message": "Sam Example via LinkedIn <messaging-digest-noreply@linkedin.com>",
    "invitation": "Sam Example <invitations@linkedin.com>",
    "personal": "A Friend <friend@example.com>",
    "spoof-quoted": f'"{SENDER}" <someone@example.com>',
    "spoof-bare": f"{SENDER} <someone@example.com>",
    "spoof-angle": f'"Alerts <{SENDER}>" <someone@example.com>',
    "lookalike": f"LinkedIn Job Alerts <{SENDER}.example.com>",
    "two-senders": f"{SENDER}, someone@example.com",
    "no-from": "",
}
ALERTS = ["alert", "alert-caps"]
JOB_IDS = {mid: 4000000900 + n for n, mid in enumerate(INBOX)}


def check(label: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


class _Call:
    def __init__(self, result):
        self.result = result

    def execute(self):
        return self.result


class FakeGmail:
    """users().messages() over INBOX. Any method not defined here raises."""

    def __init__(self):
        self.queries: list[str] = []
        self.modified: list[tuple[str, dict]] = []

    def users(self):
        return self

    def messages(self):
        return self

    def list(self, userId, q, maxResults, pageToken=None):
        self.queries.append(q)
        return _Call({"messages": [{"id": mid} for mid in INBOX]})

    def get(self, userId, id, format):
        link = f"https://www.linkedin.com/comm/jobs/view/{JOB_IDS[id]}?trackingId=x"
        html = base64.urlsafe_b64encode(f'<a href="{link}">role</a>'.encode()).decode()
        return _Call({"payload": {
            "mimeType": "text/html",
            "headers": [{"name": "From", "value": INBOX[id]}, {"name": "Subject", "value": id}],
            "body": {"data": html},
        }})

    def modify(self, userId, id, body):
        self.modified.append((id, body))
        return _Call({})


def collect(name: str, **kwargs):
    """Run module 1 end to end against a fresh fake inbox and database."""
    engine = create_engine(f"sqlite:///{_TMP / f'{name}.db'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    gmail = FakeGmail()
    real = collector._load_credentials, collector.build
    collector._load_credentials = lambda: None
    collector.build = lambda *a, **k: gmail
    try:
        result = runner.run(session, **kwargs)
    finally:
        collector._load_credentials, collector.build = real
    urls = sorted(url for (url,) in session.query(JobModel.job_url).all())
    return gmail, result, urls


def load_token(token: str | None, **env: str):
    """Run _load_credentials on a temp token path with the browser flow stubbed.

    ``token`` is None (no file) or what refreshing it does: "ok" or "offline".
    Returns (error message or None, times the browser flow started).
    """
    path = _TMP / "token.json"
    path.unlink(missing_ok=True)
    if token is not None:
        path.write_text("{}")

    creds = SimpleNamespace(expired=True, refresh_token="invented", valid=False)

    def refresh(_request):
        if token == "offline":
            raise TransportError("NameResolutionError: oauth2.googleapis.com")
        creds.valid = True

    creds.refresh = refresh
    flows: list[int] = []
    names = ("TOKEN_FILE", "Credentials", "_run_oauth_flow", "_save_credentials")
    real = {n: getattr(collector, n) for n in names}
    collector.TOKEN_FILE = str(path)
    collector.Credentials = SimpleNamespace(from_authorized_user_file=lambda *a: creds)
    collector._run_oauth_flow = lambda: flows.append(1)
    collector._save_credentials = lambda c: None
    saved = dict(os.environ)
    os.environ.pop("JOBO_GMAIL_INTERACTIVE", None)
    os.environ.pop("JOBO_GMAIL_REAUTH", None)
    os.environ.update(env)
    try:
        collector._load_credentials()
        error = None
    except RuntimeError as e:
        error = str(e)
    finally:
        for name, value in real.items():
            setattr(collector, name, value)
        os.environ.clear()
        os.environ.update(saved)
    return error, len(flows)


def token_checks() -> None:
    print("gmail token")
    error, flows = load_token("offline")
    check("failed refresh raises with the cause and the fix",
          error is not None and "NameResolutionError" in error and "auth_manual.py" in error,
          str(error))
    check("failed refresh starts no browser sign-in", flows == 0, str(flows))
    check("good refresh needs no sign-in", load_token("ok") == (None, 0))
    error, flows = load_token(None, JOBO_GMAIL_INTERACTIVE="0")
    check("no token, unattended: raises, no sign-in", error is not None and flows == 0,
          f"{error} {flows}")
    check("no token, default: signs in", load_token(None) == (None, 1))
    check("failed refresh with JOBO_GMAIL_REAUTH=1 signs in",
          load_token("offline", JOBO_GMAIL_REAUTH="1") == (None, 1))
    error, flows = load_token("offline", JOBO_GMAIL_REAUTH="true", JOBO_GMAIL_INTERACTIVE="0")
    check("unattended wins over JOBO_GMAIL_REAUTH", error is not None and flows == 0,
          f"{error} {flows}")


def main() -> int:
    token_checks()

    print("normal run")
    gmail, res, urls = collect("run", hours=36)
    check("query names the sender and the window",
          gmail.queries == [f"from:{SENDER} newer_than:36h"], str(gmail.queries))
    marked = [mid for mid, _ in gmail.modified]
    check("only the alerts are marked read", marked == ALERTS, str(marked))
    check("marking only removes UNREAD",
          all(body == {"removeLabelIds": ["UNREAD"]} for _, body in gmail.modified))
    expected = [f"https://www.linkedin.com/jobs/view/{JOB_IDS[m]}/" for m in ALERTS]
    check("every alert's job stored, none from other mail", urls == expected and not res.errors,
          f"{urls} {res.errors}")
    check("only alerts counted", res.emails_processed == len(ALERTS), str(res.emails_processed))

    print("dry run")
    gmail, res, urls = collect("dry", hours=36, dry_run=True)
    check("alerts still found", res.emails_processed == len(ALERTS), str(res.emails_processed))
    check("nothing marked read", gmail.modified == [], str(gmail.modified))
    check("nothing stored", urls == [])

    print(f"\n{PASS}/{PASS + FAIL} passed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
