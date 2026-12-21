"""The "needs you" list: jobs jobo cannot finish without the person it applies for.

One definition. Every place that has to decide "does this job wait for a
person?" (the apply queue, the runner, `jobo apply --plan`, `jobo run-report`,
the `jobo needs` commands) asks this module.

A job is on the list when its stored `module4_last_status` says so, and it
stays there until a person clears it:

  * `jobo needs answer JOB TEXT`  the answer is saved to the private candidate
                                  facts (every later form reuses it) and the
                                  job is queued once more, uncharged;
  * `jobo needs skip JOB`         dropped for good;
  * `jobo needs applied JOB`      the person applied themselves: marked sent;
  * `jobo needs check`            a closed listing leaves the list (no model,
                                  no browser).

Listing is not a failure: a listed job is never queued by the apply queue,
never retried by the runner and never charged an attempt (`module4_attempts`
and `should_apply` stay as they were). `jobo apply --job-id N` and `--force`
still run the agent on it, on purpose.

What goes on the list (kind):
  question   a required question whose true answer is not in the candidate
             facts: street address / postal code, date of birth, an ID number,
             a factual or essay question the facts cannot answer, a question
             with no true option. jobo never makes an answer up.
  captcha    a captcha or bot check the agent cannot pass.
  signin     a sign-in or account the agent cannot do (outside identity,
             account it cannot create or recover, a Google Form behind Google).
  sent_check the application may already have been sent (the model ran out of
             usage after the agent had acted): only the person can check.

What stays OFF the list, with its old handling: application caps (cool-down),
the circuit breaker, model quota and infrastructure failures, policy skips
(blocked employer, paused site, identity-wall URLs, photo required), a Google
Form limited to the owner's organisation, an exhausted escalated step budget,
a posting with no web form while email apply is off, and ordinary stuck
failures that reach their attempt limit.

Stored forms (`module4_last_status`):
  needs_you:<kind> | <question or -> | <detail>    written by this feature
  needs_address: <detail>                          module4/address_wall.py
  captcha_wall:<gate host> | <detail>              module4/captcha_walls.py
  needs_google_signin:<form url> | <detail>        module4/google_forms.py
  may_have_been_sent: <detail>                     module4/sent_park.py
  stuck:/captcha_failed:<detail> from before this feature, when the detail
  names one of the walls above: listed the same way (no rewrite needed).
`answered: <label> (<date>) | ...` marks a job a person has just answered; it
is an ordinary queued job again and is never read as a wall.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from sqlalchemy.orm import Session

from db.models import JobModel
from module4 import address_wall, bitwarden, blockers, captcha_walls, google_forms, identity_walls, sent_park

STATUS_PREFIX = "needs_you:"
ANSWERED_PREFIX = "answered:"

QUESTION, CAPTCHA, SIGNIN, SENT_CHECK = "question", "captcha", "signin", "sent_check"
KINDS = (QUESTION, CAPTCHA, SIGNIN, SENT_CHECK)

# Statuses an agent verdict can carry when it did not finish; only these are
# read for a wall (a stored `closed:` / `skipped:` / `answered:` text never is).
_AGENT_STATUSES = frozenset({"stuck", "captcha_failed", "captcha_wall"})
# Status prefixes (the text before the first ':') of the stored parks, which
# blockers.permanent_reason must never turn into a drop.
PARK_STATUSES = frozenset({"needs_you", "needs_address", "needs_google_signin", "may_have_been_sent", "answered"})

_NO_ACCOUNT_PASSWORD = re.compile(r"needs an account password", re.I)
# The fixed Bitwarden reasons (module4/bitwarden.REASONS): the tool server finishes a job with
# "needs an account password: <site> (<reason>)" when the vault cannot give or take a password.
_BITWARDEN_REASONS = {r.lower(): r for r in bitwarden.REASONS}
# "<site> requires <field>, which is not in the candidate facts" (the agent's
# standard wording), also "requires X and Y, neither of which is in ...".
_QUESTION_RE = re.compile(
    r"\brequires?\s+(?:(?:an?|the|your|mandatory|compulsory|required)\s+)*[\"“'‘]?(?P<q>[^,;\"”]{2,120}?)[\"”']?\s*"
    r"(?:,|;|\(|\s+(?:field\b|to (?:submit|proceed|continue|advance)\b|which\b|that\b|neither\b|none\b|not\b|and\b))",
    re.I,
)
_QUOTED_RE = re.compile(r"[\"“‘]([^\"”’]{3,120})[\"”’]")
_PERSONAL_LABEL = {
    "date of birth": "Date of birth", "dob": "Date of birth", "d.o.b": "Date of birth",
    "pan": "PAN", "pan card": "PAN", "pan number": "PAN", "aadhaar": "Aadhaar", "aadhar": "Aadhaar",
    "national id": "National ID", "national identifier": "National ID",
    "social security": "Social security number", "ssn": "Social security number",
    "passport number": "Passport number",
}

_REASON = {
    QUESTION: "The form needs an answer that is not in your candidate facts, and jobo will not make one up",
    CAPTCHA: "The site stops the form with a captcha or bot check that jobo cannot pass",
    SIGNIN: "The form needs a sign-in or an account that jobo cannot do",
    SENT_CHECK: "This application may already have been sent (the model ran out of usage after the agent had acted)",
}


@dataclass(frozen=True)
class Need:
    kind: str
    reason: str  # why it stopped, in plain words
    needed: str  # exactly what the person has to do or provide
    question: str | None = None  # label of the unanswered question
    link: str | None = None  # the form (Google parks) or the job page
    detail: str = ""  # the agent's own words, for the record
    why: str = ""  # a short hint after the reason ("bot protection"); kept in the stored status

    def to_json(self) -> dict:
        return asdict(self)

    def commands_for(self, job_id: int) -> str:
        """The `jobo needs ...` commands that clear this kind of job."""
        if self.kind == QUESTION:
            first = f'jobo needs answer {job_id} "TEXT" [--label "..."]'
        elif self.kind == SENT_CHECK:
            first = f"jobo needs answer {job_id} yes|no"
        elif self.kind == SIGNIN:
            first = f'jobo needs answer {job_id} "done"'
        else:
            first = ""
        rest = [f"jobo needs skip {job_id}", f"jobo needs applied {job_id} [--on YYYY-MM-DD]"]
        return "  |  ".join(([first] if first else []) + rest)


# ---------------------------------------------------------------------------
# One definition of each kind's wording
# ---------------------------------------------------------------------------


def _clean(text: str | None, limit: int = 400) -> str:
    return " ".join(str(text or "").split())[:limit]


def _make(kind: str, detail: str, *, question: str | None = None, link: str | None = None,
          why: str = "") -> Need:
    question = _clean(question, 120).strip(" \"'“”‘’.:") or None
    reason = _REASON[kind] + (f" ({why})" if why else "")
    if kind == QUESTION:
        reason = f"{_REASON[kind]}: {question}" if question else f"{_REASON[kind]}: a required question"
        needed = (
            f'Your answer to "{question}". It is saved to your candidate facts and reused on every form that asks it'
            if question else
            "Your answer, and the name of the question (pass it as --label; the job page shows its wording)"
        )
    elif kind == CAPTCHA:
        needed = "Apply on the site yourself, or skip it (jobo cannot pass the check)"
    elif kind == SIGNIN and why in bitwarden.REASONS:
        needed = (
            f"Fix Bitwarden for jobo ({why}; see the README section 'Job-site passwords (Bitwarden)') and answer "
            "'done' to queue the job once more; or sign in / create the account and apply yourself"
        )
    elif kind == SIGNIN:
        needed = (
            "Sign in or create the account yourself and apply; or fix it for jobo (for example sign the apply "
            "browser in to Google) and tell it"
        )
    else:
        needed = "Check the employer's confirmation email or portal: did the application go through?"
    return Need(kind=kind, reason=reason, needed=needed, question=question, link=link, detail=_clean(detail, 500),
                why=why)


def bitwarden_reason(detail: str | None) -> str:
    """The fixed Bitwarden reason a stuck verdict names ("Bitwarden is locked"), else "". Never a value:
    only the texts of bitwarden.REASONS are ever returned."""
    low = _clean(detail, 700).lower()
    return next((orig for key, orig in _BITWARDEN_REASONS.items() if key in low), "")


def extract_question(detail: str | None) -> str | None:
    """The label of the unanswered question in an agent's DETAIL, best effort."""
    d = _clean(detail, 700)
    if not d:
        return None
    q = _QUOTED_RE.search(d)
    if q and re.search(r"requires?\b", d[: q.start()], re.I):
        return q.group(1)
    for m in blockers._PERSONAL_DATA.finditer(d):
        label = _PERSONAL_LABEL.get(m.group(0).strip().lower().rstrip("."))
        if label:
            return label
    if address_wall.is_address_wall(d):
        return "Street address / postal code"
    m = _QUESTION_RE.search(d)
    if m:
        got = re.sub(r"\s+", " ", m.group("q")).strip()
        return got if len(got) >= 3 else None
    return None


