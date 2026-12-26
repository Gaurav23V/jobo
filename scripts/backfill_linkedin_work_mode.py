#!/usr/bin/env python3
"""Backfill LinkedIn's own work-mode labels (Remote / Hybrid / On-site) into the DB.

Input is a JSON map produced outside the repo (read-only label reads; no
personal data lives here):

    {"<job_id>": {"label": "Remote" | "Hybrid" | "On-site" | "",
                  "closed": true | false,
                  "detail": "optional page wording"}, ...}

Dry-run by default (prints counts, writes nothing). With --apply:

  * stores a read label in metadata_json['linkedin_work_mode'] (Remote included);
  * On-site / Hybrid on a not-applied row is rejected in code: status
    ``not_eligible:<clear reason>`` and permanently dropped (no attempt charged);
  * a closed: true row that was not applied is marked closed via
    module4.persist.mark_closed (the JSON's detail when given, else the generic
    "LinkedIn page says no longer accepting applications");
  * an applied row keeps its applied state and status untouched (only its label
    metadata may be stored).

Usage:
  python scripts/backfill_linkedin_work_mode.py --labels labels.json            # dry run
  python scripts/backfill_linkedin_work_mode.py --labels labels.json --apply    # write
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from db.models import JobModel  # noqa: E402
from module4 import persist as apply_persist  # noqa: E402
from policy import work_mode  # noqa: E402

DEFAULT_CLOSED_DETAIL = "LinkedIn page says no longer accepting applications"


def default_db_path() -> Path:
    return Path(os.environ.get("JOBO_DB_PATH") or (REPO / "data" / "jobs.db"))


def _entry(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    return {"label": raw}


def _closed_detail(entry: dict) -> str:
    for key in ("detail", "text", "reason", "closed_text", "message"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:600]
    return DEFAULT_CLOSED_DETAIL


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels", required=True, help="JSON file: {job_id: {label, closed, detail}}")
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    parser.add_argument("--db", help="SQLite database path (default: JOBO_DB_PATH or data/jobs.db)")
    args = parser.parse_args(argv)

    labels_path = Path(args.labels)
    try:
        data = json.loads(labels_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"could not read labels {labels_path}: {e}")
        return 1
    if not isinstance(data, dict):
        print("labels file must be a JSON object {job_id: {label, closed, ...}}")
        return 1

    db_path = Path(args.db) if args.db else default_db_path()
    if not db_path.is_file():
        print(f"no database at {db_path}")
        return 1
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False, "timeout": 30}
    )
    session = sessionmaker(bind=engine)()
    stats: Counter = Counter()
    dry = not args.apply
    try:
        for key, raw in data.items():
            try:
                jid = int(key)
            except (TypeError, ValueError):
                stats["bad_id"] += 1
                continue
            job = session.get(JobModel, jid)
            if job is None:
                stats["missing_job"] += 1
                continue
            stats["found"] += 1
            entry = _entry(raw)
            label = work_mode.normalize_label(entry.get("label"))
            if job.applied:
                # An applied row is never written at all (applied state, status and metadata).
                stats["applied_untouched"] += 1
                continue
            if label:
                if work_mode.label_from_metadata(job.metadata_json) != label:
                    job.metadata_json = work_mode.set_label(job.metadata_json, label)
                    if not dry:
                        session.add(job)
                    stats["label_stored"] += 1
            else:
                stats["no_label"] += 1
            if entry.get("closed"):
                detail = _closed_detail(entry)
                apply_persist.mark_closed(
                    session, job, status="closed", detail=detail, dry_run=dry
                )
                stats["closed"] += 1
                continue
            if work_mode.is_rejected_label(label):
                reason = work_mode.reject_reason(label)
                apply_persist.mark_status(
                    session, job, f"not_eligible:{reason[:600]}", dry_run=dry
                )
                apply_persist.drop_permanently(session, job, dry_run=dry)
                stats["rejected"] += 1
                continue
            stats["left_queued" if job.should_apply else "left_unchanged"] += 1
        if not dry:
            session.commit()
    finally:
        session.close()
        engine.dispose()

    print(f"rows in labels file: {len(data)}")
    print(f"found in DB: {stats['found']}")
    for key in (
        "label_stored", "rejected", "closed", "applied_untouched", "no_label",
        "left_queued", "left_unchanged", "missing_job", "bad_id",
    ):
        if stats[key]:
            print(f"  {key}: {stats[key]}")
    print("applied" if args.apply else "DRY RUN - nothing written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
