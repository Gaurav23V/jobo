"""Match one employer reply to the applied job it answers.

Signals (see `match_mail`): the company's brand word in the sender's domain,
the sender's display name, the subject (strong) or the body (medium); the ATS
tenant read from the job URL; the job title's words; and, as support only,
the sender being the same ATS vendor as the job URL. A match always needs at
least one company or tenant signal: a vendor alone, or a title alone, never
matches.

Times: ReplyMail.received_at is UTC (aware, or naive meaning UTC). A job's
`module4_submitted_at` / `last_seen_at` are naive local time (`datetime.now()`
in module4/persist.py), so they are converted to UTC before comparing. A reply
dated before the application was sent (minus 12 h of slack) cannot answer it.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import AbstractSet, Sequence

from module4 import otp_lookup as otp
from module5.mail_source import ReplyMail

SUBMISSION_SLACK = timedelta(hours=12)

# Ordinary words and giant brands: never enough on their own to identify an employer
# (a sender domain "block.com" is not proof of "Block Party Events").
COMMON_BRAND_WORDS = frozenset({
    "one", "box", "data", "meta", "apple", "amazon", "visa", "delta", "target", "square",
    "block", "scale", "notion", "open", "true", "google", "microsoft", "oracle",
    "adobe", "cisco", "intel", "stripe", "slack", "zoom", "uber", "lyft", "shell",
    "point", "base", "core", "link", "flow", "loop", "wave", "spark", "signal",
    "bridge", "atlas", "nova", "pulse", "forge", "cloud", "smart", "prime",
    "first", "next", "alpha", "beta", "omega", "apex", "bank", "pay", "health",
    "labs", "works", "group", "fusion", "vector", "matrix", "summit", "peak",
})
_ID_RE = re.compile(r"\b([a-z]{1,4})[-_ ]?(\d{3,})\b|\b(\d{5,})\b")

SENIORITY = {
    "senior", "sr", "junior", "jr", "lead", "staff", "principal", "associate",
    "intern", "internship", "trainee", "entry", "level", "mid", "ii", "iii", "iv",
}
TITLE_STOP = {
    "the", "and", "of", "for", "in", "at", "a", "an", "to", "with", "remote",
    "hybrid", "onsite", "full", "time", "part", "contract", "m", "f", "d", "w", "x",
}

# ATS vendor -> mail domains it sends from; and URL hosts that mean that vendor.
_VENDOR_MAIL_DOMAINS: dict[str, tuple[str, ...]] = {
    "greenhouse": ("greenhouse.io", "greenhouse-mail.io"),
    "lever": ("lever.co", "hire.lever.co"),
    "ashby": ("ashbyhq.com",),
    "workday": tuple(otp._WORKDAY_MAIL_DOMAINS),
    "smartrecruiters": ("smartrecruiters.com",),
    "icims": ("icims.com",),
    "workable": ("workablemail.com", "workable.com"),
    "taleo": ("taleo.net",),
    "linkedin": ("linkedin.com",),
}
_VENDOR_URL_HOSTS: dict[str, tuple[str, ...]] = {
    "greenhouse": ("greenhouse.io",),
    "lever": ("lever.co",),
    "ashby": ("ashbyhq.com",),
    "workday": (*otp._WORKDAY_MAIL_DOMAINS, "myworkdaysite.com"),
    "smartrecruiters": ("smartrecruiters.com",),
    "icims": ("icims.com",),
    "workable": ("workable.com",),
    "taleo": ("taleo.net",),
    "linkedin": ("linkedin.com",),
}
# Tenant in the URL path (employer_tenants covers the hostname-style ones).
_PATH_TENANT_RES = (
    re.compile(r"^(?:job-)?boards(?:\.[a-z]+)?\.greenhouse\.io/([a-z0-9_-]+)"),
    re.compile(
        r"^boards(?:\.[a-z]+)?\.greenhouse\.io/embed/job_app\?(?:[^#]*&)?for=([a-z0-9_-]+)"
    ),
    re.compile(r"^jobs(?:\.[a-z]+)?\.lever\.co/([a-z0-9_-]+)"),
    re.compile(r"^jobs\.ashbyhq\.com/([a-z0-9_%-]+)"),
    re.compile(r"^apply\.workable\.com/([a-z0-9_-]+)"),
    re.compile(r"^(?:jobs|careers)\.smartrecruiters\.com/([a-z0-9_-]+)"),
)
_TENANT_SKIP = {"embed", "jobs", "job", "careers", "apply", "www"}


@dataclass
class JobInfo:
    id: int
    company: str
    title: str
    url: str
    brands: tuple[str, ...]
    tenants: tuple[str, ...]
    vendor: str | None
    title_words: tuple[str, ...]
    submitted_utc: datetime  # naive UTC
    acronyms: tuple[str, ...] = ()  # all-caps 2-3 letter words of the company name
    job_ids: frozenset[str] = frozenset()  # requisition / job numbers (R12345, 3000001)
    # One-word company that employer_brands drops (it is on the white-label ATS list,
    # e.g. a vendor that is also an employer): its plain name, for matching only
    # (sender name / subject / sender domain), never for query building.
    name_brand: str = ""


@dataclass
class MatchResult:
    job_id: int | None
    confidence: str  # 'high' | 'medium' | 'low'
    reason: str
    candidate_ids: tuple[int, ...] = field(default_factory=tuple)


# ------------------------------------------------------------------ times


def to_utc_naive(dt: datetime) -> datetime:
    """Aware -> UTC; naive is taken to be UTC already (mail times)."""
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def local_to_utc_naive(dt: datetime) -> datetime:
    """A naive local timestamp (jobs table) -> naive UTC."""
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def submission_time(row) -> datetime | None:
    """UTC time the application was sent: module4_submitted_at, else last_seen_at."""
    dt = row.module4_submitted_at or row.last_seen_at
    return local_to_utc_naive(dt) if dt else None


# -------------------------------------------------------------- job index


def _norm_word(w: str) -> str:
    return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w


def title_words(title: str) -> tuple[str, ...]:
    out = []
    for w in otp._words(title or ""):
        if w in SENIORITY or w in TITLE_STOP or w.isdigit():
            continue
        out.append(_norm_word(w))
    return tuple(dict.fromkeys(out))


def vendor_of_url(url: str) -> str | None:
    from urllib.parse import urlparse

    try:
        host = (urlparse(url or "").hostname or "").lower()
    except ValueError:
        return None
    for vendor, hosts in _VENDOR_URL_HOSTS.items():
        if any(host == h or host.endswith("." + h) for h in hosts):
            return vendor
    return None


def url_tenants(url: str) -> tuple[str, ...]:
    out = list(otp.employer_tenants([url]))
    bare = re.sub(r"^https?://", "", (url or "").lower())
    for rx in _PATH_TENANT_RES:
        m = rx.match(bare)
        if not m:
            continue
        t = re.sub(r"[^a-z0-9]", "", m.group(1))
        if (
            len(t) >= 3
            and not t.isdigit()
            and t not in _TENANT_SKIP
            and t not in otp._GENERIC_LABELS
            and t not in otp._NOT_A_BRAND
        ):
            out.append(t)
    return tuple(dict.fromkeys(out))


def extract_ids(text: str) -> frozenset[str]:
    """Requisition-style ids in a text: "R-12345" -> r12345 and 12345; "3000001"."""
    out: set[str] = set()
    for m in _ID_RE.finditer((text or "").lower()):
        if m.group(3):
            out.add(m.group(3))
        else:
            out.add(m.group(1) + m.group(2))
            if len(m.group(2)) >= 5:
                out.add(m.group(2))
    return frozenset(out)


def company_acronyms(company: str, brands: tuple[str, ...]) -> tuple[str, ...]:
    words = {w for b in brands for w in b.split()}
    return tuple(
        t
        for t in re.findall(r"[A-Za-z0-9]+", company or "")
        if t.isalpha() and t.isupper() and 2 <= len(t) <= 3 and t.lower() in words
    )


def job_info(row) -> JobInfo | None:
    sub = submission_time(row)
    if sub is None:
        return None
    brands = otp.employer_brands(row.company_name or "")
    name_brand = ""
    if not brands:
        # Only the names employer_brands drops BECAUSE they are on the hiring-vendor /
        # white-label list ("Oracle"): not generic-only names, job boards or mail
        # providers, which stay unmatched.
        words = otp._words(row.company_name or "")
        if len(words) == 1 and words[0] in otp._WHITE_LABEL_ATS and len(words[0]) >= 4:
            name_brand = words[0]
    return JobInfo(
        id=row.id,
        company=row.company_name or "",
        title=row.job_title or "",
        url=row.job_url or "",
        brands=brands,
        tenants=url_tenants(row.job_url or ""),
        vendor=vendor_of_url(row.job_url or ""),
        title_words=title_words(row.job_title or ""),
        submitted_utc=sub,
        acronyms=company_acronyms(row.company_name or "", brands),
        job_ids=extract_ids(f"{row.job_title or ''} {row.job_url or ''}"),
        name_brand=name_brand,
    )


# ------------------------------------------------------------ mail views


def _padded(words: Sequence[str]) -> str:
    return " " + " ".join(words) + " "


def _has(padded: str, phrase: str) -> bool:
    return f" {phrase} " in padded


class _MailView:
    """The mail's searchable forms, built once and shared across jobs."""

    def __init__(self, mail: ReplyMail):
        self.mail = mail
        self.subject = _padded(otp._words(mail.subject))
        self.display = _padded(otp._display_words(mail.from_hdr))
        self.body = _padded(otp._words(mail.text))
        self.subject_raw = mail.subject or ""
        self.name_raw = parseaddr(mail.from_hdr)[0]
        self.ids = extract_ids(f"{mail.subject} {(mail.text or '')[:4000]}")
        self.labels = otp._registrable_labels(mail.from_hdr)
        addr = parseaddr(mail.from_hdr)[1].lower()
        self.domain = addr.rpartition("@")[2]
        self.domain_labels = {
            re.sub(r"[^a-z0-9]", "", p) for p in self.domain.split(".") if p
        }
        self.sender_vendors = {
            v
            for v, doms in _VENDOR_MAIL_DOMAINS.items()
            if any(self.domain == d or self.domain.endswith("." + d) for d in doms)
        }
        self.is_board = "linkedin" in self.sender_vendors
        self.is_other_board = any(
            self.domain == d or self.domain.endswith("." + d)
            for d in otp.JOB_BOARD_DOMAINS
            if d != "linkedin.com"
        )
        self.is_board = self.is_board or self.is_other_board


