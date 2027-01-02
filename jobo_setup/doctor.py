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

Everything that touches the machine (PATH lookups, ``crontab -l``,
``opencode``, ``bw``) goes through the injectable ``Probe`` so the regression suite can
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
    home: Callable[[], Path] = Path.home
    # opencode binary -> why it cannot run the model steps of triage and apply (key/store,
    # not signed in, model not offered), or None when it can.
    opencode_problem: Callable[[str], str | None] = None  # type: ignore[assignment]
    # () -> why the OpenKodo key is not usable (missing file/key, unreadable store), or None.
    openkodo_problem: Callable[[], str | None] = None  # type: ignore[assignment]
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
        if self.openkodo_problem is None:
            # A probe with its own opencode answer never runs the real CLI/key store check either.
            self.openkodo_problem = read_openkodo_problem if real_probe else (lambda: None)
        if self.opencode_fallback_problem is None:
            self.opencode_fallback_problem = read_opencode_fallback_problem if real_probe else (lambda binary: None)
        if self.vault_check is None:
            # Like the opencode probe: a probe with its own answers never runs the real `bw`.
            self.vault_check = read_vault_check if real_probe else _vault_not_probed
        if self.crontab is None:
            self.crontab = read_crontab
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


def read_openkodo_problem() -> str | None:
    """Sync the OpenKodo key into OpenCode's own sign-in store: why it failed, or None."""
    from policy import openkodo

    return openkodo.sync_credential()


def read_opencode_problem(binary: str) -> str | None:
    """Why the binary cannot run every triage/apply model step (the first problem), or None:
    each step's model has to be listed by `opencode models` and its provider signed in
    (OpenKodo's key in OpenCode's store; OpenCode Go's login for the backup)."""
    from module4 import opencode_driver
    from policy import model_limits

    seen = set()
    for step in model_limits.STEP_ENV:
        try:
            model = model_limits.step_model(step)
        except ValueError as e:
            return str(e)
        base = model_limits.block_key(model)
        if base in seen:
            continue
        seen.add(base)
        problem = opencode_driver.auth_problem(binary, model) or opencode_driver.model_problem(binary, model)
        if problem:
            return problem
    return None


def read_opencode_fallback_problem(binary: str) -> str | None:
    """Why the fallback model cannot be used, None when it can or when it is the primary itself."""
    from module4 import opencode_driver
    from policy import model_limits

    try:
        primary = opencode_driver.primary_model()
        fallback = opencode_driver.fallback_model()
    except ValueError as e:
        return str(e)
    if model_limits.block_key(fallback) == model_limits.block_key(primary):
        return None
    return opencode_driver.auth_problem(binary, fallback) or opencode_driver.model_problem(
        binary, fallback, "JOBO_APPLY_FALLBACK_MODEL")


# Hints for the tools jobo shells out to, per platform.
LATEX_APT = "sudo apt install latexmk texlive-latex-extra texlive-fonts-recommended"
LATEX_BREW = "brew install texlive (large; TinyTeX is much smaller, see README 'LaTeX on macOS')"


def pandoc_hint(probe: Probe) -> str:
    return "brew install pandoc" if probe.macos else "install: sudo apt install pandoc (or https://pandoc.org/installing.html)"


def latex_hint(probe: Probe) -> str:
    return LATEX_BREW if probe.macos else LATEX_APT


def settings(root: Path) -> dict[str, str]:
    """.env values with the process environment on top (as main.py loads them)."""
    env_file = root / ".env"
    values = {k: v or "" for k, v in dotenv_values(env_file).items()} if env_file.is_file() else {}
    values.update(os.environ)
    return values


def linkedin_signed_in(profile: Path) -> bool:
    """li_at cookie present in the profile (name only; values stay encrypted).

    Newer Chrome keeps the cookie database in Default/Network/, older in Default/."""
    return any(_has_li_at(profile / "Default" / rel) for rel in ("Network/Cookies", "Cookies"))


