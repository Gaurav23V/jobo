#!/usr/bin/env python
"""Module 3 triage with direct Claude Code calls.

  * claude_client: the lean `claude -p` command and its JSON envelope parsing
  * build_fit_profile: fit calls see a one-line-per-project index
  * runner: one fit call warms the cache before the rest run in parallel, the
    dead-listing preflight runs before the cover letter, a picked job gets a
    cover letter and no resume is ever written (no model call, no LaTeX), and a
    failed cover letter is retried by the next run

Runs against a temporary SQLite DB and a temporary artifacts dir. Never
touches data/jobs.db and never makes a real model call (a fake `claude`
binary and a fake llm function stand in). Run directly it also builds the
cover letter PDFs with real pandoc.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from db.models import Base, JobModel  # noqa: E402
from module3 import (  # noqa: E402
    claude_client,
    context_loader,
    llm,
    prompts,
    runner,
)
from module3.schema import CoverLetterCheckOutput, CoverLetterOutput, FitDecisionOutput  # noqa: E402
from module4 import preflight  # noqa: E402
from policy import personal  # noqa: E402

PASS = 0
FAIL = 0

PROFILE_PATH = REPO / "scripts" / "fixtures" / "module3_profile.md"


def check(label: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


# --------------------------------------------------------------------------
# build_fit_profile
# --------------------------------------------------------------------------


def test_fit_profile():
    print("\n[2] build_fit_profile: compact index, same project names")
    full = PROFILE_PATH.read_text(encoding="utf-8")
    compact = context_loader.build_fit_profile(full)
    names = context_loader.list_project_names(full)
    check("under a third of the full profile", len(compact) < len(full) / 3,
          f"{len(compact)} vs {len(full)}")
    head = full[: full.index("# Projects")].rstrip()
    check("intro/experience/skills kept verbatim", compact.startswith(head))
    index_lines = [ln for ln in compact.splitlines() if ln.startswith("- `")]
    check("one index line per project", len(index_lines) == len(names),
          f"{len(index_lines)} vs {len(names)}")
    index_names = [ln[3 : ln.index("`", 3)] for ln in index_lines]
    check("index names are the exact headings", index_names == names)
    check(
        "every index name resolves to its full body for the cover letter",
        all(context_loader.get_project_bodies(full, [n]) for n in index_names),
    )
    check("no index line is huge", max(len(ln) for ln in index_lines) < 600)
    dup = context_loader.get_project_bodies(full, ["RelayDelivery Service", "relay-service"])
    check("two names for one project send its body once", dup.count("## relay-service") == 1)
    check("no ## headings leak into the index", "\n## " not in compact[len(head):])


# --------------------------------------------------------------------------
# claude_client
# --------------------------------------------------------------------------


def _envelope(structured=None, *, result="", is_error=False, usage=None):
    return json.dumps(
        {
            "type": "result",
            "subtype": "error" if is_error else "success",
            "is_error": is_error,
            "result": result,
            "structured_output": structured,
            "usage": usage
            or {
                "input_tokens": 10,
                "cache_read_input_tokens": 1000,
                "cache_creation_input_tokens": 0,
                "output_tokens": 50,
            },
        }
    )


def test_claude_parse():
    print("\n[3] claude_client: command and envelope parsing")
    cmd = claude_client.build_command(
        system_prompt_file=Path("/tmp/x.md"),
        schema=FitDecisionOutput.model_json_schema(),
        model="sonnet",
    )
    joined = " ".join(cmd)
    check("tools disabled", cmd[cmd.index("--tools") + 1] == "")
    check("no settings/CLAUDE.md", cmd[cmd.index("--setting-sources") + 1] == "")
    for flag in ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
        check(f"{flag} set", flag in cmd)
    check("--bare not used (needs an API key, not the subscription)", "--bare" not in cmd)
    check("json output", "--output-format json" in joined)
    schema_arg = json.loads(cmd[cmd.index("--json-schema") + 1])
    check("schema passed", "fit_score" in schema_arg.get("properties", {}))
    check("no --max-turns 1 (structured output needs 2 turns)", "--max-turns" not in cmd)

    before = claude_client.usage_snapshot()
    fit = claude_client.parse_response(
        _envelope({"fit_score": 4, "reasoning": "ok", "highlighted_project_names": ["budget-bot"]}),
        FitDecisionOutput,
    )
    check("structured_output parsed", fit.fit_score == 4 and fit.highlighted_project_names == ["budget-bot"])
    after = claude_client.usage_snapshot()
    check("usage recorded", after.calls == before.calls + 1
          and after.cache_read_tokens == before.cache_read_tokens + 1000)

    fit2 = claude_client.parse_response(
        _envelope(None, result='```json\n{"fit_score": 2, "reasoning": "meh"}\n```'),
        FitDecisionOutput,
    )
    check("falls back to JSON in result text", fit2.fit_score == 2)

    try:
        claude_client.parse_response(_envelope(None, result="rate limited", is_error=True), FitDecisionOutput)
        check("is_error raises", False, "no error")
    except RuntimeError:
        check("is_error raises", True)

    try:
        claude_client.parse_response(_envelope({"fit_score": 9}), FitDecisionOutput)
        check("out-of-range score rejected", False, "no error")
    except Exception:
        check("out-of-range score rejected", True)


def test_claude_subprocess():
    print("\n[4] claude_client: subprocess call, retry, stdin, system file, cwd")
    # The isolated regression runner refuses every subprocess that is not a
    # browser, so subprocess.run is faked here; the code around it is real.
    calls = []

    def fake_run(cmd, *, input, capture_output, text, timeout, cwd):
        sysfile = cmd[cmd.index("--system-prompt-file") + 1]
        calls.append({"args": cmd, "stdin": input, "cwd": cwd,
                      "system": Path(sysfile).read_text(encoding="utf-8")})
        if len(calls) == 1:
            out = json.dumps({"is_error": True, "subtype": "error", "result": "overloaded"})
        else:
            out = json.dumps({"is_error": False, "subtype": "success", "result": "",
                              "structured_output": {"fit_score": 3, "reasoning": "fine"},
                              "usage": {"input_tokens": 5, "output_tokens": 7}})
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    saved = (claude_client.subprocess, claude_client._claude_bin, claude_client.time.sleep)
    claude_client.subprocess = SimpleNamespace(run=fake_run, TimeoutExpired=subprocess.TimeoutExpired)
    claude_client._claude_bin = lambda: "/usr/bin/claude"
    claude_client.time.sleep = lambda _s: None
    try:
        out = claude_client.generate_structured(
            system_instruction="SYSTEM TEXT",
            user_text="USER TEXT",
            response_model=FitDecisionOutput,
            model="haiku",
        )
    finally:
        claude_client.subprocess, claude_client._claude_bin, claude_client.time.sleep = saved
    check("retried after an error envelope", len(calls) == 2, f"{len(calls)} calls")
    check("result validated", out.fit_score == 3)
    check("user text on stdin", calls[-1]["stdin"] == "USER TEXT")
    check("system prompt via file", calls[-1]["system"] == "SYSTEM TEXT")
    check("model passed through", calls[-1]["args"][calls[-1]["args"].index("--model") + 1] == "haiku")
    check("runs outside the repo (no project CLAUDE.md)",
          not str(calls[-1]["cwd"]).startswith(str(REPO)), str(calls[-1]["cwd"]))
    check("scratch dir removed afterwards", not Path(calls[-1]["cwd"]).exists())


# --------------------------------------------------------------------------
# runner, end to end with a fake LLM
# --------------------------------------------------------------------------


def make_session():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    engine = create_engine(f"sqlite:///{tmp.name}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)(), tmp.name


def new_job(session, jid: int, company: str, title_suffix: str = "") -> JobModel:
    job = JobModel(
        id=jid,
        company_name=company,
        job_title=f"Backend Engineer {jid}{title_suffix}",
        job_url=f"https://www.linkedin.com/jobs/view/{jid}/",
        applied=False,
        referred_json="[]",
        metadata_json=json.dumps({"stack": ["Python"]}),
        module2_attempted=True,
        module2_enriched_at=datetime.now(),
        module4_attempts=0,
    )
    session.add(job)
    session.commit()
    return job


# job_id -> scenario
FIT_SCORES = {1: 4, 2: 1, 3: 5, 4: 4, 7: 5}  # 7 is an internship
CLOSED = {3}


class FakePdf:
    """Stands in for module3.pdf when subprocesses are not allowed."""

    @staticmethod
    def cover_to_pdf(text, out_pdf):
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        out_pdf.write_bytes(b"%PDF-fake\n" + text.encode("utf-8"))
        return out_pdf


def test_runner(real_pdf: bool):
    tools = "real pandoc" if real_pdf else "fake PDF tool"
    print(f"\n[5] runner ({tools}): warm-up call, preflight, one cover letter per pick, no resume step")
    session, db_path = make_session()
    art = tempfile.TemporaryDirectory()
    calls: list[tuple] = []
    lock = threading.Lock()
    fail_letter = {4}

    def fake_llm(*, system_instruction, user_text, response_model, model=None):
        start = time.monotonic()
        jid = int(user_text.split("Backend Engineer ", 1)[1].split()[0]) if "Backend Engineer " in user_text else -1
        fields = set(response_model.model_fields)
        with lock:
            calls.append((response_model.__name__, jid, start, system_instruction, user_text, fields))
        if response_model is FitDecisionOutput:
            time.sleep(0.05)
            out = FitDecisionOutput(
                fit_score=FIT_SCORES[jid], reasoning="r", highlighted_project_names=["budget-bot"]
            )
        elif response_model is CoverLetterCheckOutput:
            out = CoverLetterCheckOutput(supported=True, problems=[])
        else:
            if jid in fail_letter:
                raise RuntimeError("model said something unreadable")
            comp = re.search(r"(?m)^company_name:\s*(.+)$", user_text)
            title = re.search(r"(?m)^job_title:\s*(.+)$", user_text)
            letter = (
                "Dear hiring team,\n\nI am based in USA and work remotely. "
                f"I am applying for the {title.group(1).strip() if title else f'Backend Engineer {jid}'} "
                f"role at {comp.group(1).strip() if comp else 'GoodCo'}. "
                "I built Budget Bot \u2014 fast."
            )
            out = CoverLetterOutput(cover_letter=letter)
        with lock:
            calls[-1] += (time.monotonic(),)
        return out

    preflight_seen = []

    def fake_preflight(url):
        jid = int(url.rstrip("/").rsplit("/", 1)[1])
        preflight_seen.append(jid)
        if jid in CLOSED:
            return preflight.PreflightResult(closed=True, reason='page says "closed"', checked=True)
        return preflight.PreflightResult(closed=False, reason="open", checked=True)

    saved = (runner.llm.generate_structured, runner.preflight.check_job_open, runner.pdf)
    if not real_pdf:
        runner.pdf = FakePdf
    saved_env = {k: os.environ.get(k) for k in (
        "JOBO_DEFAULT_RESUME_PDF", "JOBO_ARTIFACTS_DIR", "JOBO_TRIAGE_WORKERS", "JOBO_LLM_BACKEND")}
    runner.llm.generate_structured = fake_llm
    runner.preflight.check_job_open = fake_preflight
    os.environ.update(JOBO_ARTIFACTS_DIR=art.name, JOBO_TRIAGE_WORKERS="4")
    os.environ.pop("JOBO_DEFAULT_RESUME_PDF", None)
    os.environ.pop("JOBO_LLM_BACKEND", None)
    try:
        for jid, company in ((1, "GoodCo"), (2, "PoorFitCo"), (3, "DeadCo"), (4, "FlakyCo")):
            new_job(session, jid, company)
        new_job(session, 7, "InternCo", " Intern")
        result = runner.run_module3(session)
        fail_letter.clear()
        first_calls = list(calls)
        calls.clear()
        again = runner.run_module3(session)
        second_calls = list(calls)
    finally:
        runner.llm.generate_structured, runner.preflight.check_job_open, runner.pdf = saved
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    try:
        fits = [c for c in first_calls if c[0] == "FitDecisionOutput"]
        # Job 3 is closed: found BEFORE scoring, so it never gets a fit call.
        check("4 fit calls (the closed job gets none)", len(fits) == 4, str(len(fits)))
        check("no fit call for the closed job", 3 not in [c[1] for c in fits], str([c[1] for c in fits]))
        first_end = min(fits, key=lambda c: c[2])[-1]
        others_start = sorted(c[2] for c in fits)[1:]
        check("first fit call finished before the others started",
              all(s >= first_end for s in others_start))
        check("fit system prompt carries the compact profile",
              "# Projects (index)" in fits[0][3] and "- **Description:**" not in fits[0][3])
        # The fake jobs are titled "Backend Engineer <id>"; the profile itself
        # may say "Backend Engineer" (the user's real title), so match the numbered form.
        check("job text is not in the shared system prompt",
              not re.search(r"Backend Engineer \d", fits[0][3]) and "job_id:" not in fits[0][3])

        other = [c for c in first_calls if c[0] != "FitDecisionOutput"]
        letters = [c for c in other if c[0] == "CoverLetterOutput"]
        checks = [c for c in other if c[0] == "CoverLetterCheckOutput"]
        check("the other model calls are the cover letter and its fact-check only",
              letters and checks and all(c[5] == {"cover_letter"} for c in letters)
              and all(c[5] == {"supported", "problems"} for c in checks),
              str(sorted({(c[0], tuple(sorted(c[5]))) for c in other})))
        check("one letter per picked, open job and a fact-check for the letter that passed code checks",
              sorted(c[1] for c in letters) == [1, 4] and sorted(c[1] for c in checks) == [1],
              str(sorted(c[1] for c in letters)) + " / " + str(sorted(c[1] for c in checks)))
        system, user = letters[0][3], letters[0][4]
        resume_tex = personal.resume_tex_path().read_text(encoding="utf-8")
        check("cover letter prompt carries the base resume text and no editing instructions",
              resume_tex.strip() in system and "skills_section" not in system + user
              and "resume_needs_update" not in system + user and "tailor" not in (system + user).lower())
        check("cover letter prompt keeps the voice rules",
              "No em dashes" in system and "No AI-tell phrasing" in system and personal.first_name() in system)

        check("result counters",
              (result.phase1_run, result.phase1_closed, result.phase2_run, result.phase2_closed, result.failed)
              == (4, 1, 1, 0, 1),
              str((result.phase1_run, result.phase1_closed, result.phase2_run, result.phase2_closed, result.failed, result.errors)))
        # every job about to be scored is checked; the picked ones are checked again before the letter
        check("liveness checked before scoring and again before the letter",
              sorted(preflight_seen) == sorted([1, 2, 3, 4, 7, 1, 4, 4]),
              str(preflight_seen))

        rows = {j.id: j for j in session.query(JobModel).all()}
        check("poor fit not queued", rows[2].should_apply is False)
        check("internship not queued despite fit 5",
              rows[7].should_apply is False and rows[7].module3_fit_score == 5)
        check("dead listing marked closed before scoring, no cover letter",
              rows[3].module4_closed_at is not None and rows[3].should_apply is False
              and rows[3].module3_fit_score is None
              and str(rows[3].module4_last_status).startswith("closed:posting_closed:")
              and not rows[3].module3_cover_pdf_path,
              repr((rows[3].module4_closed_at, rows[3].should_apply, rows[3].module3_fit_score, rows[3].module4_last_status)))
        check("picked job gets its cover letter",
              rows[1].module3_cover_pdf_path == str((Path(art.name) / "1" / "cover.pdf").resolve())
              and Path(rows[1].module3_cover_pdf_path).is_file())
        check("no per-job resume path is stored", all(not r.module3_resume_pdf_path for r in rows.values()))
        check("no resume source or PDF is written",
              not list(Path(art.name).rglob("resume*")), str(list(Path(art.name).rglob("resume*"))))
        check("the resume the applications upload is the final one",
              personal.final_resume_path().read_bytes() == (personal.resume_pdf_path()).read_bytes())
        if not real_pdf:
            check("em dashes are still replaced in the letter",
                  "\u2014".encode() not in Path(rows[1].module3_cover_pdf_path).read_bytes()
                  and b"Budget Bot ,  fast." in Path(rows[1].module3_cover_pdf_path).read_bytes())
        manifest = json.loads((Path(art.name) / "1" / "manifest.json").read_text())
        check("manifest describes the cover letter only",
              manifest["cover_pdf_path"] == rows[1].module3_cover_pdf_path
              and not {"resume_tailored", "resume_pdf_path"} & set(manifest))

        check("a failed cover letter leaves the job queued with no cover path, then only it is retried",
              [(c[0], c[1]) for c in second_calls] == [("CoverLetterOutput", 4), ("CoverLetterCheckOutput", 4)]
              and again.phase2_run == 1 and bool(rows[4].module3_cover_pdf_path) and rows[4].should_apply,
              str([(c[0], c[1]) for c in second_calls]))
    finally:
        session.close()
        os.unlink(db_path)
        art.cleanup()


def test_exclusions():
    print("\n[7] exclusions: internships never queued")
    from module3 import exclusions

    for title in ("Software Engineer Intern", "Backend Internship", "SDE Interns - 2026",
                  "Full Stack Software Engineer Intern", "INTERN, Platform"):
        check(f"excluded: {title!r}", exclusions.exclusion_reason(title) is not None)
    for title in ("Internal Tools Engineer", "Software Engineer I, International Expansion",
                  "Backend Engineer", "Interface Developer", "", None):
        check(f"kept: {title!r}", exclusions.exclusion_reason(title) is None)
    profile = context_loader.load_profile_text(PROFILE_PATH)
    compact = context_loader.build_fit_profile(profile)
    check("fit profile carries the hard exclusions",
          "Internships of any kind" in compact and "9 LPA" in compact)
    system = prompts.fit_system(profile_markdown=compact)
    check("fit prompt: a missing salary alone fails no floor, a rule requiring a stated one applies",
          "does not fail a salary floor for that reason alone" in system
          and "explicitly requires the posting to state the salary" in system
          and "never fails a salary floor" not in system)


def test_queued_selection():
    print("\n[8] triage --queued: only the live apply queue")
    from module3 import query as m3query

    session, db_path = make_session()
    try:
        # id -> (should_apply, applied, closed, scored, has_paths)
        states = {
            1: (True, False, False, True, True),    # queued, cover letter done -> picked
            2: (True, False, False, True, False),   # queued, no cover letter -> picked
            3: (True, True, False, True, True),     # applied -> skipped
            4: (True, False, True, True, True),     # closed listing -> skipped
            5: (False, False, False, True, False),  # poor fit -> skipped
            6: (None, False, False, False, False),  # never scored -> skipped
        }
        for jid, (sa, applied, closed, scored, paths) in states.items():
            job = new_job(session, jid, f"Co{jid}")
            job.should_apply = sa
            job.applied = applied
            job.module4_closed_at = datetime.now() if closed else None
            job.module3_fit_score = 4 if scored else None
            job.module3_resume_pdf_path = "/x/r.pdf" if paths else None
            job.module3_cover_pdf_path = "/x/c.pdf" if paths else None
            if paths:
                job.metadata_json = json.dumps({"stack": ["Python"], "_letter_checked_version": 1})
        session.commit()
        got = [j.id for j in m3query.list_jobs_for_module3(session, queued=True)]
        check("queued picks exactly the pending apply rows", got == [1, 2], str(got))
        got_one = [j.id for j in m3query.list_jobs_for_module3(session, queued=True, job_id=3)]
        check("queued + job_id on an applied job selects nothing", got_one == [], str(got_one))

        # An ordinary run: only the missing cover letter (and the unscored row) is work.
        # The legacy resume column plays no part either way.
        new_job(session, 7, "NoResumePathCo")
        row = session.get(JobModel, 7)
        row.should_apply, row.module3_fit_score, row.module3_cover_pdf_path = True, 4, "/x/c.pdf"
        row.metadata_json = json.dumps({"stack": ["Python"], "_letter_checked_version": 1})
        new_job(session, 8, "OldPathNoLetterCo")
        row = session.get(JobModel, 8)
        row.should_apply, row.module3_fit_score, row.module3_resume_pdf_path = True, 4, "/x/r.pdf"
        session.commit()
        got = [j.id for j in m3query.list_jobs_for_module3(session)]
        check("a cover letter is enough; scored jobs with one are never redone", got == [2, 6, 8], str(got))
    finally:
        session.close()
        os.unlink(db_path)


def test_backend_switch():
    print("\n[6] llm: claude is the only backend")
    old = os.environ.get("JOBO_LLM_BACKEND")
    try:
        os.environ.pop("JOBO_LLM_BACKEND", None)
        check("claude is the default", llm.backend() == "claude")
        check("unset: no error, check_backend passes", llm.backend_error() is None and llm.check_backend() is None)
        for fine in ("claude", "Claude", " CLAUDE ", ""):
            os.environ["JOBO_LLM_BACKEND"] = fine
            check(f"JOBO_LLM_BACKEND={fine!r}: fine", llm.backend_error() is None and llm.backend() == "claude")
        os.environ["JOBO_LLM_BACKEND"] = "Hermes"
        msg = llm.backend_error()
        check("JOBO_LLM_BACKEND=hermes: an error that names the removal and the last Hermes commit",
              bool(msg) and "df19a5c" in msg and "Hermes" in msg, str(msg))
        try:
            llm.check_backend()
            raised = ""
        except RuntimeError as e:
            raised = str(e)
        check("check_backend raises it before any job is touched", raised == msg and "df19a5c" in raised, raised)
    finally:
        if old is None:
            os.environ.pop("JOBO_LLM_BACKEND", None)
        else:
            os.environ["JOBO_LLM_BACKEND"] = old


def main(real_pdf: bool = False) -> int:
    """Entrypoint. The isolated regression runner imports this module and calls
    main(), which forbids subprocesses, so the PDF tool is faked there. Running
    the file directly builds real cover letter PDFs (needs pandoc, pdflatex)."""
    print("module 3 triage regressions")
    test_fit_profile()
    test_claude_parse()
    test_claude_subprocess()
    test_runner(real_pdf)
    test_backend_switch()
    test_exclusions()
    test_queued_selection()
    # Report in the runner's convention ("N/N passed"); scripts/
    # run_isolated_regressions.py::check_count parses this.
    total = PASS + FAIL
    print(f"\n{PASS}/{total} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main(real_pdf=True))
