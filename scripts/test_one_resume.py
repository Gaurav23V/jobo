#!/usr/bin/env python3
"""One resume: every application uploads the candidate's final resume.

jobo used to write a resume per job and store its path in
jobs.module3_resume_pdf_path. That step is gone, but old databases still hold
those paths, and none of them may ever be uploaded again. Offline: the apply
agent, browser, Gmail and model are fakes; rows carry an old tailored path and
each apply route is checked byte for byte.

Run: uv run python scripts/test_one_resume.py
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import os
import shutil
import sys
import tempfile
from contextlib import ExitStack
from email import message_from_bytes, policy as email_policy
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
TMP = Path(tempfile.mkdtemp(prefix="jobo-one-resume-"))
PERSONAL = TMP / "personal"
shutil.copytree(REPO / "personal.example", PERSONAL)
os.environ.update(
    JOBO_PERSONAL_DIR=str(PERSONAL),
    JOBO_UPLOAD_COPY_DIR=str(TMP / "copies"),
    JOBO_ARTIFACTS_DIR=str(TMP / "artifacts"),
)
for _name in ("JOBO_DEFAULT_RESUME_PDF", "JOBO_EMAIL_APPLY", "JOBO_APPLY_MAX_JOBS"):
    os.environ.pop(_name, None)

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import bw_test_support  # noqa: E402,F401  (stub bw only)
from db.models import Base, JobModel  # noqa: E402
from module3 import runner as triage_runner  # noqa: E402
from module4 import agent_driver, email_apply, parallel, query, runner, upload_names  # noqa: E402
from module4.guards import resume_guard  # noqa: E402
from policy import personal  # noqa: E402

RESUME = PERSONAL / "resume.pdf"
FINAL = b"%PDF-1.5\n% the one final resume\n"
TAILORED = b"%PDF-1.5\n% an old per-job tailored resume, must never leave this machine\n"
COVER = b"%PDF-1.5\n% this job's cover letter\n"
results: list[tuple[str, bool]] = []


def check(label: str, ok: bool, note: str = "") -> None:
    results.append((label, bool(ok)))
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'' if ok or not note else ': ' + note}")


def _file(name: str, data: bytes) -> str:
    path = Path(tempfile.mkdtemp(dir=TMP)) / name
    path.write_bytes(data)
    return str(path)


def _reset_resume(data: bytes = FINAL) -> None:
    RESUME.write_bytes(data)


def _session():
    engine = create_engine(f"sqlite:///{tempfile.mkdtemp(dir=TMP)}/jobs.db")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _job(s, jid: int, url: str = "", *, tailored: str | None = "file", cover: str | None = "file", **kw):
    """A queued row as an old database holds it: tailored path + cover letter."""
    row = JobModel(
        id=jid, company_name=f"Company{jid}", job_title="Backend Engineer",
        job_url=url or f"https://www.linkedin.com/jobs/view/{jid}/",
        should_apply=True, applied=False, module3_fit_score=4,
        module2_enriched_at=datetime.datetime.now(),
        module3_resume_pdf_path=_file("resume.pdf", TAILORED) if tailored == "file" else tailored,
        module3_cover_pdf_path=_file("cover.pdf", COVER) if cover == "file" else cover,
        **kw,
    )
    s.add(row)
    s.commit()
    return row


class FakeGmail:
    def __init__(self):
        self.created: list[bytes] = []
        self.sent: list[bytes] = []
        self.stored: dict[str, bytes] = {}
        self.updated: list[str] = []

    def users(self):
        return self

    def getProfile(self, userId):
        return SimpleNamespace(execute=lambda: {"emailAddress": personal.email()})

    def drafts(self):
        return SimpleNamespace(create=self._create, get=self._get, update=self._update, send=self._send_draft)

    def messages(self):
        return SimpleNamespace(send=self._send)

    def _create(self, userId, body):
        self.created.append(base64.urlsafe_b64decode(body["message"]["raw"]))
        did = f"d{len(self.created)}"
        self.stored[did] = self.created[-1]
        return SimpleNamespace(execute=lambda: {"id": did})

    def _get(self, userId, id, format):  # noqa: A002 - Gmail's own parameter names
        assert format == "raw"
        raw = base64.urlsafe_b64encode(self.stored[id]).decode()
        return SimpleNamespace(execute=lambda: {"id": id, "message": {"raw": raw}})

    def _update(self, userId, id, body):  # noqa: A002
        self.updated.append(id)
        self.stored[id] = base64.urlsafe_b64decode(body["message"]["raw"])
        return SimpleNamespace(execute=lambda: {"id": id})

    def _send(self, userId, body):
        self.sent.append(base64.urlsafe_b64decode(body["raw"]))
        return SimpleNamespace(execute=lambda: {"id": f"m{len(self.sent)}"})

    def _send_draft(self, userId, body):
        self.sent.append(self.stored[body["id"]])
        return SimpleNamespace(execute=lambda: {"id": f"m{len(self.sent)}"})


def _attachments(raw: bytes) -> dict[str, bytes]:
    msg = message_from_bytes(raw, policy=email_policy.default)
    return {p.get_filename(): p.get_payload(decode=True) for p in msg.iter_attachments()}


def _email_body(**_k):
    name = personal.full_name()
    return email_apply.EmailDraft(subject=f"Application - {name}", body=f"Hi, resume attached.\n{name}")


def run(s, *, outcome=None, gmail=None, after_agent=None, **kwargs):
    """runner.run_module4 with everything outside the code under test faked.

    The fake sits below opencode_driver.run_apply_agent, so it sees exactly what
    the tool server would be handed: the named copy and the guard state."""
    seen = SimpleNamespace(agent=[], browser=[])

    def fake_run_job(**k):
        path = Path(k["resume_path"])
        seen.agent.append(SimpleNamespace(
            job_id=k["job_id"], resume_name=path.name, resume=path.read_bytes(),
            guard_name=agent_driver._JOB.upload_name, prompt=k["user_prompt"],
            cover=Path(k["cover_path"]).read_bytes() if k["cover_path"] else None))
        if after_agent:
            after_agent()
        return outcome or agent_driver.ApplyOutcome("stuck", "probe")

    def fake_browser(*_a, **_k):
        seen.browser.append("start")
        return "http://127.0.0.1:1"

    with ExitStack() as st:
        for target, name, kw in (
            (runner.browser_session, "ensure_browser_running", {"side_effect": fake_browser}),
            (runner.browser_session, "ensure_healthy", {"return_value": "http://127.0.0.1:1"}),
            (runner.browser_session, "close_extra_tabs", {}),
            (runner.browser_session, "forget_tabs", {}),
            (runner.preflight, "check_job_open", {"return_value": SimpleNamespace(should_skip=False)}),
            (runner.opencode_driver, "_run_job", {"side_effect": fake_run_job}),
            (runner.opencode_driver, "preflight_problem", {"return_value": None}),
            (runner, "_warn_if_vault_unusable", {}),
            (runner.submission_audit, "write_audit_record", {}),
            (runner.circuit_breaker, "is_tripped", {"return_value": None}),
            (runner.circuit_breaker, "record_failure", {}),
            (runner.linkedin_session, "check_session",
             {"return_value": runner.linkedin_session.SessionState("signed_in", "test")}),
            (runner.time, "sleep", {}),
            (email_apply, "_service", {"return_value": gmail}),
            (email_apply, "compose", {"side_effect": lambda *a, **k: _email_body()}),
        ):
            st.enter_context(patch.object(target, name, **kw))
        seen.result = runner.run_module4(s, **kwargs)
    return seen


ROUTES = (
    ("LinkedIn Easy Apply", "https://www.linkedin.com/jobs/view/1001/"),
    ("external form", "https://job-boards.greenhouse.io/example/jobs/1002"),
    ("Google Form", "https://docs.google.com/forms/d/e/1FAIpQLSexample/viewform"),
)


def test_browser_routes():
    print("\n[1] browser apply routes upload the final resume, never the old tailored one")
    for jid, (route, url) in enumerate(ROUTES, start=1001):
        _reset_resume()
        s = _session()
        _job(s, jid, url)
        seen = run(s)
        got = seen.agent[0] if seen.agent else None
        check(f"{route}: the agent is handed the final resume", bool(got) and got.resume == FINAL,
              "no agent run" if not got else got.resume[:60].decode(errors="replace"))
        want = upload_names.upload_name(jid, RESUME)
        check(f"{route}: under this job's unique name, which the guard expects",
              bool(got) and got.resume_name == want == got.guard_name and want in got.prompt,
              f"{got.resume_name if got else None} != {want}")
        check(f"{route}: the cover letter still goes with it", bool(got) and got.cover == COVER)

    s = _session()
    _job(s, 1010, tailored=None)
    _job(s, 1011, tailored=str(TMP / "deleted" / "resume.pdf"), module4_attempts=1)
    seen = run(s)
    check("no stored resume path (new rows): applied with the final resume",
          any(a.job_id == 1010 and a.resume == FINAL for a in seen.agent))
    check("a stored path that no longer exists is ignored too",
          any(a.job_id == 1011 and a.resume == FINAL for a in seen.agent))

    _reset_resume(FINAL + b"% edited today\n")
    s = _session()
    _job(s, 1012)
    seen = run(s)
    check("the file is read at apply time: an edited resume is what goes out",
          bool(seen.agent) and seen.agent[0].resume == FINAL + b"% edited today\n")

    _reset_resume()
    other = FINAL + b"% from JOBO_DEFAULT_RESUME_PDF\n"
    s = _session()
    _job(s, 1013)
    with patch.dict(os.environ, {"JOBO_DEFAULT_RESUME_PDF": _file("mine.pdf", other)}):
        seen = run(s)
    check("JOBO_DEFAULT_RESUME_PDF wins when set", bool(seen.agent) and seen.agent[0].resume == other)


def test_cover_letter_still_required():
    print("\n[2] a job whose cover letter failed waits, as before")
    _reset_resume()
    s = _session()
    waiting = _job(s, 1101, cover=None)
    _job(s, 1102)
    check("it goes to the back of the queue, so it takes no slot of a capped run",
          [j.id for j in query.list_jobs_to_apply(s)] == [1102, 1101])
    seen = run(s)
    s.refresh(waiting)
    check("not applied, not charged",
          [a.job_id for a in seen.agent] == [1102] and not waiting.module4_attempts
          and waiting.module4_last_status is None and seen.result.attempted == 1,
          str(seen.result.details))


def test_email():
    print("\n[3] email applications attach the final resume")
    _reset_resume()
    mail_outcome = agent_driver.parse_verdict(
        "STATUS: email_apply\nDETAIL: only an email application\n"
        "EMAIL_APPLY: mailto:careers@proseware.example\nFIELDS_FILLED_JSON: {}\n")
    s, gmail = _session(), FakeGmail()
    _job(s, 1201)
    with patch.dict(os.environ, {"JOBO_EMAIL_APPLY": "send"}):
        run(s, outcome=mail_outcome, gmail=gmail)
    files = _attachments(gmail.sent[0]) if gmail.sent else {}
    check("sent mail: final resume under this job's name, plus the cover letter",
          files.get(upload_names.upload_name(1201, RESUME)) == FINAL and COVER in files.values()
          and len(files) == 2, str(sorted(files)))
    check("sent mail: no tailored bytes anywhere", TAILORED not in files.values())

    # A draft parked before this change already holds the tailored resume.
    def parked(jid: int, resume_bytes: bytes, *, html: bool = False):
        s, gmail = _session(), FakeGmail()
        msg = EmailMessage()
        msg["To"], msg["Subject"] = "careers@proseware.example", "Application (edited by hand)"
        msg.set_content("Hi,\n\nMy own edited words.\n")
        if html:
            msg.add_alternative('<p>Hi, <a href="https://example.com">my site</a></p>', subtype="html")
        old_name = f"{upload_names.CANDIDATE_SLUG}_Resume_{jid}_{hashlib.sha256(resume_bytes).hexdigest()[:6]}.pdf"
        msg.add_attachment(resume_bytes, maintype="application", subtype="pdf", filename=old_name)
        msg.add_attachment(COVER, maintype="application", subtype="pdf",
                           filename=f"{upload_names.CANDIDATE_SLUG}_Cover_Letter_{jid}_abcdef.pdf")
        gmail.stored["old"] = msg.as_bytes()
        job = _job(s, jid, module4_last_status=email_apply.draft_status(
            "old", "careers@proseware.example", "Application (edited by hand)"))
        with patch.dict(os.environ, {"JOBO_EMAIL_APPLY": "send"}):
            seen = run(s, gmail=gmail)
        s.refresh(job)
        return job, gmail, seen

    job, gmail, seen = parked(1202, TAILORED)
    files = _attachments(gmail.sent[0]) if gmail.sent else {}
    check("old draft: its tailored attachment is replaced by the final resume",
          files.get(upload_names.upload_name(1202, RESUME)) == FINAL and TAILORED not in files.values()
          and len(files) == 2, str(sorted(files)))
    sent = message_from_bytes(gmail.sent[0], policy=email_policy.default) if gmail.sent else None
    check("old draft: recipient, subject, text and cover letter are kept",
          bool(sent) and sent["To"] == "careers@proseware.example" and sent["Subject"] == "Application (edited by hand)"
          and "My own edited words." in sent.get_body(("plain",)).get_content() and COVER in files.values())
    check("old draft: counted as sent, no agent", job.applied and not seen.agent)

    job, gmail, seen = parked(1204, TAILORED, html=True)
    sent = message_from_bytes(gmail.sent[0], policy=email_policy.default) if gmail.sent else None
    html = sent.get_body(("html",)) if sent else None
    check("old draft written in Gmail (HTML): formatting and links survive the swap",
          bool(html) and '<a href="https://example.com">my site</a>' in html.get_content()
          and _attachments(gmail.sent[0]).get(upload_names.upload_name(1204, RESUME)) == FINAL
          and TAILORED not in _attachments(gmail.sent[0]).values())

    job, gmail, seen = parked(1203, FINAL)
    check("a draft that already carries the final resume is sent untouched", not gmail.updated and len(gmail.sent) == 1)


def _raises(fn) -> str:
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        return str(e) or type(e).__name__
    return ""


def test_missing_resume():
    print("\n[4] no resume: stop before any work, apply nothing")
    for label, prepare in (("missing", RESUME.unlink), ("empty", lambda: RESUME.write_bytes(b""))):
        _reset_resume()
        prepare()
        for dry_run in (False, True):
            s = _session()
            job = _job(s, 1301)
            seen = run(s, dry_run=dry_run)
            s.refresh(job)
            verdict = runner.health_verdict(seen.result)
            check(f"{label} resume, dry_run={dry_run}: no browser, no agent, verdict FAILED naming the file",
                  not seen.browser and not seen.agent and verdict.label == "FAILED"
                  and str(RESUME) in " ".join(verdict.reasons), str(seen.result.details))
            check(f"{label} resume, dry_run={dry_run}: the job is untouched",
                  job.module4_attempts in (0, None) and job.module4_last_status is None and job.should_apply)

    _reset_resume()
    RESUME.unlink()
    s = _session()
    _job(s, 1302)
    with patch.object(runner, "apply_preflight", return_value=True), \
            patch.object(parallel.subprocess, "Popen", side_effect=AssertionError("worker started")):
        result = parallel.run_parallel(s, form_workers=2)
    check("parallel run: stops before any worker starts", str(RESUME) in result.apply_unusable, result.apply_unusable)

    calls = []
    with patch.object(triage_runner.llm, "generate_structured", side_effect=lambda **k: calls.append(k)):
        why = _raises(lambda: triage_runner.run_module3(s))
    check("triage: stops before any model call", str(RESUME) in why and not calls, why)

    why = _raises(lambda: email_apply.apply_by_email(
        s.get(JobModel, 1302), email_apply.Mailto("careers@proseware.example"), how="send",
        generate=lambda **k: calls.append(k), svc=FakeGmail()))
    check("email: stops before writing the mail", str(RESUME) in why and not calls, why)

    _reset_resume()
    with patch.dict(os.environ, {"JOBO_DEFAULT_RESUME_PDF": str(TMP / "nope.pdf")}):
        s = _session()
        _job(s, 1303)
        seen = run(s)
    check("JOBO_DEFAULT_RESUME_PDF naming no file stops the run, not a silent other resume",
          not seen.agent and "JOBO_DEFAULT_RESUME_PDF" in seen.result.apply_unusable, seen.result.apply_unusable)

    _reset_resume()
    s = _session()
    _job(s, 1304)
    later = _job(s, 1305)
    seen = run(s, after_agent=RESUME.unlink)
    s.refresh(later)
    check("removed mid-run: the next job is not applied or charged, the stage stops",
          [a.job_id for a in seen.agent] == [1304] and not later.module4_attempts
          and str(RESUME) in seen.result.apply_unusable and seen.result.attempted == 1, str(seen.result.details))


def test_wrong_saved_resume_guard():
    print("\n[5] unique names and the wrong-saved-resume guard")
    _reset_resume()
    a, b = (Path(upload_names.prepare(jid, str(RESUME), "resume")) for jid in (1401, 1402))
    check("one source, one name per job", a.name != b.name and "_1401_" in a.name and "_1402_" in b.name)
    check("named copies are byte-identical", a.read_bytes() == b.read_bytes() == FINAL)
    old = upload_names.upload_name(1401, _file("resume.pdf", TAILORED))
    check("this job's old tailored upload has another name", old != a.name and "_1401_" in old)
    for label, card in (("this job's old tailored upload", old), ("a saved resume.pdf", "resume.pdf")):
        state = {"modal": True, "cards": [{"name": card}, {"name": a.name}], "selected": [card]}
        allowed, why = resume_guard.judge(state, a.name, True)
        check(f"Easy Apply: {label} selected is refused", not allowed, why)
    allowed, why = resume_guard.judge({"modal": True, "cards": [{"name": a.name}], "selected": [a.name]}, a.name, True)
    check("Easy Apply: the final resume's card is accepted", allowed, why)
    allowed, why = resume_guard.judge_external(
        [{"url": "https://example.com/apply", "other_ours": [old.lower()]}], a.name, {})
    check("external form showing the old tailored upload is refused", not allowed, why)


def main() -> int:
    try:
        test_browser_routes()
        test_cover_letter_still_required()
        test_email()
        test_missing_resume()
        test_wrong_saved_resume_guard()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    passed = sum(ok for _, ok in results)
    print(f"\n{passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
