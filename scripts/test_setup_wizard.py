#!/usr/bin/env python3
"""./setup.sh wizard and `jobo doctor`, end to end on the fictional person.

Runs the real wizard (jobo_setup/wizard.py) non-interactively with
setup.answers.example.json into a temp install root and HOME, then checks the
files it wrote, that a re-run changes nothing, that changed answers never
overwrite without a yes, that cron lines are added once and leave other lines
alone, that job-site passwords are gone from setup (Bitwarden holds them; an old
account_password answer or secrets.json key is ignored, never saved or printed, and flagged by
the doctor), and the doctor verdicts (including the Bitwarden row, through an injected probe:
the real bw is never run).

Nothing real is touched: PATH lookups, crontab and subprocesses go
through fakes (the regression harness refuses real ones anyway).

Run: bash scripts/run_regression_tests.sh test_setup_wizard
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from jobo_setup import doctor, wizard  # noqa: E402
from module4 import bitwarden  # noqa: E402
from policy import personal  # noqa: E402

ANSWERS = json.loads((REPO / "setup.answers.example.json").read_text())
# The one-time Bitwarden setup command, word for word: README, the doctor's fix hint and the wizard note all carry it.
UNLOCK_COMMAND = "mkdir -p -m 700 ~/.config/jobo && (umask 077; bw unlock --raw > ~/.config/jobo/bw_session)"
PASSWORD = "Sentinel-Old-Wiz-3!"  # an old password: must never be asked for, saved, printed or used
results: list[tuple[str, bool]] = []


def check(label: str, ok: bool, note: str = "") -> None:
    results.append((label, ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {label:64s} {note}")


class Fakes:
    def __init__(self, base: Path):
        self.home = base / "home"
        self.home.mkdir()
        bins = base / "bin"
        bins.mkdir()
        self.bins = {}
        for name in ("uv", "claude", "opencode", "crontab", "chromium", "latexmk", "pdflatex"):
            p = bins / name
            p.write_text("#!/bin/sh\nexit 0\n")
            self.bins[name] = str(p)
        self.crontab_text: str | None = ""
        self.opencode_problem: str | None = None  # what the sign-in probe answers (None = signed in)
        self.vault = bitwarden.VaultCheck(True, "ready", "Bitwarden is unlocked and the standard job-site password item exists")
        self.vault_calls = 0
        self.calls: list[tuple[list[str], dict]] = []
        self.probe = doctor.Probe(
            which=lambda n: self.bins.get(n),
            crontab=lambda: self.crontab_text,
            home=lambda: self.home,
            opencode_problem=lambda b: self.opencode_problem,
            vault_check=self.vault_probe,
            platform="linux",  # the cron branch; scripts/test_macos_ready.py covers macOS
        )

    def vault_probe(self):
        self.vault_calls += 1
        return self.vault

    def run(self, argv, **kw):
        self.calls.append((list(argv), kw))
        if argv[:2] == ["crontab", "-"]:
            self.crontab_text = kw.get("input", "")
        if argv[0] == "latexmk":  # "build" the resume into -outdir
            outdir = next(a.split("=", 1)[1] for a in argv if a.startswith("-outdir="))
            (Path(outdir) / "resume.pdf").write_bytes(b"%PDF-1.5 fake")

        class Done:
            returncode = 0
        return Done()


def make_root(base: Path) -> Path:
    root = base / "jobo"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(REPO / ".env.example", root / ".env.example")
    return root


def _no_password_prompt(question: str) -> str:
    raise AssertionError(f"the wizard asked for a password: {question!r}")


def run_wizard(root: Path, fakes: Fakes, answers: dict, *, interactive=False, inputs=None):
    out: list[str] = []
    wiz = wizard.Wizard(
        root, answers=answers, interactive=interactive, skip_installs=True,
        personal_dir=root / "personal", probe=fakes.probe, run=fakes.run,
        input_fn=inputs or (lambda q: ""), getpass_fn=_no_password_prompt, out=out.append,
    )
    code = wiz.run_all()
    return code, wiz, "\n".join(out)


def statuses(wiz) -> dict[str, str]:
    return {name: status for name, status, _ in wiz.report}


def main() -> int:
    saved_env = dict(os.environ)
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        fakes = Fakes(base)
        os.environ["JOBO_BROWSER_PROFILE"] = str(base / "browser-profile")
        # The isolated runner points JOBO_OPENCODE_BIN at a path that does not exist (no real agent): the doctor would
        # then report the binary missing and have no sign-in row. This suite supplies its own fake opencode.
        os.environ.pop("JOBO_OPENCODE_BIN", None)
        os.environ["JOBO_ACCOUNT_PASSWORD"] = PASSWORD  # the retired env var must change nothing
        root = make_root(base)
        pdir = root / "personal"
        try:
            print("1. non-interactive run with the fictional answers")
            old_answers = {**ANSWERS, "account_password": PASSWORD, "account_password_env": "SOME_ENV"}
            code, wiz, out = run_wizard(root, fakes, old_answers)
            st = statuses(wiz)
            check("wizard + doctor --offline exit 0", code == 0, out.splitlines()[-1])
            for name in (personal.CANDIDATE_FILE, personal.FACTS_FILE, personal.PROFILE_FILE,
                         personal.RESUME_TEX_FILE, personal.RESUME_PDF_FILE, personal.SECRETS_FILE):
                check(f"wrote personal/{name}", (pdir / name).is_file())
            cand = json.loads((pdir / personal.CANDIDATE_FILE).read_text())
            check("candidate.json fields from answers",
                  cand["full_name"] == "Alex Example" and cand["email"] == "alex.example@example.com"
                  and cand["upload_slug"] == "Alex_Example")
            school = cand["answer_chains"]["school"]
            check("school chain: options in order, lowercase triggers",
                  school["options"][0] == "Lakeside Institute of Information Technology, Springfield"
                  and "liit springfield" in school["triggers"]
                  and all(t == t.lower() for t in school["triggers"]))
            facts = (pdir / personal.FACTS_FILE).read_text()
            check("candidate_facts.md has the header and key facts",
                  facts.startswith("Candidate facts (single source of truth - never contradict these):")
                  and "GPA: 3.5" in facts and "Available to join: 30 days notice." in facts
                  and "Sample Labs" in facts)
            mode = stat.S_IMODE((pdir / personal.SECRETS_FILE).stat().st_mode)
            check("secrets.json is mode 600", mode == 0o600, oct(mode))
            check("secrets.json holds no password (empty object)",
                  json.loads((pdir / personal.SECRETS_FILE).read_text()) == {})
            check("the wizard prints the Bitwarden note instead of asking for a password",
                  "Job-site passwords (Bitwarden)" in out and "jobo job-site password" in out
                  and "jobo passwords import" in out)
            check("the wizard note has the one-time unlock command, exactly, and names the jobo folder",
                  UNLOCK_COMMAND in out and "JOBO_BW_FOLDER" in out and 'folder "jobo"' in out)
            check("an old account_password answer is ignored with a note, never printed",
                  st.get("answers file") == "IGNORED" and PASSWORD not in out)
            check("no 'password' step is reported any more", "password" not in st)
            env = (root / ".env").read_text()
            check(".env is a copy of .env.example", env == (REPO / ".env.example").read_text())
            check(".env.example has no required setting: every KEY= line is commented out",
                  not [ln for ln in env.splitlines() if ln.strip() and not ln.startswith("#")])
            check("no usage threshold is asked, written or reported",
                  "THRESHOLD" not in env and "usage limit" not in out.lower()
                  and not any("THRESHOLD" in str(k) for k in st))
            check(".env is mode 600", stat.S_IMODE((root / ".env").stat().st_mode) == 0o600)
            check("login steps skipped and reported",
                  st.get("gmail sign-in") == "SKIPPED" and st.get("linkedin sign-in") == "SKIPPED")
            check("cron not installed without install_cron", st.get("cron") == "SKIPPED"
                  and not any(c[0][0] == "crontab" for c in fakes.calls))
            check("only subprocess: latexmk builds resume.pdf",
                  [c[0][0] for c in fakes.calls] == ["latexmk"]
                  and (pdir / personal.RESUME_PDF_FILE).read_bytes() == b"%PDF-1.5 fake", str(fakes.calls))
            fakes.calls.clear()
            check("browser profile dir created", (base / "browser-profile").is_dir())
            saved = json.loads((pdir / wizard.SAVED_ANSWERS).read_text())
            check("saved answers omit the old password keys",
                  "account_password" not in saved and "account_password_env" not in saved
                  and PASSWORD not in (pdir / wizard.SAVED_ANSWERS).read_text())
            check("the example answers file has no password keys",
                  "account_password" not in json.loads((REPO / "setup.answers.example.json").read_text()))
            gone = ("setup_hermes_profile", "pin_hermes")
            check("no Hermes keys in the answers file or the saved answers",
                  not any(k in ANSWERS or k in saved for k in gone), str([k for k in gone if k in ANSWERS or k in saved]))
            check("opencode found and signed in: both notes OK, no Hermes note, nothing run for it",
                  st.get("opencode") == "OK" and st.get("opencode sign-in") == "OK"
                  and not any("hermes" in name.lower() for name in st))

            print("2. doctor verdicts")
            os.environ["JOBO_PERSONAL_DIR"] = str(pdir)
            checks = {c.name: c for c in doctor.run_checks(root, offline=True, probe=fakes.probe)}
            check("offline: login items SKIP (needs login)",
                  all(checks[n].status == doctor.NEEDS_LOGIN
                      for n in ("gmail client", "gmail token", "linkedin session", "opencode sign-in")))
            check("fictional person flagged as WARN", checks["candidate.json"].status == doctor.WARN)
            check("resume rows OK, LaTeX found, no one-page check any more",
                  checks["resume.tex"].status == doctor.OK and checks["resume.pdf"].status == doctor.OK
                  and checks["latex"].status == doctor.OK and not [n for n in checks if "pdfinfo" in n])
            with patch.dict(os.environ, {"JOBO_DEFAULT_RESUME_PDF": str(base / "nowhere.pdf")}):
                row = {c.name: c for c in doctor.run_checks(root, offline=True, probe=fakes.probe)}["resume.pdf"]
            check("doctor checks the file applications would upload (JOBO_DEFAULT_RESUME_PDF)",
                  row.status == doctor.MISSING and "nowhere.pdf" in row.detail, f"{row.status} {row.detail}")
            latexmk_only = fakes.bins.pop("pdflatex")
            row = {c.name: c for c in doctor.run_checks(root, offline=True, probe=fakes.probe)}["latex"]
            fakes.bins["pdflatex"] = latexmk_only
            check("pdflatex is what cover letter PDFs need: latexmk alone is not enough",
                  row.status == doctor.MISSING and "cover letter" in row.detail, f"{row.status} {row.detail}")
            check("cron + data repo are optional WARNs",
                  checks["cron"].status == doctor.WARN and checks["data backup repo"].status == doctor.WARN)
            online = doctor.run_checks(root, offline=False, probe=fakes.probe)
            check("online: missing Gmail token is MISSING, exit 1",
                  {c.name: c.status for c in online}["gmail token"] == doctor.MISSING
                  and doctor.exit_code(online) == 1)
            data = json.loads(doctor.to_json(list(checks.values()), offline=True))
            check("--json output parses, ok=true", data["ok"] is True and len(data["checks"]) == len(checks))
            check("doctor never prints the old password",
                  PASSWORD not in doctor.render(online) and PASSWORD not in doctor.to_json(online))
            check("no 'account password' row any more", "account password" not in checks)
            check("a probe with its own answers never runs the real bw; only the real Probe() does",
                  doctor.Probe(opencode_problem=lambda b: None).vault_check is doctor._vault_not_probed
                  and doctor.Probe().vault_check is doctor.read_vault_check)
            calls_before = fakes.vault_calls
            off = {c.name: c for c in doctor.run_checks(root, offline=True, probe=fakes.probe)}
            check("offline: the Bitwarden row is SKIP (needs login) and bw was not probed",
                  off["Bitwarden"].status == doctor.NEEDS_LOGIN and fakes.vault_calls == calls_before)
            on = {c.name: c for c in online}
            check("online, vault ready: Bitwarden OK and probed once", on["Bitwarden"].status == doctor.OK and calls_before == 1)
            check("no old passwords in secrets.json: no warning row", "old passwords" not in on)
            for state, detail, word in (
                ("locked", bitwarden.LOCKED, "unlock"),
                ("not_logged_in", bitwarden.NOT_LOGGED_IN, "bw login"),
                ("not_installed", bitwarden.NOT_INSTALLED, "install"),
                ("unsafe_session", bitwarden.UNSAFE_SESSION, "chmod 600"),
                ("no_answer", bitwarden.NO_ANSWER, "bw status"),
                ("folder_ambiguous", bitwarden.FOLDER_AMBIGUOUS, "rename or delete one"),
                ("no_standard_item", bitwarden.NO_STANDARD, "jobo passwords import"),
            ):
                fakes.vault = bitwarden.VaultCheck(False, state, detail)
                rows = doctor.run_checks(root, offline=False, probe=fakes.probe)
                row = {c.name: c for c in rows}["Bitwarden"]
                check(f"Bitwarden {state}: WARN with the plain reason and a fix",
                      row.status == doctor.WARN and row.detail == detail and word in row.hint, str(row))
                check(f"Bitwarden {state}: a warning never makes the machine NOT READY",
                      doctor.exit_code(rows) == doctor.exit_code(online))
            check("no_standard_item hint names the item to create", bitwarden.DEFAULT_STANDARD_ITEM in row.hint)
            check("no_standard_item hint says the item must be in the jobo folder (JOBO_BW_FOLDER)",
                  "folder" in row.hint and "'jobo'" in row.hint and "JOBO_BW_FOLDER" in row.hint, row.hint)
            os.environ["JOBO_BW_FOLDER"] = "Work Logins"
            check("no_standard_item hint follows JOBO_BW_FOLDER", "'Work Logins'" in doctor.bitwarden_hint("no_standard_item"))
            del os.environ["JOBO_BW_FOLDER"]
            locked = doctor.bitwarden_hint("locked")
            check("locked hint is the exact one-time setup command", UNLOCK_COMMAND in locked
                  and doctor.BITWARDEN_UNLOCK_COMMAND == UNLOCK_COMMAND, locked)
            check("the old two-step unlock (redirect, then chmod) is gone from the hint", "chmod" not in locked)
            readme = (REPO / "README.md").read_text()
            check("README has the same unlock command", UNLOCK_COMMAND in readme)
            check("README documents the jobo folder, JOBO_BW_FOLDER and moving items into it",
                  "| `JOBO_BW_FOLDER` | `jobo` |" in readme and "**moved**" in readme and "archived" in readme)
            fakes.vault = bitwarden.VaultCheck(True, "ready", "Bitwarden is unlocked and the standard job-site password item exists")
            secrets_path = pdir / personal.SECRETS_FILE
            keep = secrets_path.read_text()
            secrets_path.write_text(json.dumps({"account_password": PASSWORD, "site_passwords": {"careers.wingtip.example": PASSWORD}}))
            personal.reload()
            rows = doctor.run_checks(root, offline=True, probe=fakes.probe)
            old = {c.name: c for c in rows}.get("old passwords")
            check("old passwords in secrets.json: one WARN row that says they are ignored and how to move them",
                  old is not None and old.status == doctor.WARN and "ignored" in old.detail
                  and "jobo passwords import" in old.detail, str(old))
            check("... and neither the row nor the render carries the password",
                  PASSWORD not in doctor.render(rows) and PASSWORD not in doctor.to_json(rows))
            code, wiz, out = run_wizard(root, fakes, ANSWERS)
            check("the wizard flags old passwords as a TODO and keeps the file as it is",
                  statuses(wiz).get("old passwords") == "TODO" and secrets_path.read_text() != keep
                  and PASSWORD not in out)
            secrets_path.write_text(keep)
            personal.reload()
            os.environ["JOBO_PERSONAL_DIR"] = str(personal.EXAMPLE_DIR)
            ex = {c.name: c.status for c in doctor.run_checks(root, offline=True, probe=fakes.probe)}
            check("example dir in use -> personal config MISSING", ex["personal config"] == doctor.MISSING)
            os.environ["JOBO_PERSONAL_DIR"] = str(pdir)

            print("2b. jobo runs without a .env file")
            saved_dotenv = (root / ".env").read_bytes()
            (root / ".env").unlink()
            bare = doctor.run_checks(root, offline=True, probe=fakes.probe)
            row = next(c for c in bare if c.name == ".env")
            check("no .env: the row is OK and says it is optional",
                  row.status == doctor.OK and "optional" in row.detail, str(row))
            check("no .env: doctor is READY (nothing is MISSING, exit 0)",
                  doctor.exit_code(bare) == 0 and "NOT READY" not in doctor.render(bare, offline=True),
                  str([c.name for c in bare if c.status == doctor.MISSING]))
            (root / ".env").write_bytes(saved_dotenv)
            (root / ".env").chmod(0o600)

            print("3. re-run is idempotent")
            before = {p.name: p.read_bytes() for p in pdir.iterdir()}
            env_before = (root / ".env").read_bytes()
            code, wiz, out = run_wizard(root, fakes, ANSWERS)
            st = [s for _, s, _ in wiz.report]
            check("second run exit 0", code == 0)
            check("second run wrote nothing", "WROTE" not in st and "SET" not in st, ",".join(sorted(set(st))))
            check("files byte-identical", before == {p.name: p.read_bytes() for p in pdir.iterdir()}
                  and env_before == (root / ".env").read_bytes())

            print("3b. opencode: a missing install or sign-in is a TODO note, never a failure of the run")
            gone_bin = fakes.bins.pop("opencode")
            fakes.calls.clear()
            code, wiz, out = run_wizard(root, fakes, ANSWERS)
            st = statuses(wiz)
            notes = {name: detail for name, _, detail in wiz.report}
            check("no opencode: the note is TODO and says how to install and sign in",
                  st.get("opencode") == "TODO" and "opencode auth login" in notes["opencode"] and "opencode.ai" in notes["opencode"],
                  str(notes.get("opencode")))
            check("no opencode: no sign-in row, no subprocess, the wizard itself did not fail",
                  "opencode sign-in" not in st and fakes.calls == [] and "FAIL" not in st.values(), str(st))
            fakes.bins["opencode"] = gone_bin
            fakes.opencode_problem = "opencode is not signed in for provider 'claude-agent'"
            code, wiz, out = run_wizard(root, fakes, ANSWERS)
            st = statuses(wiz)
            notes = {name: detail for name, _, detail in wiz.report}
            check("opencode present, not signed in: 'opencode' OK, 'opencode sign-in' TODO with the reason and the fix",
                  st.get("opencode") == "OK" and st.get("opencode sign-in") == "TODO"
                  and "claude-agent" in notes["opencode sign-in"] and "opencode auth login" in notes["opencode sign-in"],
                  str(notes.get("opencode sign-in")))
            fakes.opencode_problem = None
            guess = fakes.home / ".opencode" / "bin"
            guess.mkdir(parents=True)
            (guess / "opencode").write_text("#!/bin/sh\n")
            gone_bin = fakes.bins.pop("opencode")
            code, wiz, out = run_wizard(root, fakes, ANSWERS)
            check("opencode only in ~/.opencode/bin: found",
                  statuses(wiz).get("opencode") == "OK" and statuses(wiz).get("opencode sign-in") == "OK")
            fakes.bins["opencode"] = gone_bin
            shutil.rmtree(fakes.home / ".opencode")

            print("4. changed answers never overwrite without a yes")
            changed = {**ANSWERS, "phone": "+1 555 0199"}
            code, wiz, _ = run_wizard(root, fakes, changed)
            check("overwrite=false keeps candidate.json",
                  statuses(wiz)["candidate.json"] == "KEPT"
                  and "+1 555 0100" in (pdir / personal.CANDIDATE_FILE).read_text())
            code, wiz, _ = run_wizard(root, fakes, {**changed, "overwrite": True})
            check("overwrite=true replaces it",
                  "+1 555 0199" in (pdir / personal.CANDIDATE_FILE).read_text())
            seen: list[str] = []
            def no_to_all(q):  # Enter on questions, "n" on every yes/no
                seen.append(q)
                return "n" if "[y/N]" in q or "[Y/n]" in q else ""
            run_wizard(root, fakes, ANSWERS, interactive=True, inputs=no_to_all)
            check("interactive 'n' to overwrite keeps the file",
                  "+1 555 0199" in (pdir / personal.CANDIDATE_FILE).read_text()
                  and any("Overwrite?" in q for q in seen))
            check("interactive shows saved values as defaults",
                  any(q.startswith("Full name [Alex Example]") for q in seen))
            check("interactive 'n' never opened a browser or ran sign-in",
                  not any(c[0][-1].endswith("auth_manual.py") for c in fakes.calls))

            print("5. cron install is idempotent and keeps other lines")
            other = "15 3 * * * /usr/bin/true # someone else's job\n"
            fakes.crontab_text = other + wizard.cron_lines(root)[0] + "\n"
            fakes.calls.clear()
            run_wizard(root, fakes, {**ANSWERS, "install_cron": True})
            lines = fakes.crontab_text.splitlines()
            check("one crontab write", [c[0] for c in fakes.calls] == [["crontab", "-"]])
            check("other line kept once, each jobo line once",
                  lines.count(other.strip()) == 1
                  and all(lines.count(w) == 1 for w in wizard.cron_lines(root)), str(lines))
            fakes.calls.clear()
            code, wiz, _ = run_wizard(root, fakes, {**ANSWERS, "install_cron": True})
            check("re-run: no crontab write", fakes.calls == [] and statuses(wiz)["cron"] == "UNCHANGED")
            check("doctor sees cron OK",
                  {c.name: c.status for c in doctor.run_checks(root, offline=True, probe=fakes.probe)}["cron"] == doctor.OK)

            print("6. resume checks and data repo")
            bad = base / "bad.tex"
            bad.write_text("\\documentclass{article}\\begin{document}\\section{Projects}\\end{document}\n")
            fakes.calls.clear()
            code, wiz, _ = run_wizard(root, fakes, {**ANSWERS, "resume_tex": str(bad), "data_repo": "alex/jobo-data"})
            st = statuses(wiz)
            check("a resume with any sections is accepted: nothing edits it", st["resume.tex"] != "FAIL" and code == 0,
                  str(st))
            check("JOBO_DATA_REPO set, gh repo create skipped",
                  "JOBO_DATA_REPO=alex/jobo-data" in (root / ".env").read_text()
                  and st["gh repo create"] == "SKIPPED" and fakes.calls == [])
            env_lines = (root / ".env").read_text().splitlines()
            check(".env keys not duplicated", sum(l.startswith("JOBO_DATA_REPO=") for l in env_lines) == 1)

            print("7. the uploaded resume.pdf follows an edited resume.tex")
            pdir = root / "personal"
            tex, pdf = pdir / personal.RESUME_TEX_FILE, pdir / personal.RESUME_PDF_FILE
            example_pdf = (personal.EXAMPLE_DIR / personal.RESUME_PDF_FILE).read_bytes()

            def edit_tex() -> None:
                tex.write_bytes((personal.EXAMPLE_DIR / personal.RESUME_TEX_FILE).read_bytes() + b"% my edit\n")
                os.utime(pdf, (1, 1))

            pdf.write_bytes(b"%PDF-1.5 built earlier")
            edit_tex()
            fakes.calls.clear()
            code, wiz, _ = run_wizard(root, fakes, {**ANSWERS, "overwrite": True, "resume_tex": str(tex)})
            check("own resume edited: latexmk rebuilds it", pdf.read_bytes() == b"%PDF-1.5 fake", str(statuses(wiz)))
            pdf.write_bytes(b"%PDF-1.5 built earlier")
            edit_tex()
            fakes.calls.clear()
            code, wiz, _ = run_wizard(root, fakes, {**ANSWERS, "resume_tex": ""})
            check("edited template kept (not overwritten): resume.pdf is still rebuilt from it",
                  b"% my edit" in tex.read_bytes() and [c[0][0] for c in fakes.calls] == ["latexmk"],
                  f"{statuses(wiz)} {[c[0][0] for c in fakes.calls]}")
            latexmk = fakes.bins.pop("latexmk")
            edit_tex()
            code, wiz, _ = run_wizard(root, fakes, {**ANSWERS, "overwrite": True, "resume_tex": str(tex)})
            code, wiz, _ = run_wizard(root, fakes, {**ANSWERS, "resume_tex": ""})
            fakes.bins["latexmk"] = latexmk
            check("no latexmk: the example PDF never replaces yours, and you are told to build it",
                  pdf.read_bytes() != example_pdf and statuses(wiz)["resume.pdf"] == "TODO", str(statuses(wiz)))
            pdf.write_bytes(example_pdf)
            row = {c.name: c for c in doctor.run_checks(root, offline=True, probe=fakes.probe)}["resume.pdf"]
            check("doctor: your own setup still holding the fictional example resume is not ready",
                  row.status == doctor.MISSING and "example" in row.detail, f"{row.status} {row.detail}")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)
            personal.reload()

    passed = sum(ok for _, ok in results)
    print(f"{passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
