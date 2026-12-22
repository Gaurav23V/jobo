"""``jobo doctor``: is this machine ready to run jobo? One line per item.

Each check returns OK, MISSING, WARN or SKIP plus a fix hint. Exit 0 means
nothing is MISSING: WARN items are optional (cron, data backup), SKIP items
were not checked. With ``offline=True`` (``jobo doctor --offline``, used by
tests and fresh-clone checks) the items that need a real login - the Gmail
OAuth client and token, the LinkedIn session and OpenCode's sign-in (made with
`opencode auth login`) - report ``SKIP (needs login)`` instead of failing.

Job-site passwords live only in Bitwarden: the Bitwarden row checks that `bw` is
usable and the standard item exists in the jobo folder. `check_vault` reads the standard
item in memory to prove it exists; it never returns or prints it.

Hints and the schedule row follow the platform: ``brew`` on macOS, where runs
are manual for now (no cron is offered or expected).

Everything that touches the machine (PATH lookups, ``crontab -l``, the Ollama
HTTP API) goes through the injectable ``Probe`` so the regression suite can
run doctor without spawning processes or opening sockets.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from dotenv import dotenv_values

from policy import host, personal

REPO_ROOT = Path(__file__).resolve().parents[1]

OK, MISSING, WARN, SKIP = "OK", "MISSING", "WARN", "SKIP"
NEEDS_LOGIN = "SKIP (needs login)"

# Import names of the pyproject dependencies jobo uses at runtime.
PY_MODULES = (
    "click", "googleapiclient", "google_auth_oauthlib", "sqlalchemy", "bs4",
    "lxml", "dateutil", "dotenv", "playwright", "httpx", "pydantic",
    "websocket",
)
REQUIRED_FIELDS = ("full_name", "email", "phone", "location", "linkedin_url")
RESUME_SECTIONS = (r"\section{Programming Skills}", r"\section{Projects}")
CHROME_CANDIDATES = host.PATH_CANDIDATES
DEFAULT_OLLAMA_MODEL = "gemma3:4b"  # module2/ollama_client.py
DEFAULT_OLLAMA_HOST = "http://127.0.0.1:11434"
CRON_MARKER = "scripts/daily_pipeline.sh"


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""
    hint: str = ""


@dataclass
class Probe:
    """Side-effecting lookups, replaceable in tests."""

    which: Callable[[str], str | None] = shutil.which
    crontab: Callable[[], str | None] = None  # type: ignore[assignment]
    ollama_tags: Callable[[str], list[str] | None] = None  # type: ignore[assignment]
    home: Callable[[], Path] = Path.home
    # opencode binary -> why it cannot run the apply model (not signed in, model not
    # offered), or None when it can.
    opencode_problem: Callable[[str], str | None] = None  # type: ignore[assignment]
    # opencode binary -> why the fallback model cannot be used (a warning: the fallback is optional).
    opencode_fallback_problem: Callable[[str], str | None] = None  # type: ignore[assignment]
    # () -> module4.bitwarden.VaultCheck: is Bitwarden usable (bw installed, unlocked, standard item present).
    vault_check: Callable[[], object] = None  # type: ignore[assignment]
    platform: str = field(default_factory=lambda: sys.platform)
    # macOS: the folders searched for browser apps (default /Applications, ~/Applications).
    app_dirs: Callable[[], list[Path]] = None  # type: ignore[assignment]

    @property
    def macos(self) -> bool:
        return host.is_macos(self.platform)

    def chrome(self, override: str = "") -> str | None:
        return host.find_chrome(override, platform=self.platform, which=self.which, app_dirs=self.app_dirs())

    def __post_init__(self):
        real_probe = self.opencode_problem is None
        if real_probe:
            self.opencode_problem = read_opencode_problem
        if self.opencode_fallback_problem is None:
            # A probe with its own opencode answer never runs the real CLI for the fallback either.
            self.opencode_fallback_problem = read_opencode_fallback_problem if real_probe else (lambda binary: None)
        if self.vault_check is None:
            # Like the opencode probe: a probe with its own answers never runs the real `bw`.
            self.vault_check = read_vault_check if real_probe else _vault_not_probed
        if self.crontab is None:
            self.crontab = read_crontab
        if self.ollama_tags is None:
            self.ollama_tags = fetch_ollama_tags
        if self.app_dirs is None:
            self.app_dirs = lambda: host.mac_app_dirs(self.home())


def read_crontab(timeout: float | None = None) -> str | None:
    """Current user's crontab text ('' when none), None when crontab is absent.

    `timeout` (seconds) is for callers that must not hang (`jobo status`); a slow
    crontab then raises subprocess.TimeoutExpired. The doctor passes none."""
    if not shutil.which("crontab"):
        return None
    proc = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=timeout)
    return proc.stdout if proc.returncode == 0 else ""


def read_vault_check():
    """The real Bitwarden check (runs `bw status` and one `bw list items`)."""
    from module4 import bitwarden

    return bitwarden.check_vault()


def _vault_not_probed():
    from module4 import bitwarden

    return bitwarden.VaultCheck(True, "ready", "not probed")


BITWARDEN_UNLOCK_COMMAND = "mkdir -p -m 700 ~/.config/jobo && (umask 077; bw unlock --raw > ~/.config/jobo/bw_session)"
BITWARDEN_FIXES = {
    "locked": f"unlock once: {BITWARDEN_UNLOCK_COMMAND} (or export BW_SESSION), see README 'Job-site passwords (Bitwarden)'",
    "not_logged_in": "log in once: bw login",
    "not_installed": "install the Bitwarden CLI (https://bitwarden.com/help/cli/) or set JOBO_BW_BIN",
    "unsafe_session": "keep the session file outside the repo, a regular file, mode 600: chmod 600 ~/.config/jobo/bw_session",
    "no_answer": "run `bw status` yourself to see why it does not answer",
    "folder_ambiguous": "two Bitwarden folders have the jobo name: rename or delete one (JOBO_BW_FOLDER names the folder jobo uses)",
}


def bitwarden_hint(state: str) -> str:
    if state == "no_standard_item":
        from module4 import bitwarden

        return (f"the item {bitwarden.standard_item_name()!r} must be in the Bitwarden folder "
                f"{bitwarden.folder_name()!r} (JOBO_BW_FOLDER): create it there or move it there "
                "(see README), or run `jobo passwords import`")
    return BITWARDEN_FIXES.get(state, "see README 'Job-site passwords (Bitwarden)'")


def read_opencode_problem(binary: str) -> str | None:
    from module4 import opencode_driver

    return opencode_driver.auth_problem(binary) or opencode_driver.model_problem(binary)


def read_opencode_fallback_problem(binary: str) -> str | None:
    """Why the fallback model cannot be used, None when it can or when it is the primary itself."""
    from module4 import opencode_driver

    fallback = opencode_driver.fallback_model()
    if fallback == opencode_driver.primary_model():
        return None
    return opencode_driver.auth_problem(binary, fallback) or opencode_driver.model_problem(binary, fallback, "JOBO_APPLY_FALLBACK_MODEL")


def fetch_ollama_tags(host: str) -> list[str] | None:
    """Model names the Ollama server has pulled, None when unreachable."""
    try:
        with urllib.request.urlopen(host.rstrip("/") + "/api/tags", timeout=3) as r:
            data = json.loads(r.read())
    except (OSError, ValueError):
        return None
    return [m.get("name", "") for m in data.get("models", [])]


# Hints for the tools jobo shells out to, per platform.
LATEX_APT = "sudo apt install latexmk texlive-latex-extra texlive-fonts-recommended"
LATEX_BREW = "brew install texlive (large; TinyTeX is much smaller, see README 'LaTeX on macOS')"


def pandoc_hint(probe: Probe) -> str:
    return "brew install pandoc" if probe.macos else "install: sudo apt install pandoc (or https://pandoc.org/installing.html)"


def pdfinfo_hint(probe: Probe) -> str:
    return "brew install poppler" if probe.macos else "sudo apt install poppler-utils"


def latex_hint(probe: Probe) -> str:
    return LATEX_BREW if probe.macos else LATEX_APT


def ollama_install_hint(probe: Probe) -> str:
    if probe.macos:
        return "install: brew install ollama ; then: brew services start ollama"
    return "install: curl -fsSL https://ollama.com/install.sh | sh ; then: ollama serve"


def settings(root: Path) -> dict[str, str]:
    """.env values with the process environment on top (as main.py loads them)."""
    env_file = root / ".env"
    values = {k: v or "" for k, v in dotenv_values(env_file).items()} if env_file.is_file() else {}
    values.update(os.environ)
    return values


def model_matches(model: str, tags: list[str]) -> bool:
    want = model if ":" in model else model + ":latest"
    return want in tags or model in tags


def resume_sections_missing(tex: Path) -> list[str]:
    text = tex.read_text(encoding="utf-8", errors="replace")
    return [s for s in RESUME_SECTIONS if s not in text]


def linkedin_signed_in(profile: Path) -> bool:
    """li_at cookie present in the profile (name only; values stay encrypted)."""
    db = profile / "Default" / "Cookies"
    if not db.is_file():
        return False
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
        try:
            row = con.execute(
                "SELECT count(*) FROM cookies WHERE name='li_at' AND host_key LIKE '%linkedin.com'"
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return False
    return bool(row and row[0])


def _example_email() -> str:
    try:
        return json.loads((personal.EXAMPLE_DIR / personal.CANDIDATE_FILE).read_text())["email"]
    except (OSError, ValueError, KeyError):
        return ""


def run_checks(root: Path = REPO_ROOT, *, offline: bool = False, probe: Probe | None = None) -> list[Check]:
    probe = probe or Probe()
    cfg = settings(root)
    personal.reload()
    checks: list[Check] = []
    add = lambda *a: checks.append(Check(*a))

    missing_mods = [m for m in PY_MODULES if importlib.util.find_spec(m) is None]
    if missing_mods:
        add("python deps", MISSING, "not importable: " + ", ".join(missing_mods), "run: uv sync")
    else:
        add("python deps", OK, f"{len(PY_MODULES)} modules importable")

    pdir = personal.personal_dir()
    present = [n for n in (personal.CANDIDATE_FILE, personal.FACTS_FILE, personal.PROFILE_FILE,
                           personal.RESUME_TEX_FILE, personal.RESUME_PDF_FILE, personal.SECRETS_FILE)
               if (pdir / n).is_file()]
    if personal.is_example():
        add("personal config", MISSING, f"using the fictional example ({pdir.name}/)",
            "run ./setup.sh (writes personal/) or set JOBO_PERSONAL_DIR")
    elif len(present) < 6:
        add("personal config", MISSING, f"{pdir}: has {', '.join(present) or 'nothing'}",
            "run ./setup.sh to write the missing files")
    else:
        add("personal config", OK, f"{pdir}: {', '.join(present)}")

    cand = personal.candidate()
    empty = [k for k in REQUIRED_FIELDS if not str(cand.get(k) or "").strip()]
    if not cand:
        add("candidate.json", MISSING, "missing or not valid JSON", "run ./setup.sh")
    elif empty:
        add("candidate.json", MISSING, "empty: " + ", ".join(empty), "fill them in candidate.json or re-run ./setup.sh")
    elif cand.get("email") == _example_email() and not personal.is_example():
        add("candidate.json", WARN, f"still the fictional example person ({cand.get('email')})",
            "re-run ./setup.sh with your own details")
    else:
        chains = [k for k in ("school", "city") if personal.answer_chain(k)[1]]
        add("candidate.json", OK, f"{len(REQUIRED_FIELDS)} required fields set; answer chains: {', '.join(chains) or 'none'}")

    if not personal.candidate_facts():
        add("candidate_facts.md", MISSING, "missing or empty", "run ./setup.sh")
    else:
        add("candidate_facts.md", OK, f"{len(personal.candidate_facts().splitlines())} lines")

    if offline:
        add("Bitwarden", NEEDS_LOGIN, "not checked offline", "see README 'Job-site passwords (Bitwarden)'")
    else:
        vault = probe.vault_check()
        if vault.ok:
            add("Bitwarden", OK, vault.detail)
        else:
            # A warning only: jobs that need no password still run; a job that hits a
            # password field goes on the needs-you list.
            add("Bitwarden", WARN, vault.detail, bitwarden_hint(vault.state))
    if personal.has_legacy_passwords():
        secrets = personal.path(personal.SECRETS_FILE)
        hint = "run `jobo passwords import`, then delete the old keys from secrets.json"
        if secrets.is_file() and stat.S_IMODE(secrets.stat().st_mode) & 0o077:
            hint += f"; until then chmod 600 {secrets}"
        add("old passwords", WARN, "old passwords in secrets.json are ignored; run `jobo passwords import`", hint)

    tex, pdf = personal.resume_tex_path(), personal.resume_pdf_path()
    if not tex.is_file():
        add("resume.tex", MISSING, f"{tex} not found", "run ./setup.sh (own .tex or the bundled template)")
    elif lost := resume_sections_missing(tex):
        add("resume.tex", MISSING, "lacks " + " and ".join(lost), "module3 tailors only these sections; add them")
    else:
        add("resume.tex", OK, "has Programming Skills + Projects sections")
    if pdf.is_file():
        add("resume.pdf", OK, f"{pdf.stat().st_size} bytes")
    else:
        add("resume.pdf", MISSING, f"{pdf} not found", f"latexmk -pdf {tex.name} in {tex.parent}")

    try:
        from module3.context_loader import get_introduction_markdown, list_project_names
        md = personal.profile_path().read_text(encoding="utf-8")
        projects = list_project_names(md.split("# Projects", 1)[1]) if "# Projects" in md else []
        if not get_introduction_markdown(md):
            add("profile.md", MISSING, "no '# Introduction' section", "see personal.example/profile.md")
        elif not projects:
            add("profile.md", MISSING, "no '## <project>' under '# Projects'", "see personal.example/profile.md")
        else:
            add("profile.md", OK, f"intro + {len(projects)} project(s)")
    except OSError:
        add("profile.md", MISSING, f"{personal.profile_path()} not found", "run ./setup.sh")

    if (root / ".env").is_file():
        add(".env", OK, str(root / ".env"))
    else:
        add(".env", MISSING, "not found", "cp .env.example .env (./setup.sh does this)")

    ollama_host = cfg.get("OLLAMA_HOST") or DEFAULT_OLLAMA_HOST
    model = cfg.get("OLLAMA_MODEL") or DEFAULT_OLLAMA_MODEL
    tags = probe.ollama_tags(ollama_host)
    if tags is None:
        add("ollama", MISSING, f"not reachable at {ollama_host}", ollama_install_hint(probe))
    elif not model_matches(model, tags):
        add("ollama", MISSING, f"reachable, model {model} not pulled", f"ollama pull {model}")
    else:
        add("ollama", OK, f"{ollama_host}, model {model} pulled")

    backend = (cfg.get("JOBO_LLM_BACKEND") or "claude").strip().lower()
    claude = probe.which("claude")
    if backend != "claude":
        add("triage LLM", MISSING, f"JOBO_LLM_BACKEND={backend} is not supported: triage runs on the claude CLI",
            "unset JOBO_LLM_BACKEND")
    elif not claude:
        add("triage LLM", MISSING, "claude CLI not on PATH", "curl -fsSL https://claude.ai/install.sh | bash ; then: claude (sign in)")
    else:
        add("triage LLM", OK, f"backend claude: {claude}")
    pandoc = probe.which("pandoc")
    if pandoc:
        add("pandoc (cover letters)", OK, pandoc)
    else:
        add("pandoc (cover letters)", WARN, "not on PATH: triage cannot write cover-letter PDFs",
            pandoc_hint(probe))
    runner = (cfg.get("JOBO_APPLY_RUNNER") or "").strip()
    oc = cfg.get("JOBO_OPENCODE_BIN") or probe.which("opencode")
    if not oc:
        guess = probe.home() / ".opencode" / "bin" / "opencode"
        oc = str(guess) if guess.exists() else None
    if runner and runner.lower() != "opencode":
        from module4 import opencode_driver

        add("opencode (apply agent)", MISSING, f"JOBO_APPLY_RUNNER={runner!r} is not supported",
            f"{opencode_driver.RUNNER_REMOVED_NOTE}")
    elif oc and Path(oc).exists():
        add("opencode (apply agent)", OK, oc)
        if offline:
            add("opencode sign-in", NEEDS_LOGIN, "not checked offline", "opencode auth login")
        else:
            problem = probe.opencode_problem(oc)
            if problem:
                add("opencode sign-in", MISSING, problem, "opencode auth login (Claude Agent; OpenCode for the fallback model)")
            else:
                add("opencode sign-in", OK, "signed in, apply model offered")
            extra = probe.opencode_fallback_problem(oc)
            if extra:  # like the apply preflight: the fallback is optional, so only a warning
                add("opencode fallback model", WARN, extra,
                    "opencode auth login (OpenCode), or set JOBO_APPLY_FALLBACK_MODEL to a model you can use")
    else:
        add("opencode (apply agent)", MISSING, "opencode not found",
            "install OpenCode (https://opencode.ai), run `opencode auth login`, or set JOBO_OPENCODE_BIN")

    chrome = probe.chrome(cfg.get("JOBO_CHROME_BIN") or "")
    if chrome:
        add("chromium", OK, chrome)
    else:
        add("chromium", MISSING, "no Chromium-family browser",
            f"{host.chrome_install_hint(probe.platform)} (or set JOBO_CHROME_BIN)")

    raw_profile = (cfg.get("JOBO_BROWSER_PROFILE") or "").strip()
    bprof = Path(raw_profile).expanduser() if raw_profile else probe.home() / "jobo-linkedin-profile"
    if bprof.is_dir():
        add("browser profile", OK, str(bprof))
    else:
        add("browser profile", MISSING, f"{bprof} not found", "run ./setup.sh (browser step)")
    if offline:
        add("linkedin session", NEEDS_LOGIN, "not checked in offline mode",
            "./setup.sh browser step: sign in to LinkedIn in jobo's browser")
    elif linkedin_signed_in(bprof):
        add("linkedin session", OK, "li_at cookie present")
    else:
        add("linkedin session", MISSING, "not signed in", "./setup.sh browser step: sign in to LinkedIn in jobo's browser")

    for label, rel, hint in (
        ("gmail client", "credentials/client_secret.json",
         "create a Desktop OAuth client in your own Google Cloud project (./setup.sh walks you through it)"),
        ("gmail token", "credentials/token.json", "uv run python auth_manual.py"),
    ):
        if (root / rel).is_file():
            add(label, OK, rel)
        elif offline:
            add(label, NEEDS_LOGIN, f"{rel} not found", hint)
        else:
            add(label, MISSING, f"{rel} not found", hint)

    tools = [t for t in ("latexmk", "pdflatex") if probe.which(t)]
    if tools:
        add("latex", OK, ", ".join(tools))
    else:
        add("latex", MISSING, "latexmk/pdflatex not found (needed for tailored resumes)", latex_hint(probe))
    pdfinfo = probe.which("pdfinfo")
    if pdfinfo:
        add("pdfinfo (one-page check)", OK, pdfinfo)
    else:
        add("pdfinfo (one-page check)", WARN, "not on PATH: tailored resumes are not checked to be one page",
            pdfinfo_hint(probe))

    tab = probe.crontab()
    scheduled = any(CRON_MARKER in line and str(root) in line and not line.lstrip().startswith("#")
                    for line in (tab or "").splitlines())
    if scheduled:
        add("cron", OK, "daily_pipeline.sh scheduled")
    elif probe.macos:
        add("schedule", OK, host.manual_run_note(root))
    elif tab is None:
        add("cron", WARN, "crontab not installed", "install cron, then re-run ./setup.sh")
    else:
        add("cron", WARN, "no twice-daily run installed (optional)", "re-run ./setup.sh and answer yes to cron")

    repo = (cfg.get("JOBO_DATA_REPO") or "").strip()
    if repo:
        add("data backup repo", OK, f"JOBO_DATA_REPO={repo}")
    else:
        add("data backup repo", WARN, "JOBO_DATA_REPO not set (optional)", "re-run ./setup.sh, or see scripts/backup_data.sh")
    return checks


def exit_code(checks: list[Check]) -> int:
    return 1 if any(c.status == MISSING for c in checks) else 0


def render(checks: list[Check], *, offline: bool = False) -> str:
    width = max(len(c.name) for c in checks)
    lines = []
    for c in checks:
        line = f"{c.status:<18} {c.name:<{width}}  {c.detail}"
        if c.hint and c.status != OK:
            line += f"\n{'':<18} {'':<{width}}  fix: {c.hint}"
        lines.append(line)
    counts = {s: sum(c.status.startswith(s) for c in checks) for s in (OK, MISSING, WARN, SKIP)}
    lines.append("")
    lines.append(", ".join(f"{n} {s}" for s, n in counts.items()))
    if offline:
        lines.append("offline mode: items that need a real login were skipped, not checked")
    lines.append("READY" if not counts[MISSING] else "NOT READY: fix the MISSING items above")
    return "\n".join(lines)


def to_json(checks: list[Check], *, offline: bool = False) -> str:
    return json.dumps({"offline": offline, "ok": exit_code(checks) == 0,
                       "checks": [asdict(c) for c in checks]}, indent=2)
