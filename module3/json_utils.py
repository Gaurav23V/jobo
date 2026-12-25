"""Pull JSON out of a model's answer and repair the usual control-character damage."""

from __future__ import annotations

import json
import re

_JSON_BLOCK_RE = re.compile(r"[\[{].*[\]}]", re.DOTALL)

# A literal newline/tab inside a JSON string value (common when models emit
# multi-line text in a JSON field). Escape control chars that sit between
# unescaped quotes so json.loads can parse it.
_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"')


def repair_json(raw_json: str) -> str:
    """Escape bare control characters inside JSON string literals."""

    def _fix(m: re.Match) -> str:
        s = m.group(0)
        return s.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")

    return _STRING_RE.sub(_fix, raw_json)


def extract_json(raw: str) -> str:
    """Pull the first JSON object/array out of model output."""
    text = (raw or "").strip()
    # Strip markdown fences if present.
    fence = re.search(r"```(?:json)?\s*(.+?)\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    m = _JSON_BLOCK_RE.search(text)
    if m:
        return m.group(0)
    return text
