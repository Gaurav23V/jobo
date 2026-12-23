"""The person jobo applies for: contact details, profile and resume.

Nothing personal lives in the code. Everything about the candidate is read from
a local, gitignored directory (``personal/`` at the repo root, or the directory
named by ``JOBO_PERSONAL_DIR``):

    personal/candidate.json     structured facts (name, email, phone, links,
                                school aliases, city aliases, ...)
    personal/candidate_facts.md the "Candidate facts" block shown to the apply
                                agent (free text, single source of truth)
    personal/profile.md         module3 profile (intro, experience, projects)
    personal/resume.tex         LaTeX source of the resume (./setup.sh builds resume.pdf
                                from it; its text is given to the cover letter call)
    personal/resume.pdf         the one resume every application uploads
                                (JOBO_DEFAULT_RESUME_PDF names another file)
    personal/secrets.json       no longer holds job-site passwords (they live only
                                in Bitwarden, see module4/bitwarden.py). Old
                                `account_password` / `site_passwords` keys are
                                ignored; `jobo passwords import` moves them.

``personal.example/`` (committed) holds the same files for a fictional person.
``./setup.sh`` writes ``personal/`` from your answers.

If no ``personal/`` exists, the example directory is used so that imports,
tests and ``jobo doctor`` still work, but ``is_example()`` is then True and the
commands that act for the candidate (triage, apply) refuse to run.
"""

from __future__ import annotations

import functools
import json
import os
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_DIR = REPO_ROOT / "personal.example"
DEFAULT_DIR = REPO_ROOT / "personal"

CANDIDATE_FILE = "candidate.json"
FACTS_FILE = "candidate_facts.md"
PROFILE_FILE = "profile.md"
RESUME_TEX_FILE = "resume.tex"
RESUME_PDF_FILE = "resume.pdf"
RESUME_PDF_ENV = "JOBO_DEFAULT_RESUME_PDF"
SECRETS_FILE = "secrets.json"


def personal_dir() -> Path:
    """Directory holding the candidate's local config."""
    raw = os.environ.get("JOBO_PERSONAL_DIR", "").strip()
    if raw:
        p = Path(raw).expanduser()
        return p if p.is_absolute() else (REPO_ROOT / p)
    if DEFAULT_DIR.is_dir():
        return DEFAULT_DIR
    return EXAMPLE_DIR


def is_example() -> bool:
    """True when jobo is running on the fictional example person."""
    try:
        return personal_dir().resolve() == EXAMPLE_DIR.resolve()
    except OSError:
        return False


def path(name: str) -> Path:
    return personal_dir() / name


@functools.lru_cache(maxsize=None)
def _load_json(p: str) -> dict[str, Any]:
    try:
        data = json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def candidate() -> dict[str, Any]:
    """Parsed candidate.json ({} when missing or unreadable)."""
    return _load_json(str(path(CANDIDATE_FILE)))


def get(key: str, default: Any = "") -> Any:
    value = candidate().get(key, default)
    return default if value is None else value


def full_name() -> str:
    return str(get("full_name", "")).strip()


def first_name() -> str:
    explicit = str(get("first_name", "")).strip()
    if explicit:
        return explicit
    name = full_name()
    return name.split()[0] if name else "the candidate"


def email() -> str:
    return str(get("email", "")).strip()


def home_country() -> str:
    """The country part of the candidate's location ("..., India"), for letters.

    Empty when the location is missing; callers then say "their home country"
    rather than invent a name.
    """
    location = str(get("location", "")).strip()
    if not location:
        return ""
    return location.rsplit(",", 1)[-1].strip() if "," in location else location


def upload_slug() -> str:
    """File-name stem for uploads, e.g. Alex_Example (letters/digits/_ only)."""
    explicit = str(get("upload_slug", "")).strip()
    base = explicit or full_name() or "Candidate"
    slug = "".join(c if c.isalnum() else "_" for c in base)
    slug = "_".join(p for p in slug.split("_") if p)
    return slug or "Candidate"


def answer_chain(key: str) -> tuple[list[str], list[str]]:
    """(triggers, options) for a ranked dropdown fallback, e.g. "school"/"city".

    candidate.json: {"answer_chains": {"school": {"triggers": [...],
    "options": [...]}}}. Triggers are what the agent may ask for; options are
    the honest site values to try, most specific first.
    """
    chain = (get("answer_chains", {}) or {}).get(key) or {}
    if not isinstance(chain, dict):
        return [], []
    clean = lambda xs: [str(x) for x in (xs or []) if str(x).strip()]
    return clean(chain.get("triggers")), clean(chain.get("options"))


def candidate_facts() -> str:
    """The free-text facts block the apply agent treats as ground truth."""
    try:
        text = path(FACTS_FILE).read_text(encoding="utf-8")
    except OSError:
        return ""
    return text.strip("\n")


ANSWERS_HEADER = "Answers you gave jobo (jobo needs answer; reuse them on any form):"


def clean_label(label: str) -> str:
    """One line, no ':' (it ends the label in the facts file), no surrounding punctuation."""
    return " ".join(str(label or "").replace(":", "-").split()).strip(" -")


