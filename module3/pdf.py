"""Cover letter to PDF (pandoc, which uses pdflatex)."""

from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)


def cover_to_pdf(text: str, out_pdf: Path) -> Path:
    """Write cover letter to PDF using pandoc; raises if pandoc missing."""
    pandoc = shutil.which("pandoc")
    if not pandoc:
        raise RuntimeError(
            "pandoc not found on PATH; install pandoc to build cover letter PDFs."
        )
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".md",
        encoding="utf-8",
        delete=False,
    ) as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    try:
        proc = subprocess.run(
            [pandoc, str(tmp_path), "-o", str(out_pdf)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0 or not out_pdf.is_file():
            err = (proc.stderr or proc.stdout or "")[:2000]
            raise RuntimeError(f"pandoc failed: {err}")
    finally:
        tmp_path.unlink(missing_ok=True)
    return out_pdf