# ---------------------------------------------------------------------------
# Verdict -> kind (a fresh agent verdict or a stored legacy "<status>:<detail>")
# ---------------------------------------------------------------------------


def _is_personal_wall(detail: str) -> bool:
    return bool(blockers._PERSONAL_DATA.search(detail) and blockers._DEMANDS.search(detail))


def need_for_outcome(status: str | None, detail: str | None, job_url: str | None = None) -> Need | None:
    """The need a verdict from the agent (or a legacy stored one) names, else None.

    Reads the same wordings module4/blockers.py reads, so a wall that used to be
    dropped (or retried and charged) is listed instead. Anything a person cannot
    clear stays out: a signed-out LinkedIn, a policy skip, a Google Form limited
    to one organisation, a budget that ran out, a posting with no web form.
    """
    from module4 import linkedin_session

    st = (status or "").strip().lower()
    d = detail or ""
    if st not in _AGENT_STATUSES:
        return None
    if linkedin_session.is_signed_out_outcome(st, d):
        return None  # the browser's state, never the job's
    if identity_walls.names_wall_host(d):
        return None  # an identity-wall site (jobs.apple.com) is dropped by policy, not listed
    if blockers._ESCALATED_BUDGET_STILL_EXHAUSTED.search(d) or blockers._ORG_ONLY_FORM.search(d):
        return None
    if blockers.photo_required(d):
        return None  # skipped by rule (GHO-60), not waiting for an answer
    if st in ("captcha_failed", "captcha_wall") and blockers.site_outage(d):
        return None  # an outage page or a rate limit, not a challenge: an ordinary charged retry
    if st == "captcha_failed":
        return None if blockers._is_easy_apply_invisible_recaptcha(d) else _make(CAPTCHA, d, link=job_url)
    if st == "captcha_wall":
        return _make(CAPTCHA, d, link=job_url)
    if blockers.address_park(d) or _is_personal_wall(d) or blockers._MISSING_FACT.search(d) \
            or blockers._NO_TRUE_OPTION.search(d):
        return _make(QUESTION, d, question=extract_question(d), link=job_url)
    if google_forms.is_signin_wall(d):
        form = google_forms.find_form_url(d)
        return _make(SIGNIN, d, link=form or job_url, why="a Google Form behind Google sign-in")
    if (
        blockers._EXTERNAL_IDENTITY_ONLY.search(d)
        or (blockers._ACCOUNT_EXISTS.search(d) and blockers._RECOVERY_FAILED.search(d))
        or blockers._ACCOUNT_WALL.search(d)
        or blockers._UNDELIVERABLE_CODE.search(d)
        or _NO_ACCOUNT_PASSWORD.search(d)
    ):
        return _make(SIGNIN, d, link=job_url, why=bitwarden_reason(d) if _NO_ACCOUNT_PASSWORD.search(d) else "")
    if blockers._NO_WEB_FORM.search(d) and not blockers._email_apply_on():
        return None
    if blockers.bot_wall(d):
        return _make(CAPTCHA, d, link=job_url, why="bot protection")
    return None


