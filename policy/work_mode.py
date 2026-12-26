"""LinkedIn's work-mode label (Remote / Hybrid / On-site): one shared reader and policy.

LinkedIn's signed-in job page shows the job's own work mode near the title. The
site's JSON-LD (when present) has a separate ``remote_hybrid_onsite`` field, so
this label is stored under its own metadata key (``linkedin_work_mode``) and
never overwrites that one. An unreadable or signed-out page simply has no
label.

The one rule the user set: a posting that *says* On-site or Hybrid is rejected
in code before any model call. A posting that says Remote is passed to scoring
as a stated fact. No label (unreadable page, signed-out browser, unknown
layout) is never a rejection.

The JS extractor scopes its DOM search to the job's own top card / title area
and excludes similar-jobs lists (``aside`` and sections whose class, id or
testid says similar / related / recommended), so a label from another listing
on the same page can never be read as this job's.
"""

from __future__ import annotations

import json
from typing import Any, Optional

REMOTE = "Remote"
HYBRID = "Hybrid"
ONSITE = "On-site"
LABELS = (REMOTE, HYBRID, ONSITE)
REJECTED_LABELS = frozenset({HYBRID, ONSITE})

# The stable metadata_json key. ``remote_hybrid_onsite`` (JSON-LD) stays separate.
WORK_MODE_KEY = "linkedin_work_mode"

_ALIASES = {
    "remote": REMOTE,
    "hybrid": HYBRID,
    "on-site": ONSITE,
    "onsite": ONSITE,
    "on site": ONSITE,
}

_REJECT_REASON = (
    "Work mode: LinkedIn job page labels this job {label} "
    "(the posting says so; not remote). Rejected in code."
)

# One JS snippet, used by module2/linkedin_fetch.py (Playwright page.evaluate)
# and module4/linkedin_router.py (CDP Runtime.evaluate via _CLASSIFY_JS and
# read_work_mode). Returns "Remote", "Hybrid", "On-site" or "".
WORK_MODE_JS = r"""
(() => {
  try {
    const LABEL_RE = /^(on[-\s]?site|hybrid|remote)$/i;
    const BAD_RE = /(similar|related|recommend)/i;
    const visible = (e) => {
      if (!e || !e.getBoundingClientRect) return false;
      const r = e.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return false;
      try {
        const s = window.getComputedStyle(e);
        if (s && (s.display === 'none' || s.visibility === 'hidden')) return false;
      } catch (_) {}
      return true;
    };
    const sig = (e) => {
      if (!e || e.nodeType !== 1) return '';
      const cls = typeof e.className === 'string' ? e.className : '';
      return ((e.id || '') + ' ' + cls + ' ' + (e.getAttribute('data-testid') || '')).trim();
    };
    // Similar / related / recommended sections are off limits wherever they sit.
    const bad = new Set();
    const addBad = (e) => { if (e && e.nodeType === 1) bad.add(e); };
    document.querySelectorAll('aside, section, div, ul, li').forEach((e) => {
      if (e.tagName === 'ASIDE') addBad(e);
      const s = sig(e);
      if (s && BAD_RE.test(s)) addBad(e);
    });
    // A "Similar jobs" heading makes its container (never main/body) off limits.
    document.querySelectorAll('h1, h2, h3, h4, h5, strong, p, span').forEach((h) => {
      const t = (h.innerText || '').replace(/\s+/g, ' ').trim();
      if (!t || t.length > 60) return;
      if (/^(similar jobs|similar|related jobs|recommended jobs|recommended for you|jobs you may be interested in|people also viewed)$/i.test(t)) {
        let cur = h;
        for (let i = 0; i < 5 && cur; i++, cur = cur.parentElement) {
          if (cur.tagName === 'BODY' || cur.tagName === 'MAIN' || cur.tagName === 'HTML') break;
          addBad(cur);
        }
      }
    });
    const inBad = (e) => {
      for (let n = e; n && n.nodeType === 1; n = n.parentElement) {
        if (bad.has(n) || n.tagName === 'ASIDE') return true;
        const s = sig(n);
        if (s && BAD_RE.test(s)) return true;
      }
      return false;
    };
    const title = document.querySelector('main h1') || document.querySelector('h1');
    const topSelectors = [
      '.job-details-jobs-unified-top-card',
      '.jobs-unified-top-card',
      '[data-testid="job-details-jobs-unified-top-card"]',
      '[class*="job-details-jobs-unified-top-card"]'
    ];
    const hasSimilarInside = (e) => !!e.querySelector(
      'aside, [class*="similar"], [class*="related"], [class*="recommend"], ' +
      '[data-testid*="similar"], [data-testid*="related"], [data-testid*="recommend"]'
    );
    const roots = [];
    const addRoot = (e) => {
      if (!e || e.nodeType !== 1 || roots.includes(e) || inBad(e)) return;
      if (e.tagName === 'MAIN' || e.tagName === 'BODY' || e.tagName === 'HTML') return;
      if (hasSimilarInside(e)) return;  // never scan a container that holds similar jobs
      roots.push(e);
    };
    // 1. The job's own top card, when the layout has one.
    for (const sel of topSelectors) {
      const c = document.querySelector(sel);
      if (c && !inBad(c)) { addRoot(c); break; }
    }
    // 2. The title area around h1 (no whole-main fallback).
    if (title) {
      let area = title.closest(
        '.job-details-jobs-unified-top-card, .jobs-unified-top-card, ' +
        '[data-testid="job-details-jobs-unified-top-card"], ' +
        '[class*="job-details-jobs-unified-top-card"]'
      );
      if (!area) {
        area = title.parentElement;
        for (let i = 0; i < 4 && area && area.parentElement; i++) {
          const p = area.parentElement;
          if (p.tagName === 'MAIN' || p.tagName === 'BODY' || p.tagName === 'HTML') break;
          if (inBad(p)) break;
          area = p;
        }
      }
      addRoot(area);
    }
    if (!roots.length) return '';
    const seen = new Set();
    const hits = [];
    roots.forEach((root) => {
      const cands = [root, ...root.querySelectorAll('a, button, span, li')];
      cands.forEach((e) => {
        if (seen.has(e) || !visible(e) || inBad(e)) return;
        seen.add(e);
        const t = (e.innerText || '').replace(/\s+/g, ' ').trim();
        if (!LABEL_RE.test(t)) return;
        let dist = 0;
        if (title) {
          const tr = title.getBoundingClientRect();
          const er = e.getBoundingClientRect();
          dist = Math.abs((er.top + er.bottom) / 2 - (tr.top + tr.bottom) / 2) * 1000
               + Math.abs((er.left + er.right) / 2 - (tr.left + tr.right) / 2);
        }
        hits.push({t: t.toLowerCase(), dist: dist, order: hits.length});
      });
    });
    if (!hits.length) return '';
    hits.sort((a, b) => (a.dist - b.dist) || (a.order - b.order));
    const t = hits[0].t;
    if (t === 'remote') return 'Remote';
    if (t === 'hybrid') return 'Hybrid';
    return 'On-site';
  } catch (e) {
    return '';
  }
})()
""".strip()


