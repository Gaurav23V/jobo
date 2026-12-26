"""Model usage limits, shared by the triage stage (module3) and the apply stage (module4).

Every model step goes through OpenCode: OpenKodo's ``deepseek-v4.1-flash-1214`` (with a
thinking variant: high for scoring and applying, max for cover letters and the fact-check)
unless that model is unavailable, then ``opencode-go/deepseek-v4.1-flash``. A step is
overridable by environment, separately per step (module3 scoring / letters, module4 apply).
jobo has no usage thresholds of its own and never pauses ahead of a limit. It runs on the
step's primary model until the model itself says it is out of usage (or cannot be used:
credentials, rate limit, provider error, transport), then switches to the backup model and
comes back when the limit's reset time has passed. This module holds what both stages need:

  * classifying an unavailable answer: an OpenCode `error` or `retry` event of type
    provider.quota / provider.go-limit / provider.free-limit (the limits), or provider.auth /
    provider.rate-limit / provider.internal / provider.transport (unavailable too, never a
    deadline to wait out);
  * resolving each step's model with its thinking variant (`-m provider/model#high|max`),
    and the block-file key (the base model, no variant, so one refused key blocks all levels);
  * reading WHEN the limit resets: `retry-after` / `retryAfterMs` of the error, "resets in
    39m", "resets 3:20am (Asia/Kolkata)". Best effort; otherwise a cool-down
    (JOBO_MODEL_BLOCK_SEC, default 3600 s);
  * one block file, `<state dir>/model_blocked_until` (reads the old `claude_blocked_until`
    when the new name is absent), keyed by model id, that every stage and every parallel lane
    reads and writes under a file lock;
  * an append-only event log (`model_events.jsonl`, same dir) that `jobo status` and the run
    report read to say when jobo switched models.

No model call is made here and nothing here sleeps or waits.
"""

from __future__ import annotations

import json
import logging
import os
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:  # POSIX only; jobo supports macOS and Linux
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parents[1]
DEFAULT_MODEL = "openkodo/deepseek-v4.1-flash-1214"
DEFAULT_FALLBACK_MODEL = "opencode-go/deepseek-v4.1-flash"
BLOCKED_FILE = "model_blocked_until"
LEGACY_BLOCKED_FILE = "claude_blocked_until"  # read-only compatibility with older state dirs
EVENTS_FILE = "model_events.jsonl"
DEFAULT_BLOCK_SEC = 3600
MIN_BLOCK_SEC = 60
MAX_BLOCK_SEC = 7 * 24 * 3600  # a typo like 1e12 must not overflow datetime
_JUST_PASSED = timedelta(minutes=10)

QUOTA_ERROR = "provider.quota"
GO_LIMIT_ERROR = "provider.go-limit"
FREE_LIMIT_ERROR = "provider.free-limit"
AUTH_ERROR = "provider.auth"
RATE_LIMIT_ERROR = "provider.rate-limit"
INTERNAL_ERROR = "provider.internal"
TRANSPORT_ERROR = "provider.transport"
LIMIT_ERROR_TYPES = frozenset({QUOTA_ERROR, GO_LIMIT_ERROR, FREE_LIMIT_ERROR})
# Everything that means "this model cannot answer now, switch to the backup": the usage
# limits plus refused credentials, long rate limits and provider/transport failures. OpenCode
# retries rate-limit/internal/transport events by itself; a short 429 (concurrency_limit or
# retry-after up to SHORT_RATE_LIMIT_MAX_SEC) is a wait-and-retry signal, not a switch.
UNAVAILABLE_ERROR_TYPES = LIMIT_ERROR_TYPES | frozenset({
    AUTH_ERROR, RATE_LIMIT_ERROR, INTERNAL_ERROR, TRANSPORT_ERROR,
})
SHORT_RATE_LIMIT_MAX_SEC = 60

# Thinking levels the custom provider understands; they go in the model id as `#variant`.
KNOWN_THINKING_LEVELS = ("high", "max")
STEP_ENV = {
    "scoring": ("JOBO_SCORING_MODEL", "JOBO_SCORING_THINKING", "high"),
    "letters": ("JOBO_LETTER_MODEL", "JOBO_LETTER_THINKING", "max"),
    "apply": ("JOBO_APPLY_MODEL", "JOBO_APPLY_THINKING", "high"),
}
FALLBACK_MODEL_ENV = "JOBO_APPLY_FALLBACK_MODEL"
FALLBACK_THINKING_ENV = "JOBO_APPLY_FALLBACK_THINKING"