# ---------------------------------------------------------------------------
# Stored status <-> need
# ---------------------------------------------------------------------------


def status_for(need: Need, detail: str) -> str:
    """module4_last_status for a listed job: 'needs_you:<kind>[ (<hint>)] | <question or -> | <detail>'."""
    question = _clean(need.question, 120).replace("|", "/") or "-"
    hint = f" ({_clean(need.why, 60).replace('(', '').replace(')', '').replace('|', '/')})" if need.why else ""
    return f"{STATUS_PREFIX}{need.kind}{hint} | {question} | {_clean(detail or need.detail, 800)}"[:600]


def is_answered(last_status: str | None) -> bool:
    return (last_status or "").strip().startswith(ANSWERED_PREFIX)


def is_park_status(last_status: str | None) -> bool:
    """A stored park written by this feature or one of its predecessors."""
    return (last_status or "").partition(":")[0].strip().lower() in PARK_STATUSES


def is_canonical(last_status: str | None) -> bool:
    """A status that already says what it waits for (no rewrite needed)."""
    return is_park_status(last_status) or captcha_walls.is_parked(last_status)


def _parse_marker(s: str, job_url: str | None) -> Need | None:
    kind_part, _, rest = s[len(STATUS_PREFIX):].partition("|")
    kind, _, hint = kind_part.strip().partition("(")  # 'captcha (bot protection)'
    kind = kind.strip()
    if kind not in KINDS:
        return None
    question, _, detail = rest.partition("|")
    question = question.strip()
    detail = detail.strip()
    if kind == SIGNIN and google_forms.is_signin_wall(detail):
        job_url = google_forms.find_form_url(detail) or job_url  # link to the form, not the job page
    return _make(kind, detail, question=None if question in ("", "-") else question, link=job_url,
                 why=hint.rstrip(") ").strip())