def normalize_label(value: Any) -> str:
    """Canonical ``Remote`` / ``Hybrid`` / ``On-site``, or "" for no / unknown label."""
    if not isinstance(value, str):
        return ""
    key = " ".join(value.split()).lower()
    return _ALIASES.get(key, "")


def label_from_metadata(metadata_json_or_dict: Any) -> str:
    """The stored LinkedIn work-mode label from a metadata JSON string or dict, or ""."""
    meta: Any = metadata_json_or_dict
    if isinstance(meta, str):
        try:
            meta = json.loads(meta or "{}")
        except (TypeError, ValueError):
            return ""
    if not isinstance(meta, dict):
        return ""
    for key, value in meta.items():
        if str(key).strip().lower() == WORK_MODE_KEY:
            return normalize_label(value)
    return ""


def is_rejected_label(label: Any) -> bool:
    """True only for On-site / Hybrid. Remote and no label are never rejected."""
    return normalize_label(label) in REJECTED_LABELS


def reject_reason(label: Any) -> str:
    """Clear reason for a rejected label ("" when the label is not rejected)."""
    norm = normalize_label(label)
    if norm not in REJECTED_LABELS:
        return ""
    return _REJECT_REASON.format(label=norm)


def rejection_detail(label: Any) -> str:
    """Short stored-status detail for the label (used by backfill/reporting)."""
    norm = normalize_label(label)
    if not norm:
        return ""
    return f"{WORK_MODE_KEY}={norm}"


def set_label(metadata_json: Any, label: Any) -> Any:
    """Store (or remove, for an empty label) the key in metadata_json.

    Takes a JSON string or dict and returns the same shape. Other keys and the
    JSON-LD ``remote_hybrid_onsite`` key are left untouched.
    """
    if isinstance(metadata_json, dict):
        out = dict(metadata_json)
    else:
        try:
            parsed = json.loads(metadata_json or "{}")
        except (TypeError, ValueError):
            parsed = {}
        out = parsed if isinstance(parsed, dict) else {}
    norm = normalize_label(label)
    if norm:
        out[WORK_MODE_KEY] = norm
    else:
        for key in [k for k in out if str(k).strip().lower() == WORK_MODE_KEY]:
            out.pop(key, None)
    if isinstance(metadata_json, dict):
        return out
    return json.dumps(out, ensure_ascii=False, default=str)
