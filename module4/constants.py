"""Module 4 - autonomous application submission via an OpenCode-driven browser.

Design: thin orchestration around an agent. The LLM handles arbitrary page
flows (Easy Apply modals, external ATS portals, novel screener questions);
this code owns the queue, pacing, logging, and DB state.
"""

from __future__ import annotations

import os
from pathlib import Path


# The verdicts `finish` accepts (agent_driver.VALID_STATUSES is this set). It lives here because
# the tool server lists its tools before it imports anything heavy.
FINISH_STATUSES = {
    "submitted",
    "closed",
    "captcha_failed",
    "stuck",
    "already_applied",
    # The agent discovered mid-application that the apply flow routes through a
    # blocklisted destination (e.g. an "Apply on company website" button that
    # lands on internshala.com). This is a REFUSAL, not a failure: the job is
    # dropped permanently and no attempt is charged.
    "blocked_employer",
    # The flow landed on a temporarily paused ATS (policy/paused_sites.py).
    # Not a failure either: no attempt is charged and the job comes back once
    # the site is un-paused.
    "paused_site",
    # A captcha the agent never passes: hCaptcha on the email/sign-in step of
    # an Oracle Cloud or iCIMS site or anywhere on a Paycom / Lever site, or
    # Cutshort's Cloudflare Turnstile (module4/captcha_walls.py). Only the captcha guard's notice asks for it; the
    # job is parked, no attempt charged.
    "captcha_wall",
    # LinkedIn shows the shared apply browser as signed out. A PIPELINE
    # problem: the runner stops the stage and charges no attempt
    # (module4/linkedin_session.py). The agent never signs in itself.
    "linkedin_signed_out",
    # The posting has no web form, only "email your CV to ..." (a mailto
    # link). The driver writes and sends that email (module4/email_apply.py);
    # the agent only reports the link on an EMAIL_APPLY: line.
    "email_apply",
    # The live page or form says the role needs living in, being based in or work
    # authorisation in another country/region (US-only remote, no visa sponsorship,
    # clearance, a required "authorized to work in the US?" answer). A refusal, not a
    # failure: the job is dropped permanently, no attempt is charged and it is never
    # retried or claimed with a work authorisation/location the candidate does not have.
    "not_eligible",
}


def browser_profile_dir() -> Path:
    """LinkedIn-signed-in Chromium profile used by the apply browser.

    Defaults to ~/jobo-linkedin-profile (/home/<user>/... on Linux,
    /Users/<user>/... on a Mac).
    """
    raw = os.environ.get("JOBO_BROWSER_PROFILE", "").strip()
    return Path(raw) if raw else Path.home() / "jobo-linkedin-profile"


def mail_tools_enabled(value: str | None = None) -> bool:
    """Whether the apply agent may call get_email_code (JOBO_MAIL_TOOLS; on unless 0/false/no/off).

    jobo's own code reads the mailbox for the code (module4/otp_lookup.py, a
    fresh time window and a sender filter); the model only receives the code.
    """
    raw = os.environ.get("JOBO_MAIL_TOOLS", "") if value is None else value
    return raw.strip().lower() not in ("0", "false", "no", "off")


def apply_delay_seconds() -> int:
    """Base delay after a REAL submission (human-like pacing).

    Was 90s until 2026-09-02. Measured on the 2026-09-01 run: 62 sleeps at
    ~112s average burned 1.94h of a 4h apply window - nearly half the budget -
    and most of those sleeps followed dead listings or circuit-broken skips
    where nothing was submitted and there was no ATS rate-limit surface to
    space out at all. The delay now only fires after an actual submission
    (see module4/runner.py) and 30s is ample spacing for that.
    """
    raw = os.environ.get("JOBO_APPLY_DELAY_SEC", "").strip()
    return int(raw) if raw.isdigit() else 30


def delay_jitter_seconds() -> int:
    """Extra random 0..N seconds added to the base delay."""
    raw = os.environ.get("JOBO_APPLY_JITTER_SEC", "").strip()
    return int(raw) if raw.isdigit() else 15


def max_jobs_per_run() -> int:
    raw = os.environ.get("JOBO_APPLY_MAX_JOBS", "").strip()
    return int(raw) if raw.isdigit() else 0  # 0 = no cap


def stage_deadline_seconds() -> float:
    """Hard wall-clock cap for the apply loop (seconds). 0 = no deadline.

    Keeps the apply stage bounded so the run finishes, the completion
    marker lands in the log, and `jobo status` can report it.
    Remaining eligible jobs are simply picked up by the next slot.
    """
    raw = os.environ.get("JOBO_APPLY_DEADLINE_SEC", "").strip()
    return float(raw) if raw.replace(".", "", 1).isdigit() and raw not in ("", ".") else 4 * 3600


MAX_ATTEMPTS_PER_JOB = 3


def max_attempts_per_job() -> int:
    """Max apply attempts before a job is permanently dropped (should_apply=0)."""
    raw = os.environ.get("JOBO_APPLY_MAX_ATTEMPTS", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else MAX_ATTEMPTS_PER_JOB