def need_for_status(last_status: str | None, job_url: str | None = None) -> Need | None:
    """THE predicate on a stored module4_last_status: the need it waits for, or None."""
    s = (last_status or "").strip()
    if not s:
        return None
    if s.startswith(STATUS_PREFIX):
        return _parse_marker(s, job_url)
    if address_wall.is_parked(s):
        detail = s[len(address_wall.STATUS_PREFIX):].strip()
        return _make(QUESTION, detail, question=extract_question(detail) or "Street address / postal code",
                     link=job_url)
    if captcha_walls.is_parked(s):
        return _make(CAPTCHA, s.partition("|")[2].strip(), link=job_url,
                     why=f"on {s[len(captcha_walls.STATUS_PREFIX):].split('|', 1)[0].strip()}")
    if google_forms.is_parked(s):
        form = google_forms.parked_form_url(s)
        return _make(SIGNIN, s.partition("|")[2].strip(), link=form or job_url,
                     why="a Google Form behind Google sign-in")
    if sent_park.is_parked(s):
        return _make(SENT_CHECK, s[len(sent_park.STATUS_PREFIX):].strip(), link=job_url)
    status, _, detail = s.partition(":")
    if status.strip().lower() in _AGENT_STATUSES:
        return need_for_outcome(status, detail, job_url)
    return None


def is_listed(last_status: str | None) -> bool:
    return need_for_status(last_status) is not None


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


