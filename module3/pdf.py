"""Cover letter to PDF (pandoc, which uses pdflatex)."""

from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)


def contact_line() -> str:
    """The candidate's contact line from the personal settings (non-empty fields only)."""
    from policy import personal

    parts = [
        personal.email(),
        str(personal.get("phone", "") or "").strip(),
        str(personal.get("location", "") or "").strip(),
        str(personal.get("linkedin_url", "") or "").strip(),
        str(personal.get("github_url", "") or "").strip(),
        str(personal.get("website_url", "") or "").strip(),
    ]
    return " · ".join(p for p in parts if p)


def cover_header() -> str:
    """Name and contact line printed at the top of the cover letter PDF only."""
    from policy import personal

    name = personal.full_name() or personal.first_name()
    contact = contact_line()
    lines = [f"**{name}**"] if name else []
    if contact:
        lines.append(contact)
    return "\n\n".join(lines).strip()


def cover_to_pdf(text: str, out_pdf: Path) -> Path:
    """Write cover letter to PDF using pandoc; raises if pandoc missing.

    The PDF carries the candidate's name and contact line from the personal
    settings at the top (taken from settings, never written by the model), and
    page numbering is switched off so a one-page letter has no stray page number.
    """
    pandoc = shutil.which("pandoc")
    if not pandoc:
        raise RuntimeError(
            "pandoc not found on PATH; install pandoc to build cover letter PDFs."
        )
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    header = cover_header()
    full_text = f"{header}\n\n{text}" if header else text
    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".md",
        encoding="utf-8",
        delete=False,
    ) as tmp:
        tmp.write(full_text)
        tmp_path = Path(tmp.name)
    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".tex",
        encoding="utf-8",
        delete=False,
    ) as hdr:
        hdr.write("\\pagenumbering{gobble}\n")
        header_path = Path(hdr.name)
    try:
        proc = subprocess.run(
            [
                pandoc,
                str(tmp_path),
                "-o",
                str(out_pdf),
                "--include-in-header",
                str(header_path),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0 or not out_pdf.is_file():
            err = (proc.stderr or proc.stdout or "")[:2000]
            raise RuntimeError(f"pandoc failed: {err}")
    finally:
        tmp_path.unlink(missing_ok=True)
        header_path.unlink(missing_ok=True)
    return out_pdf