def _has_li_at(db: Path) -> bool:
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

    tex = personal.resume_tex_path()
    pdf = personal.final_resume_path(cfg.get(personal.RESUME_PDF_ENV) or "")
    if not tex.is_file():
        add("resume.tex", MISSING, f"{tex} not found (cover letters are written from it)",
            "run ./setup.sh (own .tex or the bundled template)")
    else:
        add("resume.tex", OK, f"{tex.stat().st_size} bytes")
    example_pdf = personal.EXAMPLE_DIR / personal.RESUME_PDF_FILE
    if (not personal.is_example() and pdf.is_file() and example_pdf.is_file()
            and pdf.read_bytes() == example_pdf.read_bytes()):
        add("resume.pdf", MISSING, f"{pdf} is still the fictional example resume: applications would send it",
            "put your final resume there")
    elif pdf.is_file() and pdf.stat().st_size:
        add("resume.pdf", OK, f"{pdf} ({pdf.stat().st_size} bytes): every application uploads this file")
    else:
        add("resume.pdf", MISSING, f"{pdf} not found or empty: nothing can be scored or applied",
            f"put your final resume there, or: latexmk -pdf {tex.name} in {tex.parent}")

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
        add(".env", OK, "no .env (optional: no setting is required)")

    # Every model step (triage scoring/letters and applying) runs through OpenCode with
    # OpenKodo's model (its key stored in OpenCode's own sign-in store) and OpenCode Go as
    # the backup. The key itself is never printed.
    from policy import openkodo

    key_hint = (f"put OPENKODO_API_KEY=... in {openkodo.env_file_path()} "
                "(JOBO_OPENKODO_ENV_FILE names another file)")
    runner = (cfg.get("JOBO_APPLY_RUNNER") or "").strip()
    backend = (cfg.get("JOBO_LLM_BACKEND") or "").strip()
    if backend and backend.lower() != "opencode":
        add("triage backend", MISSING, f"JOBO_LLM_BACKEND={backend!r} is not supported",
            "unset JOBO_LLM_BACKEND (or set it to opencode); every model step runs through OpenCode")
    oc = cfg.get("JOBO_OPENCODE_BIN") or probe.which("opencode")
    if not oc:
        guess = probe.home() / ".opencode" / "bin" / "opencode"
        oc = str(guess) if guess.exists() else None
    if runner and runner.lower() != "opencode":
        from module4 import opencode_driver

        add("opencode CLI", MISSING, f"JOBO_APPLY_RUNNER={runner!r} is not supported",
            f"{opencode_driver.RUNNER_REMOVED_NOTE}")
    elif oc and Path(oc).exists():
        add("opencode CLI", OK, oc)
        if offline:
            add("OpenKodo key", NEEDS_LOGIN, "not checked offline", key_hint)
            add("opencode sign-in", NEEDS_LOGIN, "not checked offline", "opencode auth login")
        else:
            key_problem = probe.openkodo_problem()
            if key_problem:
                add("OpenKodo key", MISSING, key_problem, key_hint)
            else:
                add("OpenKodo key", OK, f"stored in OpenCode's sign-in store (from {openkodo.env_file_path()})")
            problem = probe.opencode_problem(oc)
            if problem:
                add("opencode sign-in", MISSING, problem, f"opencode auth login; {key_hint}")
            else:
                add("opencode sign-in", OK, "signed in, triage and apply models offered")
            extra = probe.opencode_fallback_problem(oc)
            if extra:  # like the apply preflight: the fallback is optional, so only a warning
                add("opencode fallback model", WARN, extra,
                    "opencode auth login (OpenCode), or set JOBO_APPLY_FALLBACK_MODEL to a model you can use")
    else:
        add("opencode CLI", MISSING, "opencode not found",
            "install OpenCode (https://opencode.ai), run `opencode auth login`, or set JOBO_OPENCODE_BIN")
    pandoc = probe.which("pandoc")
    if pandoc:
        add("pandoc (cover letters)", OK, pandoc)
    else:
        add("pandoc (cover letters)", WARN, "not on PATH: triage cannot write cover-letter PDFs",
            pandoc_hint(probe))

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
    from module4 import shared_browser
    port = int(cfg.get(shared_browser.PORT_ENV) or shared_browser.DEFAULT_PORT)
    running = None if offline else shared_browser.command_line(port)
    if running is not None and not shared_browser.uses_profile(running, bprof):
        add("browser port", WARN, f"another program's browser answers on port {port}",
            f"jobo starts its own on a free port; to keep one port, set {shared_browser.PORT_ENV}")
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

    pdflatex = probe.which("pdflatex")  # pandoc's PDF engine
    if pdflatex:
        add("latex", OK, pdflatex)
    else:
        add("latex", MISSING, "pdflatex not found (needed for cover letter PDFs)", latex_hint(probe))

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
