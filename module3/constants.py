"""Tunable defaults for Module 3 (jobo triage)."""

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

FIT_SCORE_MIN_APPLY = 3

# The profile and resume live in the candidate's local, gitignored personal/
# directory (policy/personal.py). JOBO_PROFILE_CONTEXT_PATH still wins, but only
# when it names a file that exists.
DEFAULT_ARTIFACTS_REL = Path("data/module3/artifacts")


def _env_path(name: str) -> Path | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (REPO_ROOT / p)


def profile_context_path() -> Path:
    from policy import personal

    p = _env_path("JOBO_PROFILE_CONTEXT_PATH")
    return p if p is not None and p.is_file() else personal.profile_path()


def artifacts_dir() -> Path:
    raw = os.environ.get("JOBO_ARTIFACTS_DIR", "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (REPO_ROOT / p)
    return REPO_ROOT / DEFAULT_ARTIFACTS_REL


def min_fit_score_apply() -> int:
    raw = os.environ.get("JOBO_MIN_FIT_SCORE", "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return FIT_SCORE_MIN_APPLY