def _title_hits(job: JobInfo, padded: str) -> bool:
    if not job.title_words:
        return False
    need = max(1, math.ceil(0.6 * len(job.title_words)))
    have = sum(1 for w in job.title_words if _has(padded, w) or _has(padded, w + "s"))
    return have >= need


def _title_count(job: JobInfo, padded: str) -> int:
    return sum(1 for w in job.title_words if _has(padded, w) or _has(padded, w + "s"))


def _generic_words() -> set[str]:
    return set(COMMON_BRAND_WORDS) | set(otp._GENERIC_LABELS) | set(otp._NOT_A_BRAND)


@dataclass
class _Score:
    job: JobInfo
    score: float = 0.0
    strong_company: bool = False
    body_company: bool = False
    title_subject: bool = False
    title_body: bool = False
    id_hit: bool = False
    tcount_subject: int = 0
    tcount_body: int = 0
    signals: list[str] = field(default_factory=list)

    @property
    def has_company(self) -> bool:
        return self.strong_company or self.body_company


_MAIL_PROVIDER_LABELS = frozenset({
    "google", "gmail", "googlemail", "outlook", "hotmail", "live", "microsoft", "office365",
    "yahoo", "icloud", "protonmail", "sendgrid", "mailgun", "amazonses", "mailchimp",
    "sparkpost", "calendly", "zoom", "linkedin",
})
_VIA_RE = re.compile(r"^\s*(.+?)\s+via\s+\S", re.IGNORECASE)