def list_needs(session: Session) -> list[tuple[JobModel, Need]]:
    """Every job waiting for a person, by kind then id."""
    rows = (
        session.query(JobModel)
        .filter(JobModel.should_apply.is_(True), JobModel.applied.isnot(True))
        .filter(JobModel.module4_closed_at.is_(None))
        .filter(JobModel.module4_last_status.isnot(None))
        .order_by(JobModel.id)
        .all()
    )
    out = [(j, n) for j in rows if (n := need_for_status(j.module4_last_status, j.job_url))]
    out.sort(key=lambda p: (KINDS.index(p[1].kind), p[0].id))
    return out


def get_need(session: Session, job_id: int) -> tuple[JobModel, Need] | None:
    """The job and its need, or None when this job is not on the list."""
    job = session.get(JobModel, job_id)
    if job is None or not job.should_apply or job.applied or job.module4_closed_at is not None:
        return None
    need = need_for_status(job.module4_last_status, job.job_url)
    return (job, need) if need else None


def norm_label(text: str | None) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))


# ---------------------------------------------------------------------------
# Leaving the list: answer, skip, applied, check (`jobo needs ...`)
# ---------------------------------------------------------------------------


class NeedsError(Exception):
    """A `jobo needs` command cannot do what was asked; the message says why."""


@dataclass
class AnswerResult:
    kind: str
    label: str | None = None
    saved_to: str | None = None  # facts file, when the answer was saved
    requeued: tuple[int, ...] = ()  # the job and any similar listed job, queued once more
    applied: bool = False  # the person confirmed it was sent: marked applied
    message: str = ""


_YES = frozenset({"yes", "y", "sent", "applied", "went through", "it went through", "yes it was sent"})
_NO = frozenset({"no", "n", "not sent", "not applied", "did not go through", "didn't go through", "unsent"})


def _day(today=None) -> str:
    from datetime import date

    return (today or date.today()).isoformat()


def _need_or_raise(session: Session, job_id: int) -> tuple[JobModel, Need]:
    got = get_need(session, job_id)
    if got is None:
        raise NeedsError(f"job {job_id} is not on the needs-you list (see `jobo needs`)")
    return got


def _requeue(session: Session, job: JobModel, label: str, today, note: str) -> None:
    """Queue a listed job once more: attempts and should_apply untouched, status says it was answered."""
    from module4 import persist

    persist.mark_status(session, job, f"{ANSWERED_PREFIX} {label} ({_day(today)}) | {note}"[:600])


def answer(session: Session, job_id: int, text: str, *, label: str | None = None, today=None) -> AnswerResult:
    """`jobo needs answer JOB TEXT`. The text is stored as given (trimmed); jobo writes none of it."""
    from policy import personal

    job, need = _need_or_raise(session, job_id)
    text = (text or "").strip()
    if not text:
        raise NeedsError("the answer is empty")
    if need.kind == CAPTCHA:
        raise NeedsError(
            f"job {job_id} is stopped by a captcha; an answer cannot pass it. Apply on the site yourself and run "
            f"`jobo needs applied {job_id}`, or `jobo needs skip {job_id}`, or try it deliberately with "
            f"`jobo apply --job-id {job_id}`"
        )
    if need.kind == SENT_CHECK:
        word = " ".join(text.lower().split()).strip(" .!")
        if word in _YES:
            mark_applied_by_user(session, job_id, today=today)
            return AnswerResult(SENT_CHECK, applied=True, message=f"job {job_id}: marked applied (you confirmed it was sent)")
        if word in _NO:
            _requeue(session, job, "not sent", today, "you confirmed it was not sent; queued once more")
            return AnswerResult(SENT_CHECK, requeued=(job_id,), message=f"job {job_id}: queued again (you said it was not sent)")
        raise NeedsError(f"job {job_id} may have been sent: answer yes (it went through) or no (it did not)")
    if need.kind == SIGNIN:
        _requeue(session, job, "sign-in fixed", today, text[:200])
        return AnswerResult(SIGNIN, requeued=(job_id,), message=f"job {job_id}: queued again once (note kept on the job, nothing saved to your facts)")
    # question
    clean = personal.clean_label(label or need.question or "")
    if not clean:
        raise NeedsError(
            f"job {job_id}: jobo could not tell which question this is; name it with --label \"<the question>\""
        )
    try:
        saved = personal.save_answer(clean, text)
    except ValueError as e:
        raise NeedsError(str(e)) from e
    same = [
        j for j, n in list_needs(session)
        if n.kind == QUESTION and j.id != job_id and norm_label(n.question) == norm_label(clean)
    ]
    for j in [job, *same]:
        _requeue(session, j, clean, today, "your answer is saved in the candidate facts; queued once more")
    ids = (job_id, *(j.id for j in same))
    return AnswerResult(
        QUESTION, label=clean, saved_to=str(saved), requeued=ids,
        message=f"saved \"{clean}\" to your candidate facts; queued once more: " + ", ".join(f"job {i}" for i in ids),
    )


