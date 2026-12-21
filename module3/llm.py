"""The LLM behind Module 3: Claude Code (`claude -p`), always.

JOBO_LLM_BACKEND may be unset or `claude`; any other value is an error (the Hermes backend
was removed after commit df19a5c and can be recovered from git history).
"""

from __future__ import annotations

import os
from typing import TypeVar

from pydantic import BaseModel

from module3 import claude_client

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


def generate_structured(
    *,
    system_instruction: str,
    user_text: str,
    response_model: type[T],
    model: str | None = None,
) -> T:
    check_backend()
    return claude_client.generate_structured(
        system_instruction=system_instruction,
        user_text=user_text,
        response_model=response_model,
        model=model,
    )