def is_limit_error(error_type: str | None) -> bool:
    return (error_type or "") in LIMIT_ERROR_TYPES


def is_unavailable_error(error_type: str | None) -> bool:
    return (error_type or "") in UNAVAILABLE_ERROR_TYPES


def is_short_rate_limit(error: dict | None) -> bool:
    """True for a 429 that means "busy right now, wait a moment", not "out of usage".

    OpenCode reports every 429 as provider.rate-limit with the provider's response body
    attached. A concurrency-limit 429 (code/body says concurrency_limit or concurrency limit),
    or any 429 whose retry-after is missing or at most SHORT_RATE_LIMIT_MAX_SEC, is transient:
    callers retry the same model with a short growing wait and jitter before using the backup.
    A 429 that says the account is out of usage/quota/credit, or a retry-after longer than
    that, is a real limit and stays unavailable.
    """
    if not isinstance(error, dict):
        return False
    if str(error.get("type") or "") != RATE_LIMIT_ERROR:
        return False
    message = str(error.get("message") or "")
    response = _as_dict(error.get("response"))
    body_raw = response.get("body")
    body_text = body_raw if isinstance(body_raw, str) else json.dumps(body_raw or {})
    text = f"{message} {body_text}"
    if find_usage_limit(text) or is_limit_notice(message):
        return False
    low = text.lower()
    if any(word in low for word in ("quota", "usage limit", "insufficient_quota", "insufficient credit",
                                    "out of credit", "payment required", "billing", "credit balance",
                                    "credits", "exhausted")):
        return False
    if "concurrency_limit" in low or "concurrency limit" in low:
        return True
    until = reset_from_error(error)
    if until is not None:
        seconds = (until - datetime.now(timezone.utc)).total_seconds()
        return seconds <= SHORT_RATE_LIMIT_MAX_SEC
    # Reset wording only in a nested body message or a raw HTTP header text.
    now = datetime.now(timezone.utc)
    parsed = parse_reset_text(text, now)
    if parsed is not None and (parsed - now).total_seconds() > SHORT_RATE_LIMIT_MAX_SEC:
        return False
    header = re.search(r"retry-after[\"']?\s*[:=]\s*[\"']?(\d+)", text, re.I)
    if header and float(header.group(1)) > SHORT_RATE_LIMIT_MAX_SEC:
        return False
    # A plain 429 without a retry-after says nothing about the account being out of usage.
    return error.get("status") in (429, "429", None)


# --- which models and thinking --------------------------------------------------------


def block_key(model: str | None) -> str:
    """The block-file key of a model: the base id, without the `#variant`."""
    return (model or "").strip().split("#", 1)[0]


def _validate_variant(variant: str, setting: str) -> str:
    if variant not in KNOWN_THINKING_LEVELS:
        raise ValueError(
            f"{setting}={variant!r} is not a known thinking level "
            f"({', '.join(KNOWN_THINKING_LEVELS)})"
        )
    return variant


def resolve_model(model_value: str, thinking_setting: str | None, default_thinking: str | None,
                  *, setting: str = "model", thinking_name: str = "thinking") -> str:
    """A full `provider/model` id with its `#variant`, from a model value and a thinking
    setting (None = unset, "" = no variant, "high"/"max" = that level).

    A variant already in the model value is kept unless a non-empty thinking setting names
    another; an explicitly empty thinking setting drops any variant.
    """
    value = (model_value or "").strip()
    base, has_hash, inline = value.partition("#")
    base = base.strip()
    if not base:
        raise ValueError(f"{setting} names no model")
    if thinking_setting is not None:
        chosen = thinking_setting.strip()
        if not chosen:
            return base  # explicitly empty: no variant at all
        return f"{base}#{_validate_variant(chosen, thinking_name)}"
    if has_hash:
        inline = inline.strip()
        if not inline:
            raise ValueError(f"{setting}={value!r} has an empty thinking variant")
        return f"{base}#{_validate_variant(inline, setting)}"
    if default_thinking:
        return f"{base}#{_validate_variant(default_thinking, thinking_name)}"
    return base