def skip(session: Session, job_id: int, *, today=None) -> str:
    """`jobo needs skip JOB`: dropped for good."""
    from module4 import persist

    job, need = _need_or_raise(session, job_id)
    persist.mark_status(
        session, job, f"skipped: user skipped it from the needs-you list ({_day(today)}) | {need.kind}: {need.reason}"[:600]
    )
    persist.drop_permanently(session, job)
    return f"job {job_id}: skipped, dropped for good"


def mark_applied_by_user(session: Session, job_id: int, *, on=None, today=None) -> str:
    """`jobo needs applied JOB [--on DATE]`: the person applied themselves."""
    from datetime import date, datetime

    from module4 import persist

    job, _ = _need_or_raise(session, job_id)
    day = on or date.today()
    if day > date.today():
        raise NeedsError(f"--on {day.isoformat()} is in the future")
    when = None if day == date.today() else datetime.combine(day, datetime.min.time())
    persist.mark_applied(
        session, job, status=f"submitted: by the user, from the needs-you list ({_day(today or day)})", submitted_at=when
    )
    return f"job {job_id}: marked applied ({day.isoformat()}); it will not be sent again and replies are tracked"


@dataclass
class CheckResult:
    looked_at: int = 0
    closed: tuple[int, ...] = ()
    still_open: int = 0
    unknown: int = 0
    skipped: int = 0  # not a LinkedIn posting: nothing to check without a browser


PACE_SEC = 3.0
_sleep = None  # tests replace it; None means time.sleep


def check(session: Session, *, limit: int | None = None, pace: float | None = None) -> CheckResult:
    """`jobo needs check`: drop listed jobs whose LinkedIn posting has closed. No model, no browser.

    One HTTP GET each (module4/preflight.py: only an exact known closed phrase counts), paced. A job
    whose page cannot be read, or is not a LinkedIn posting, stays on the list untouched.
    """
    import time

    from module4 import persist, preflight

    pause = PACE_SEC if pace is None else pace
    sleeper = _sleep or time.sleep
    res = CheckResult()
    closed: list[int] = []
    rows = list_needs(session)
    if limit:
        rows = rows[:limit]
    first = True
    for job, need in rows:
        url = str(job.job_url or "")
        if not preflight._is_linkedin_job_url(url):
            res.skipped += 1
            continue
        if not first and pause > 0:
            sleeper(pause)
        first = False
        res.looked_at += 1
        pf = preflight.check_job_open(url)
        if pf.should_skip:
            persist.mark_closed(session, job, status="closed", detail=f"{pf.reason} (was waiting for you: {need.kind})")
            closed.append(job.id)
        elif pf.checked:
            res.still_open += 1
        else:
            res.unknown += 1
    res.closed = tuple(closed)
    return res
