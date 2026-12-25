"""Serialize a job row into prompt-safe text.

Two sources of truth stay apart in the bundle: the job board's rewritten
summary (``metadata_json``) and, for sources that rewrite postings, the
employer's own page / public job JSON (``metadata_json['_employer_page']``).
Where they differ the employer's page wins (module3/prompts.py says so).
"""

import json
from typing import Any

from db.models import JobModel
from policy import work_mode


def _employer_page_lines(emp: dict) -> list[str]:
    out = ["", "employer_page (read from the employer's own page or public job JSON; AUTHORITATIVE — its text and application questions win over the board summary above):"]
    simple = (
        ("source", "read_by"),
        ("final_url", "url"),
        ("status", "http_status"),
        ("title", "title"),
        ("company", "company"),
        ("location", "job_location (where the job sits; a requirement only if the text says so)"),
        ("employment_type", "employment_type"),
        ("remote", "remote_work"),
        ("applicant_locations", "jsonld_applicant_location_requirements"),
        ("valid_through", "jsonld_valid_through"),
        ("error", "read_error (the page could not be read; nothing below it is a restriction or closure)"),
    )
    for key, label in simple:
        value = emp.get(key)
        if value not in (None, "", [], {}):
            out.append(f"{label}: {value}")
    questions = emp.get("questions") or []
    if questions:
        out.append("application_questions (available without submitting anything):")
        out.extend(f"- {q}" for q in questions)
    desc = str(emp.get("description") or "").strip()
    if desc:
        out.extend(["", "employer_description (text from the employer's own posting):", "---", desc, "---"])
    page_text = str(emp.get("page_text") or "").strip()
    if page_text and page_text != desc:
        out.extend(["", "employer_page_visible_text (the visible text of the employer's page, including form questions):", "---", page_text, "---"])
    return out


def build_job_bundle_text(job: JobModel) -> str:
    meta: Any
    try:
        meta = json.loads(job.metadata_json or "{}")
    except json.JSONDecodeError:
        meta = {"_parse_error": "invalid metadata_json", "raw": job.metadata_json}
    employer = None
    if isinstance(meta, dict):
        employer = meta.pop("_employer_page", None)
        if not isinstance(employer, dict):
            employer = None
    meta_str = json.dumps(meta, indent=2, ensure_ascii=False)
    label = work_mode.label_from_metadata(meta)

    lines = [
        f"job_id: {job.id}",
        f"company_name: {job.company_name or ''}",
        f"job_title: {job.job_title or ''}",
        f"location: {job.location or ''}",
        '  (job-board label only; a bare country such as "USA" is NOT a stated requirement)',
        f"job_url: {job.job_url}",
        f"source_platform: {job.source_platform or ''}",
    ]
    if label:
        if label == work_mode.REMOTE:
            lines.append(
                "linkedin_work_mode_label: Remote (from LinkedIn's signed-in job page; "
                "the posting itself says Remote — stated fact)"
            )
        else:
            lines.append(
                f"linkedin_work_mode_label: {label} (from LinkedIn's signed-in job page; "
                f"the posting itself says {label})"
            )
    lines += [
        "",
        "metadata_json (job-board summary; a board may rewrite the employer's text; where it differs from employer_page below, employer_page wins):",
        meta_str,
    ]
    if employer:
        lines.extend(_employer_page_lines(employer))
    return "\n".join(lines)