def step_model(step: str) -> str:
    """The primary model of a step (scoring / letters / apply), with its thinking variant."""
    model_env, think_env, default_thinking = STEP_ENV[step]
    value = os.environ.get(model_env, "").strip() or DEFAULT_MODEL
    return resolve_model(value, os.environ.get(think_env), default_thinking,
                         setting=model_env, thinking_name=think_env)


def fallback_model(step: str = "apply") -> str:
    """The backup model of a step, with a thinking variant: the fallback setting keeps its
    own `#variant` when it has one, else JOBO_APPLY_FALLBACK_THINKING wins, else the step's
    own thinking level (same as its primary model)."""
    value = os.environ.get(FALLBACK_MODEL_ENV, "").strip() or DEFAULT_FALLBACK_MODEL
    explicit = os.environ.get(FALLBACK_THINKING_ENV)
    if explicit is not None:
        return resolve_model(value, explicit, None, setting=FALLBACK_MODEL_ENV,
                             thinking_name=FALLBACK_THINKING_ENV)
    if "#" in value:
        return resolve_model(value, None, None, setting=FALLBACK_MODEL_ENV,
                             thinking_name=FALLBACK_THINKING_ENV)
    _, think_env, default_thinking = STEP_ENV[step]
    thinking = os.environ.get(think_env)
    if thinking is None:
        thinking = default_thinking
    return resolve_model(value, thinking, None, setting=FALLBACK_MODEL_ENV,
                         thinking_name=think_env)


def primary_model() -> str:
    return step_model("apply")


def scoring_model() -> str:
    return step_model("scoring")


def letter_model() -> str:
    return step_model("letters")


def short_name(model: str) -> str:
    """A plain name for a model id, including old stored ids (claude/sonnet, claude-agent/...)."""
    low = (model or "").lower()
    if "openkodo" in low:
        return "OpenKodo"
    if low.startswith(("claude/", "claude-agent/", "claude-code/")):
        if "sonnet" in low:
            return "Sonnet"
        if "opus" in low:
            return "Opus"
        if "haiku" in low:
            return "Haiku"
        return "Claude"
    if "sonnet" in low:
        return "Sonnet"
    if "opus" in low:
        return "Opus"
    if "haiku" in low:
        return "Haiku"
    if "deepseek" in low:
        return "DeepSeek"
    if low.startswith("opencode-go/"):
        return "OpenCode Go"
    return model or "?"


def state_dir() -> Path:
    raw = os.environ.get("JOBO_OPENCODE_STATE_DIR", "").strip()
    return Path(raw) if raw else REPO / "data"


# --- reading a reset time out of a limit --------------------------------------------------

_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_RESET_REL_RE = re.compile(r"resets?\s+in\s+((?:\d+\s*(?:d|days?|h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)\b[\s,]*(?:and\s+)?)+)",
                           re.I)
_REL_PART_RE = re.compile(r"(\d+)\s*(d|days?|h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)\b", re.I)
_RESET_WALL_RE = re.compile(
    r"resets?\s+(?:at\s+)?(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s*(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<min>\d{2}))?\s*(?P<ampm>[ap])\.?m\.?"
    r"(?:\s*\((?P<tz>[A-Za-z_]+(?:/[A-Za-z_+\-0-9]+)*|UTC|GMT)\))?", re.I)
# A provider's own limit notice printed as the whole answer (no `error` event): anchored at the
# start, so a model quoting a site ("usage limit reached" on an application form) is not one.
_NOTICE_RE = re.compile(
    r"^\s*(?:error:\s*)?(?:you(?:'ve| have) (?:hit|reached) your|you(?:'re| are) out of|claude(?: ai)? usage limit"
    r"|opencode go (?:[\w-]+ )*usage limit)", re.I)
_EPOCH_RE = re.compile(r"usage limit reached\s*\|\s*(\d{9,11})", re.I)


def _seconds_to_until(seconds: float, now: datetime) -> datetime | None:
    try:
        sec = float(seconds)
    except (TypeError, ValueError):
        return None
    if sec != sec or sec <= 0:  # NaN or not in the future
        return None
    return now + timedelta(seconds=min(sec, MAX_BLOCK_SEC))


def _local_tz():
    return datetime.now().astimezone().tzinfo