def _name_brand_hit(nb: str, view: _MailView) -> bool:
    """A vendor-named employer ("Oracle") matches by its own sender domain, or by a
    display name that starts with it. Never by subject or body, and never from another
    hiring vendor's, job board's or mail provider's mail ("Quillmark via Oracle Cloud",
    a calendar invite, an ATS notification) unless the display name starts with the
    name and the mail is not "<other> via <vendor>"."""
    via = _VIA_RE.match(view.name_raw or "")
    if via and re.sub(r"[^a-z0-9]", "", via.group(1).lower()) != nb:
        return False
    display_starts = re.match(rf"\s*{re.escape(nb)}\b", view.name_raw or "", re.IGNORECASE) is not None
    vendor_labels = set(otp._WHITE_LABEL_ATS) | _MAIL_PROVIDER_LABELS | {
        d.split(".")[0] for d in otp.JOB_BOARD_DOMAINS
    }
    blocked = (
        bool(view.sender_vendors - {nb})
        or view.is_other_board
        or any(label in vendor_labels and label != nb for label in view.labels)
    )
    if blocked:
        return display_starts
    return nb in view.labels or display_starts


def _score_job(job: JobInfo, view: _MailView) -> _Score | None:
    s = _Score(job)
    for brand in job.brands:
        compact = brand.replace(" ", "")
        if len(compact) <= 3:
            # Very short names: the sender's registrable domain label equals the name
            # exactly ("zub" from talent@zub.example), or an all-caps acronym of the
            # company name as a whole word in the sender's display name or the
            # subject. Never the body (too many unrelated hits).
            if compact not in _generic_words() and any(label == compact for label in view.labels):
                # The sender's registrable domain IS the short name ("zub.example").
                s.score += 3
                s.strong_company = True
                s.signals.append("company in sender domain")
            acr = compact.upper()
            if acr in job.acronyms:
                rx = re.compile(rf"(?<![A-Za-z0-9]){acr}(?![A-Za-z0-9])")
                if rx.search(view.name_raw):
                    s.score += 3
                    s.strong_company = True
                    s.signals.append("company acronym in sender name")
                if rx.search(view.subject_raw):
                    s.score += 3
                    s.strong_company = True
                    s.signals.append("company acronym in subject")
            continue
        in_display = _has(view.display, brand)
        in_subject = _has(view.subject, brand)
        in_body = _has(view.body, brand)
        if any(otp._label_is_brand(label, compact) for label in view.labels):
            s.score += 3
            s.strong_company = True
            s.signals.append("company in sender domain")
        elif " " in brand and (in_display or in_subject or in_body):
            # "Harbor Point Studio" mailing from harbor.example: the domain is the
            # first word, and the full name shows up in the mail itself.
            first = brand.split()[0]
            if len(first) >= 5 and first not in _generic_words() and first in view.labels:
                s.score += 3
                s.strong_company = True
                s.signals.append("company in sender domain (first word)")
        if in_display:
            s.score += 3
            s.strong_company = True
            s.signals.append("company in sender name")
        if in_subject:
            s.score += 3
            s.strong_company = True
            s.signals.append("company in subject")
        if in_body:
            s.score += 1.5
            s.body_company = True
            s.signals.append("company in body")
    if job.name_brand and _name_brand_hit(job.name_brand, view):
        s.score += 3
        s.strong_company = True
        s.signals.append("company name (sender domain or name)")
    for tenant in job.tenants:
        if (
            tenant in view.domain_labels
            or _has(view.subject, tenant)
            or _has(view.display, tenant)
        ):
            s.score += 3
            s.strong_company = True
            s.signals.append(f"ATS tenant {tenant}")
            break
        # In the body only (e.g. a link) the tenant is a medium signal, and on a
        # job board's mail, whose body names many employers, no signal at all.
        if not view.is_board and _has(view.body, tenant):
            s.score += 1.5
            s.body_company = True
            s.signals.append(f"ATS tenant {tenant} in body")
            break
    if not s.has_company:
        return None
    # Job-board mail (not LinkedIn Easy Apply) is full of other companies' names:
    # a body-only mention proves nothing there.
    if view.is_other_board and not s.strong_company:
        return None
    if job.vendor and job.vendor in view.sender_vendors:
        s.score += 1
        s.signals.append(f"sender is {job.vendor}")
    s.id_hit = bool(job.job_ids & view.ids)
    s.tcount_subject = _title_count(job, view.subject)
    s.tcount_body = _title_count(job, view.body)
    if _title_hits(job, view.subject):
        s.score += 3
        s.title_subject = True
        s.signals.append("title in subject")
    elif _title_hits(job, view.body):
        s.score += 1.5
        s.title_body = True
        s.signals.append("title in body")
    return s