def save_answer(label: str, answer: str) -> Path:
    """Record an answer the person gave, as a line of the private candidate facts.

    The apply agent reads candidate_facts.md as ground truth (module4/prompts*.py), and the
    code-side guards (policy/made_up_values.py, module4/guards/fact_guard.py) read the same
    text, so a value saved here is both usable and allowed on every later form. The line goes
    under ANSWERS_HEADER as '- <label>: <answer>' (extra lines of a multi-line answer are
    indented two spaces, like the rest of the file); the same label (ignoring case and
    spacing) replaces its line instead of adding another. The answer is stored as given, only
    trimmed. Never writes into personal.example/, whatever the environment says.
    """
    if is_example():
        raise SystemExit(
            f"jobo: refusing to write an answer into the example person's facts ({personal_dir()}); "
            "run ./setup.sh or point JOBO_PERSONAL_DIR at your own config"
        )
    label = clean_label(label)
    lines_in = [ln.rstrip() for ln in str(answer or "").strip().splitlines() if ln.strip()]
    if not label or not lines_in:
        raise ValueError("an answer needs a label and some text")
    entry = [f"- {label}: {lines_in[0].strip()}"] + [f"  {ln.strip()}" for ln in lines_in[1:]]

    target = path(FACTS_FILE)
    try:
        text = target.read_text(encoding="utf-8")
        mode = target.stat().st_mode & 0o777
    except FileNotFoundError:
        text, mode = "", 0o600
    lines = text.splitlines()
    head = next((i for i, ln in enumerate(lines) if ln.strip() == ANSWERS_HEADER), None)
    if head is None:
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ([""] if lines else []) + [ANSWERS_HEADER] + entry
    else:
        end = head + 1
        while end < len(lines) and (lines[end].startswith("- ") or lines[end].startswith("  ")):
            end += 1
        starts = [i for i in range(head + 1, end) if lines[i].startswith("- ")] + [end]
        for a, b in zip(starts, starts[1:]):
            if clean_label(lines[a][2:].split(":", 1)[0]).lower() == label.lower():
                lines[a:b] = entry
                break
        else:
            lines[end:end] = entry
    # The facts are private: the temp file is born 0600 (mkstemp opens it O_CREAT|O_EXCL, mode 0600,
    # under a unique name) and only then takes the live file's mode, so it is never readable by others
    # even for a moment and two writers never share a temp name.
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def profile_path() -> Path:
    return path(PROFILE_FILE)


def resume_tex_path() -> Path:
    return path(RESUME_TEX_FILE)


def resume_pdf_path() -> Path:
    return path(RESUME_PDF_FILE)


def final_resume_path(override: str | None = None) -> Path:
    """The one resume every application uploads: JOBO_DEFAULT_RESUME_PDF when set, else
    personal/resume.pdf. Resolved on every call, so it is always the current file.

    `override` replaces the environment value (doctor reads it from .env)."""
    raw = (os.environ.get(RESUME_PDF_ENV, "") if override is None else override).strip()
    if not raw:
        return resume_pdf_path().resolve()
    p = Path(raw).expanduser()
    return (p if p.is_absolute() else REPO_ROOT / p).resolve()


def final_resume_problem() -> str | None:
    """Why nothing may be scored or applied to right now, None when the resume is there.

    A JOBO_DEFAULT_RESUME_PDF that names no file is a problem too: another resume is
    never substituted for the one asked for."""
    p = final_resume_path()
    try:
        if p.is_file() and p.stat().st_size:
            return None
    except OSError:
        pass
    named = f" (named by {RESUME_PDF_ENV})" if os.environ.get(RESUME_PDF_ENV, "").strip() else ""
    return f"resume PDF missing or empty: {p}{named}. Put your final resume there (./setup.sh can build it)"


def legacy_secret_passwords() -> tuple[str, dict[str, str]]:
    """Old job-site passwords still sitting in secrets.json: (standard, {host: pw}).

    Job-site passwords now live only in Bitwarden and jobo ignores these keys.
    The one reader left is ``jobo passwords import`` (and the doctor warning),
    which moves them into the vault. secrets.json only: no environment variable.
    Never log or print the values.
    """
    data = _load_json(str(path(SECRETS_FILE)))
    standard = str(data.get("account_password") or "")
    raw = data.get("site_passwords")
    sites: dict[str, str] = {}
    if isinstance(raw, dict):
        sites = {
            str(host).lower().strip(" ."): str(pw)
            for host, pw in raw.items()
            if "." in str(host).strip(" .") and pw
        }
    return standard, sites


def has_legacy_passwords() -> bool:
    """True if secrets.json still holds an account_password or site_passwords."""
    standard, sites = legacy_secret_passwords()
    return bool(standard or sites)


def reload() -> None:
    """Forget cached files (tests and setup use this after writing new ones)."""
    _load_json.cache_clear()


def require_real(action: str) -> None:
    """Refuse to act for the fictional example person, or without a password."""
    if is_example() and not os.environ.get("JOBO_ALLOW_EXAMPLE_PERSON"):
        raise SystemExit(
            f"jobo {action}: refusing to act for the fictional example person "
            f"({personal_dir()}). Run ./setup.sh to write {DEFAULT_DIR}, or point "
            "JOBO_PERSONAL_DIR at your own config."
        )
