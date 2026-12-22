"""The LLM behind Module 3: Claude Code (`claude -p`), and DeepSeek when the subscription is out.

JOBO_LLM_BACKEND may be unset or `claude`; any other value is an error (the Hermes backend
was removed after commit df19a5c and can be recovered from git history).

jobo has no usage thresholds. Triage runs on the Sonnet subscription until `claude -p` says it
is out of usage; that limit is written to the shared block file (policy/model_limits.py, the same
key the apply stage reads), and the call, and every call until the reset time, goes to the
fallback model (JOBO_APPLY_FALLBACK_MODEL, default opencode-go/deepseek-v4.1-flash, through
`opencode run`: module3/opencode_triage.py). When that is out of usage too, ModelsOutOfUsage
stops the stage; the jobs stay unscored for the next run. Only the subscription limit switches
models: any other Claude failure is still a failure.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import NamedTuple, TypeVar

from pydantic import BaseModel

from module3 import claude_client, opencode_triage
from policy import model_limits

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

REMOVED_BACKEND_NOTE = (
    "Triage always runs on the claude CLI; the Hermes backend was removed after commit df19a5c "
    "(recover it from git history). Unset JOBO_LLM_BACKEND, or set it to claude"
)


def backend() -> str:
    return os.environ.get("JOBO_LLM_BACKEND", "").strip().lower() or "claude"


def backend_error() -> str | None:
    """A message when JOBO_LLM_BACKEND names anything but `claude`."""
    raw = os.environ.get("JOBO_LLM_BACKEND", "").strip()
    if raw and raw.lower() != "claude":
        return f"JOBO_LLM_BACKEND={raw!r} is not supported. {REMOVED_BACKEND_NOTE}."
    return None


def check_backend() -> None:
    """Raise at triage start, before any job is touched, when the setting is not usable."""
    problem = backend_error()
    if problem:
        raise RuntimeError(problem)


def fit_model() -> str | None:
    """Model for the fit call; defaults to JOBO_CLAUDE_MODEL / sonnet."""
    return os.environ.get("JOBO_CLAUDE_FIT_MODEL", "").strip() or None


class ModelsOutOfUsage(RuntimeError):
    """Neither the Sonnet subscription nor the fallback model can answer right now.

    `reason` names who is blocked until when (no job counts); the stage stops early."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class StructuredResult(NamedTuple):
    value: BaseModel
    model: str  # the model that wrote it: "claude/sonnet", "opencode-go/deepseek-v4.1-flash"


def claude_model_name(model: str | None = None) -> str:
    """How a `claude -p` answer is recorded: the resolved model alias with a `claude/` prefix."""
    return f"claude/{model or claude_client.default_model()}"


# The model that answered the calling thread's last generate_structured(). A thread-local so the
# return value stays a plain model instance, as it always was (module5 and the tests rely on
# that), while the triage runner, which calls from worker threads, can still ask who answered.
_answered = threading.local()


def last_model() -> str | None:
    """Who answered this thread's last generate_structured(): "claude/sonnet",
    "opencode-go/deepseek-v4.1-flash"; None when it raised or none ran yet."""
    return getattr(_answered, "model", None)


def structured_call(
    *,
    system_instruction: str,
    user_text: str,
    response_model: type[T],
    model: str | None = None,
) -> StructuredResult:
    """generate_structured() plus the name of the model that answered."""
    _answered.model = None
    value = generate_structured(
        system_instruction=system_instruction,
        user_text=user_text,
        response_model=response_model,
        model=model,
    )
    return StructuredResult(value, last_model())


def generate_structured(
    *,
    system_instruction: str,
    user_text: str,
    response_model: type[T],
    model: str | None = None,
) -> T:
    """The one entry point for a structured model call: Sonnet, else the fallback model.

    Sonnet is skipped when the shared block file says the subscription is out of usage. A
    subscription limit hit here is written to that file (so the apply stage starts on the
    fallback too) and the same call is answered by the fallback model. A limit of the fallback
    model is recorded as well and raises ModelsOutOfUsage, as does a call with both blocked
    already (nothing is run then). The answering model is available as last_model() (or use
    structured_call())."""
    check_backend()
    _answered.model = None
    subscription, fallback = model_limits.subscription_model(), model_limits.fallback_model()
    subscription_out = bool(model_limits.blocked_until(subscription))
    if not subscription_out:
        try:
            value = claude_client.generate_structured(
                system_instruction=system_instruction,
                user_text=user_text,
                response_model=response_model,
                model=model,
            )
            _answered.model = claude_model_name(model)
            return value
        except claude_client.ClaudeLimitError as e:
            until = model_limits.record_limit(subscription, e.message, stage="triage", until=e.until)
            logger.warning(
                "%s is out of usage (%s); triage continues on %s until %s.",
                model_limits.short_name(subscription), e.message,
                model_limits.short_name(fallback), until.astimezone().strftime("%H:%M"),
            )
    if fallback == subscription or model_limits.blocked_until(fallback):
        raise ModelsOutOfUsage(_out_message())
    try:
        value = opencode_triage.generate_structured(
            system_instruction=system_instruction,
            user_text=user_text,
            response_model=response_model,
            model=fallback,
        )
    except opencode_triage.DeepSeekLimitError as e:
        model_limits.record_limit(fallback, e.message, stage="triage", until=e.until)
        raise ModelsOutOfUsage(_out_message()) from e
    except opencode_triage.DeepSeekUnavailable as e:
        raise ModelsOutOfUsage(
            f"{model_limits.short_name(subscription)} is out of usage and {model_limits.short_name(fallback)} "
            f"cannot run ({e})"
        ) from e
    _answered.model = fallback
    return value


def _out_message() -> str:
    """E.g. "Both models are out of usage (Sonnet until 14:20, DeepSeek until 13:05)". Built from the
    triage's own pair (subscription_model, fallback_model), which is what this module blocks."""
    parts = []
    for name in dict.fromkeys((model_limits.subscription_model(), model_limits.fallback_model())):
        until = model_limits.blocked_until(name)
        if until:
            parts.append(f"{model_limits.short_name(name)} until {until.astimezone().strftime('%H:%M')}")
    return "Both models are out of usage (" + ", ".join(parts) + ")"