def parse_reset_text(text: str | None, now: datetime | None = None) -> datetime | None:
    """The reset time a limit message names, as an aware UTC datetime, or None.

    Understands "resets in 39m" / "resets in 2h 5m", "resets 3:20am (Asia/Kolkata)",
    "resets 5pm", "resets Dec 24, 5pm", and "usage limit reached|<epoch seconds>". A wall time
    means its next occurrence in the named zone (this machine's zone when none is named)."""
    if not text:
        return None
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    text = str(text).replace("\u2019", "'").replace("\u00a0", " ")
    m = _EPOCH_RE.search(text)
    if m:
        try:
            when = datetime.fromtimestamp(int(m.group(1)), timezone.utc)
        except (OverflowError, OSError, ValueError):
            when = None
        if when and when > now:
            return min(when, now + timedelta(seconds=MAX_BLOCK_SEC))
    m = _RESET_REL_RE.search(text)
    if m:
        total = 0
        for num, unit in _REL_PART_RE.findall(m.group(1)):
            unit = unit.lower()
            total += int(num) * (86400 if unit.startswith("d") else 3600 if unit.startswith("h")
                                 else 60 if unit.startswith("m") else 1)
        return _seconds_to_until(total, now)
    m = _RESET_WALL_RE.search(text)
    if not m:
        return None
    hour, minute = int(m.group("hour")), int(m.group("min") or 0)
    if not (1 <= hour <= 12 and minute < 60):
        return None
    hour = hour % 12 + (12 if m.group("ampm").lower() == "p" else 0)
    tz = _local_tz()
    if m.group("tz"):
        name = m.group("tz")
        try:
            if name.upper() in ("UTC", "GMT"):
                tz = timezone.utc
            else:
                from zoneinfo import ZoneInfo
                tz = ZoneInfo(name)
        except Exception:  # noqa: BLE001 - unknown zone: fall back to this machine's
            tz = _local_tz()
    local_now = now.astimezone(tz)
    try:
        if m.group("mon"):
            month = _MONTHS.get(m.group("mon")[:3].lower())
            if not month:
                return None
            cand = local_now.replace(month=month, day=int(m.group("day")), hour=hour, minute=minute,
                                     second=0, microsecond=0)
            if cand <= local_now:
                cand = cand.replace(year=cand.year + 1)
        else:
            cand = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if cand <= local_now:
                if local_now - cand < _JUST_PASSED:  # clock skew, not "this time tomorrow"
                    return now + timedelta(seconds=MIN_BLOCK_SEC)
                cand += timedelta(days=1)
    except ValueError:  # Feb 30, Feb 29 in a non-leap year ...
        return None
    until = cand.astimezone(timezone.utc)
    return until if until - now <= timedelta(seconds=MAX_BLOCK_SEC) else None


