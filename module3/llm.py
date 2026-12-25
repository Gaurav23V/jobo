"""The LLM behind Module 3: OpenCode, with OpenKodo primary and OpenCode Go as the backup.

`JOBO_LLM_BACKEND` may be unset or `opencode`; any other value is an error (the old Hermes
and CLI backends were removed and can be recovered from git history).

Every model step goes through `opencode run` (module3/opencode_triage.py). The step's model
and thinking level come from policy/model_limits.py:

  scoring  JOBO_SCORING_MODEL / JOBO_SCORING_THINKING  default openkodo/deepseek-v4.1-flash-1214#high
  letters  JOBO_LETTER_MODEL  / JOBO_LETTER_THINKING   default openkodo/deepseek-v4.1-flash-1214#max
  apply    JOBO_APPLY_MODEL   / JOBO_APPLY_THINKING    default openkodo/deepseek-v4.1-flash-1214#high
  backup   JOBO_APPLY_FALLBACK_MODEL (default opencode-go/deepseek-v4.1-flash), with the
           step's thinking level unless JOBO_APPLY_FALLBACK_THINKING or a `#variant` is set

jobo has no usage thresholds. A call runs on the step's primary model until that model says it
is unavailable (out of usage, refused credentials, rate limited, provider or transport error,
missing OpenKodo key); the base model id is blocked in the shared block file
(policy/model_limits.py, the same file the apply stage reads) and the call is answered by the
backup model. When both are blocked / unavailable the stage stops (ModelsOutOfUsage, exit 6)
and the jobs stay unscored for the next run.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import NamedTuple, TypeVar

from pydantic import BaseModel

from module3 import opencode_triage
from policy import model_limits

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

PURPOSES = ("scoring", "letters")

REMOVED_BACKEND_NOTE = (
    "Triage runs through OpenCode; the older backends were removed (recover one from git "
    "history if you must). Unset JOBO_LLM_BACKEND, or set it to opencode"
)


def backend() -> str:
    return "opencode"


def backend_error() -> str | None:
    """A message when JOBO_LLM_BACKEND names anything but `opencode`."""
    raw = os.environ.get("JOBO_LLM_BACKEND", "").strip()
    if raw and raw.lower() != "opencode":
        return f"JOBO_LLM_BACKEND={raw!r} is not supported. {REMOVED_BACKEND_NOTE}."
    return None


def check_backend() -> None:
    """Raise at triage start, before any job is touched, when the setting or a model setting
    is not usable (an unknown thinking level, say)."""
    problem = backend_error()
    if problem:
        raise RuntimeError(problem)
    for purpose in PURPOSES:
        try:
            model_limits.step_model(purpose)
            model_limits.fallback_model(purpose)
        except ValueError as e:
            raise RuntimeError(str(e)) from e


class ModelsOutOfUsage(RuntimeError):
    """Neither the step's primary model nor the backup can answer right now.

    `reason` names who is blocked until when (no job counts); the stage stops early."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class ModelSetupError(RuntimeError):
    """OpenCode itself could not start (missing binary, missing key, unusable sign-in store).

    This is a setup failure, not a model usage limit: nothing is blocked in the shared
    block file and the stage must fail (not report "models out of usage")."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class StructuredResult(NamedTuple):
    value: BaseModel
    model: str  # the full model id (with thinking variant) that wrote it


# The model that answered the calling thread's last generate_structured(). A thread-local so the
# return value stays a plain model instance, as it always was (module5 and the tests rely on
# that), while the triage runner, which calls from worker threads, can still ask who answered.
_answered = threading.local()


def last_model() -> str | None:
    """The full model id (with #variant) that answered this thread's last
    generate_structured(); None when it raised or none ran yet."""
    return getattr(_answered, "model", None)


def structured_call(
    *,
    system_instruction: str,
    user_text: str,
    response_model: type[T],
    purpose: str = "scoring",
) -> StructuredResult:
    """generate_structured() plus the name of the model that answered."""
    _answered.model = None
    value = generate_structured(
        system_instruction=system_instruction,
        user_text=user_text,
        response_model=response_model,
        purpose=purpose,
    )
    return StructuredResult(value, last_model())


def generate_structured(
    *,
    system_instruction: str,
    user_text: str,
    response_model: type[T],
    purpose: str = "scoring",
) -> T:
    """The one entry point for a structured model call: the step's primary model, else its backup.

    `purpose` is `scoring` (fit scoring, and other callers: module4/email_apply.py,
    module5/tracker.py) or `letters` (cover letter writing and its fact-check). The primary
    is skipped when the shared block file says it is unavailable for now.

    An unavailable answer from the primary (out of usage, auth / rate-limit / internal /
    transport, or no usable OpenKodo key) blocks that model in the shared file and the same
    call is answered by the backup. An unavailable backup is recorded too and raises
    ModelsOutOfUsage, as does a call with both already blocked (nothing is run then). Only
    invalid output, a timeout and ordinary failures retry within opencode_triage; an
    unavailable answer is never retried. The answering model is last_model() (or use
    structured_call())."""
    check_backend()
    _answered.model = None
    if purpose not in PURPOSES:
        raise ValueError(f"unknown purpose {purpose!r}; expected one of {', '.join(PURPOSES)}")
    primary = model_limits.step_model(purpose)
    backup = model_limits.fallback_model(purpose)
    primary_setup = ""
    primary_busy = ""
    if not model_limits.blocked_until(primary):
        try:
            value = opencode_triage.generate_structured(
                system_instruction=system_instruction,
                user_text=user_text,
                response_model=response_model,
                model=primary,
            )
            _answered.model = primary
            return value
        except opencode_triage.RateLimitBusy as e:
            # Short 429 (concurrency_limit / short retry-after): the same call was already
            # retried with growing waits; use the backup for THIS call only, never a block.
            primary_busy = str(e)
            logger.warning("%s is busy after retries (%s); using %s for this call (not blocked).",
                           model_limits.short_name(primary), e, model_limits.short_name(backup))
        except opencode_triage.ModelUnavailable as e:
            until = model_limits.record_limit(primary, e.message, stage="triage", until=e.until)
            logger.warning(
                "%s is unavailable (%s); triage continues on %s until %s.",
                model_limits.short_name(primary), e.message,
                model_limits.short_name(backup), until.astimezone().strftime("%H:%M"),
            )
        except opencode_triage.OpenCodeUnavailable as e:
            # A setup problem (missing key, binary or store), not a usage limit: do not
            # write a usage block; try the backup and fail the stage if OpenCode cannot start.
            primary_setup = str(e)
            logger.warning("%s cannot run (%s); trying %s.", primary, e,
                           model_limits.short_name(backup))
    if model_limits.block_key(backup) == model_limits.block_key(primary) \
            or model_limits.blocked_until(backup):
        if primary_setup:
            raise ModelSetupError(f"OpenCode cannot start for {primary}: {primary_setup}")
        if primary_busy:
            raise ModelsOutOfUsage(f"Both models are busy right now (short rate limit): {primary_busy}")
        raise ModelsOutOfUsage(_out_message(purpose))
    try:
        value = opencode_triage.generate_structured(
            system_instruction=system_instruction,
            user_text=user_text,
            response_model=response_model,
            model=backup,
        )
    except opencode_triage.RateLimitBusy as e:
        # Busy too, after its own retries: no usage block for either model; stop the stage.
        raise ModelsOutOfUsage(
            f"Both models are busy right now (short rate limit): {primary_busy or e}"
        ) from e
    except opencode_triage.ModelUnavailable as e:
        model_limits.record_limit(backup, e.message, stage="triage", until=e.until)
        if primary_setup:
            raise ModelSetupError(
                f"OpenCode cannot start for {primary}: {primary_setup}; "
                f"the backup {backup} is also out of usage"
            ) from e
        raise ModelsOutOfUsage(_out_message(purpose)) from e
    except opencode_triage.OpenCodeUnavailable as e:
        # Never record a usage block for a setup failure.
        raise ModelSetupError(
            f"OpenCode cannot start for {primary}: {primary_setup}" if primary_setup
            else f"{backup} cannot run: {e}"
        ) from e
    _answered.model = backup
    return value


def _out_message(purpose: str = "scoring") -> str:
    """E.g. "Both models are out of usage (OpenKodo until 14:20, DeepSeek until 13:05)". Built from
    the step's own pair (step_model, fallback_model), which is what this module blocks."""
    parts = []
    for name in dict.fromkeys((model_limits.step_model(purpose), model_limits.fallback_model(purpose))):
        until = model_limits.blocked_until(name)
        if until:
            parts.append(f"{model_limits.short_name(name)} until {until.astimezone().strftime('%H:%M')}")
    return "Both models are out of usage (" + ", ".join(parts) + ")"
