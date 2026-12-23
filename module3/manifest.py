"""Per-application audit manifest for Module 3 (the cover letter).

A small JSON file beside each job's cover letter PDF saying which resume text and
profile version it was written from. Which resume file was uploaded is recorded
at apply time (module4/submission_audit.py).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def write_manifest(
    *,
    art_dir: Path,
    job_id: int,
    company: str,
    title: str,
    resume_latex: str,
    profile_markdown: str,
    cover_pdf_path: str,
) -> Path:
    """Write manifest.json in art_dir. Returns its path."""
    manifest = {
        "job_id": job_id,
        "company": company,
        "title": title,
        "generated_at": datetime.now().isoformat(),
        "resume_tex_hash": _sha256(resume_latex),
        "candidate_profile_hash": _sha256(profile_markdown),
        "cover_pdf_path": cover_pdf_path,
    }
    art_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = art_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2))
    return manifest_path