def _as_dict(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def reset_from_error(error: dict | None, now: datetime | None = None) -> datetime | None:
    """When the limit behind an OpenCode `error` event ends, or None when it says nothing usable.

    Sources, first that works: the `retry-after` header (seconds) in `error.response.body`
    (a JSON *string*) or `error.response.headers` (provider.go-limit); `error.retryAfterMs`
    (provider.free-limit, provider.quota); "resets in 39m" / "resets 3:20am (Asia/Kolkata)"
    in the message or the body's message."""
    if not isinstance(error, dict):
        return None
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    response = _as_dict(error.get("response"))
    body = _as_dict(response.get("body"))
    for headers in (_as_dict(body.get("headers")), _as_dict(response.get("headers"))):
        for key, value in headers.items():
            if str(key).lower() == "retry-after":
                until = _seconds_to_until(value, now)
                if until:
                    return until
    retry_ms = error.get("retryAfterMs")
    if isinstance(retry_ms, (int, float, str)):
        try:
            until = _seconds_to_until(float(retry_ms) / 1000.0, now)
        except ValueError:
            until = None
        if until:
            return until
    for text in (body.get("message"), error.get("message")):
        until = parse_reset_text(text, now)
        if until:
            return until
    return None


# --- provider out-of-usage wording printed as text (not an OpenCode error event) ---------

# A Team or Enterprise seat names whose limit it is: "your org's monthly spend limit".
_OWNER = r"(?:(?:org|organization|team|channel|workspace)'s\s+)?"
_SUBSCRIPTION_LIMIT_RE = re.compile(
    r"hit your " + _OWNER + r"(?:(?:session|weekly|usage|monthly|spend|opus|sonnet|haiku|fable|5-hour|five-hour)\s+)*limit"
    r"|reached your " + _OWNER + r"(?:(?:session|weekly|monthly|spend|opus|sonnet|haiku|fable|5-hour|five-hour)\s+)+limit"
    r"|usage limit reached"
    r"|(?:session|weekly|monthly|5-hour|five-hour)\s+(?:usage\s+)?limit\s+(?:reached|exceeded)"
    r"|out of (?:extra )?usage"
    r"|reached your (?:\w+\s+)*usage limit",
    re.I)


def find_usage_limit(*texts: str | None) -> str | None:
    """The line of the first text that says the provider account is out of usage, or None.

    A provider may word it as "You've hit your session limit · resets 3:20am (Asia/Kolkata)"
    (also weekly/usage) or "usage limit reached|<epoch>". The exact stream is not known, so
    callers pass the message, stdout and stderr alike; the match is case-insensitive and
    treats the curly apostrophe as a plain one."""
    for text in texts:
        if not text:
            continue
        norm = str(text).replace("\u2019", "'").replace("\u00a0", " ")
        match = _SUBSCRIPTION_LIMIT_RE.search(norm)
        if match:
            start = norm.rfind("\n", 0, match.start()) + 1
            end = norm.find("\n", match.end())
            return " ".join(norm[start:end if end >= 0 else len(norm)].split())[:300]
    return None


def is_limit_notice(text: str | None) -> bool:
    """True when a short piece of output IS a provider's out-of-usage notice."""
    norm = " ".join(str(text or "").replace("\u2019", "'").split())
    return bool(norm) and len(norm) <= 300 and bool(_NOTICE_RE.match(norm)) \
        and find_usage_limit(norm) is not None


# --- the shared block file --------------------------------------------------------------------


def block_seconds() -> int:
    """JOBO_MODEL_BLOCK_SEC (the cool-down used when no reset time can be read), or the default
    (logged) when it is not a positive number. A typo in a setting must never crash the job
    that just hit a limit."""
    raw = os.environ.get("JOBO_MODEL_BLOCK_SEC", "").strip()
    if not raw:
        return DEFAULT_BLOCK_SEC
    try:
        value = int(float(raw))
        if value <= 0:
            raise ValueError(raw)
        if value > MAX_BLOCK_SEC:
            logger.warning("JOBO_MODEL_BLOCK_SEC=%r is more than a week; using %d.", raw, MAX_BLOCK_SEC)
            return MAX_BLOCK_SEC
        return value
    except (ValueError, OverflowError):
        logger.warning("JOBO_MODEL_BLOCK_SEC=%r is not a positive number of seconds; using %d.", raw, DEFAULT_BLOCK_SEC)
        return DEFAULT_BLOCK_SEC


@contextmanager
def _locked():
    """Exclusive lock for the block file's read-modify-write (parallel lanes and triage share it)."""
    lock_file = None
    try:
        path = state_dir() / (BLOCKED_FILE + ".lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = open(path, "a+")
        if fcntl is not None:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
    except OSError as e:
        logger.warning("Could not lock %s: %s", BLOCKED_FILE, e)
    try:
        yield
    finally:
        if lock_file is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(lock_file, fcntl.LOCK_UN)
            finally:
                lock_file.close()


def _read_blocked_path(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    models = data.get("models") if isinstance(data, dict) else None
    return models if isinstance(models, dict) else {}


def _read_blocked() -> dict:
    models = _read_blocked_path(state_dir() / BLOCKED_FILE)
    if models:
        return models
    return _read_blocked_path(state_dir() / LEGACY_BLOCKED_FILE)


def _entry_until(entry) -> datetime | None:
    try:
        until = datetime.fromisoformat(str((entry or {})["until"]))
    except (KeyError, ValueError, TypeError):
        return None
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until


def blocked_until(model: str | None = None, now: datetime | None = None) -> datetime | None:
    """When `model` (default: the primary) may be tried again, or None when it is not blocked."""
    key = block_key(model or primary_model())
    until = _entry_until(_read_blocked().get(key))
    return until if until and until > (now or datetime.now(timezone.utc)) else None


def block_model(model: str, reason: str, *, seconds: int | None = None,
                until: datetime | None = None) -> datetime:
    """Block `model` (keyed by its base id, no thinking variant) until the limit's real reset
    time (`until`, when it could be read), else for `seconds` (default: the
    JOBO_MODEL_BLOCK_SEC cool-down). At least 60 s, at most a week.
    Safe against concurrent writers: the read-modify-write holds a file lock, the replace is atomic."""
    model = block_key(model)
    now = datetime.now(timezone.utc)
    if until is not None:
        source = "reset time"
        sec = (until.astimezone(timezone.utc) - now).total_seconds()
    else:
        source = "cool-down"
        sec = seconds if seconds is not None else block_seconds()
    end = now + timedelta(seconds=min(max(MIN_BLOCK_SEC, sec), MAX_BLOCK_SEC))
    with _locked():
        models = {m: e for m, e in _read_blocked().items() if blocked_until(m)}
        prior = _entry_until(models.get(model))
        if prior and prior > end and until is None:
            end = prior  # a blind cool-down never shortens a block that is known to run longer
        models[model] = {"until": end.isoformat(), "reason": (reason or "")[:300],
                         "written_at": now.isoformat(), "source": source}
        try:
            path = state_dir() / BLOCKED_FILE
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps({"models": models}), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            logger.warning("Could not write %s: %s", BLOCKED_FILE, e)
    return end


def choose_model(now: datetime | None = None) -> str:
    """The model the next job starts on: the primary one, unless it is blocked. When both
    are blocked, whichever comes back first."""
    primary, fallback = primary_model(), fallback_model()
    p_until = blocked_until(primary, now)
    if block_key(primary) == block_key(fallback) or not p_until:
        return primary
    f_until = blocked_until(fallback, now)
    return primary if f_until and f_until > p_until else fallback


def all_blocked(now: datetime | None = None) -> bool:
    """True when every model jobo may use is blocked (the apply stage's primary and fallback)."""
    primary, fallback = primary_model(), fallback_model()
    if not blocked_until(primary, now):
        return False
    return block_key(primary) == block_key(fallback) or bool(blocked_until(fallback, now))


def other_model(model: str, now: datetime | None = None) -> str | None:
    """The model to switch to from `model` (a limit hit with no action taken), or None when
    there is none: same model configured twice, or the other one is blocked too."""
    primary, fallback = primary_model(), fallback_model()
    if block_key(primary) == block_key(fallback):
        return None
    key = block_key(model)
    target = fallback if key == block_key(primary) else primary if key == block_key(fallback) else None
    if target is None or blocked_until(target, now):
        return None
    return target


def both_blocked_message(now: datetime | None = None, left: int | None = None) -> str:
    """One clear line for the log: who is blocked until when, and what stays queued."""
    parts = []
    for model in dict.fromkeys((primary_model(), fallback_model())):
        until = blocked_until(model, now)
        if until:
            parts.append(f"{short_name(model)} until {until.astimezone().strftime('%H:%M')}")
    text = "Both models are out of usage (" + ", ".join(parts) + ")"
    if left is not None:
        text += f"; {left} job(s) left queued for the next run"
    return text


# --- the event log `jobo status` / the run report read ----------------------------------------


def log_event(kind: str, model: str, *, stage: str, until: datetime | None = None, detail: str = "") -> None:
    """Append one JSON line (never raises): kind is 'limit' (a model hit its limit)."""
    record = {"at": datetime.now(timezone.utc).isoformat(), "kind": kind, "model": model, "stage": stage,
              "until": until.isoformat() if until else None, "detail": (detail or "")[:200]}
    try:
        path = state_dir() / EVENTS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")  # one short write: atomic enough with O_APPEND
    except OSError as e:
        logger.warning("Could not write %s: %s", EVENTS_FILE, e)


def read_events(since: datetime | None = None, limit: int = 500) -> list[dict]:
    """Recorded events, oldest first, with `at`/`until` parsed to aware datetimes."""
    try:
        lines = (state_dir() / EVENTS_FILE).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-limit:]:
        try:
            rec = json.loads(line)
            rec["at"] = datetime.fromisoformat(rec["at"])
            rec["until"] = datetime.fromisoformat(rec["until"]) if rec.get("until") else None
        except (ValueError, KeyError, TypeError):
            continue
        if since is None or rec["at"] >= since:
            out.append(rec)
    return out


def record_limit(model: str, reason: str, *, stage: str, until: datetime | None = None) -> datetime:
    """A model hit its usage limit: block it (until the real reset time when known, else the
    cool-down) and, the first time, log the switch. Returns when it may be tried again.
    (Calls already running when the limit hits report it too: those add no second event.)"""
    already = blocked_until(model)
    end = block_model(model, reason, until=until)
    if not already:
        log_event("limit", model, stage=stage, until=end, detail=reason)
    return end