# ---------------------------------------------------------------- matching


def match_mail(
    mail: ReplyMail,
    jobs: Sequence[JobInfo],
    *,
    now: datetime | None = None,
    days: int | None = None,
    is_confirmation: bool = False,
    confirmed_ids: AbstractSet[int] = frozenset(),
) -> MatchResult:
    """Pick the one applied job this mail answers, or none.

    is_confirmation / confirmed_ids: for an application confirmation, a job that
    already has one is the less likely target when several jobs at the same
    company fit (one confirmation per application).
    """
    received = to_utc_naive(mail.received_at)
    if (
        days is not None
        and now is not None
        and received < to_utc_naive(now) - timedelta(days=days)
    ):
        return MatchResult(None, "low", f"older than {days} days")

    view = _MailView(mail)
    scored: list[_Score] = []
    for job in jobs:
        # A reply cannot predate the application it answers.
        if received < job.submitted_utc - SUBMISSION_SLACK:
            continue
        sc = _score_job(job, view)
        if sc is not None:
            scored.append(sc)
    if not scored:
        return MatchResult(None, "low", "no applied job matches the sender or text")

    cands = tuple(sorted(s.job.id for s in scored))
    scored.sort(key=lambda s: (-s.score, -s.job.submitted_utc.timestamp(), s.job.id))
    best = scored[0]
    tied = [s for s in scored if s.score == best.score]

    if len(tied) > 1:
        pool = tied
        basis: list[str] = []
        if is_confirmation:
            free = [t for t in pool if t.job.id not in confirmed_ids]
            if free and len(free) < len(pool):
                pool, basis = free, [*basis, "no confirmation yet"]
        with_id = [t for t in pool if t.id_hit]
        if with_id and len(with_id) < len(pool):
            pool, basis = with_id, [*basis, "job id"]
        top = max((t.tcount_subject, t.tcount_body) for t in pool)
        if top > (0, 0):
            best_titles = [t for t in pool if (t.tcount_subject, t.tcount_body) == top]
            if len(best_titles) < len(pool):
                pool, basis = best_titles, [*basis, "title words"]
        before = [t for t in pool if t.job.submitted_utc <= received] or pool
        pick = max(before, key=lambda t: (t.job.submitted_utc, t.job.id))
        if len(pool) == 1:
            conf = "high" if "job id" in basis else "medium"
            reason = f"{'; '.join(pick.signals)}; {len(tied)} jobs fit, chose by {', '.join(basis)}"
        else:
            conf = "low"
            reason = (
                f"{len(pool)} jobs fit equally ({', '.join(pick.signals)}); "
                "chose the latest application before the mail"
            )
    else:
        pick = best
        others_strong = any(s.strong_company for s in scored[1:])
        if not others_strong:
            conf = "high" if best.strong_company else "medium"
        else:
            conf = "high" if best.title_subject else "medium"
        reason = "; ".join(best.signals)

    # Only "the company is named in the subject", and the company has other
    # applications: that is a guess.
    company_sigs = {x for x in pick.signals if x.startswith(("company", "ATS tenant"))}
    only_subject = company_sigs == {"company in subject"} and not (
        pick.title_subject or pick.title_body or pick.id_hit
    )
    if conf == "medium" and only_subject and len(scored) > 1:
        conf = "low"
    return MatchResult(pick.job.id, conf, reason, cands)
