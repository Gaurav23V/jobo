"""Which model ran how many jobs in a pipeline run, and when jobo switched models.

Shared by `jobo status` (module4/run_status.py) and `jobo run-report` (module4/run_report.py).
Read-only: the run log's summary lines (main.py prints them) and the limit events in
`<state dir>/model_events.jsonl` (policy/model_limits.py).
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from policy import model_limits

_STAGE_RE = re.compile(r"=== (triage|apply) starting ===")
_COUNTS_RE = re.compile(r"^\s+(?:Models|Scored by):\s+(.+)$")
_COUNT_RE = re.compile(r"(\S+) x(\d+)")
_OUT_RES = (
    re.compile(r"^\s+MODELS OUT OF USAGE:\s*([^;]+)"),
    # printed by the stage itself, so it is there even if the process died before its summary
    re.compile(r"(?:Stopping the apply stage|Triage stopped early): (Both models are out of usage \([^)]*\))"),
    re.compile(r"Apply stage not started: (.+? is out of usage until .+?)(?:\. The apply stage did not start|$)"),
)


def from_log(log_path: Path) -> tuple[dict[str, dict[str, int]], dict[str, str]]:
    """({stage: {model id: jobs}}, {stage: why no model was left}) from a run log."""
    jobs: dict[str, dict[str, int]] = {}
    out: dict[str, str] = {}
    stage = ""
    try:
        with Path(log_path).open(errors="replace") as fh:
            for line in fh:
                started = _STAGE_RE.search(line)
                if started:
                    stage = started.group(1)
                    continue
                if not stage:
                    continue
                counts = _COUNTS_RE.match(line)
                if counts:
                    found = {model: int(n) for model, n in _COUNT_RE.findall(counts.group(1))}
                    if found:
                        jobs[stage] = found
                for rx in _OUT_RES:
                    hit = rx.search(line.rstrip("\n"))
                    if hit:
                        out.setdefault(stage, hit.group(1).strip())
    except OSError:
        pass
    return jobs, out


def switches(start: datetime, end: datetime) -> list[dict]:
    """Limit events that mattered between `start` and `end` (naive local or aware), one per
    stretch a model was out: hit during the run, or hit earlier and still out when it began."""
    lo, hi = start.astimezone(), end.astimezone()
    out: list[dict] = []
    last: dict[str, dict] = {}
    for event in sorted(model_limits.read_events(), key=lambda e: e["at"]):
        if event.get("kind") != "limit":
            continue
        at, until, model = event["at"], event.get("until"), str(event.get("model") or "")
        if at > hi or (until or at) < lo:
            continue
        prior = last.get(model)
        if prior and prior["until"] and at.isoformat() <= prior["until"]:
            if until and until.isoformat() > prior["until"]:
                prior["until"] = until.isoformat()
            continue
        record = {"model": model, "stage": str(event.get("stage") or ""), "at": at.isoformat(),
                  "until": until.isoformat() if until else None}
        last[model] = record
        out.append(record)
    return out


def summary(log_path: Path, start: datetime, end: datetime) -> dict:
    jobs, out = from_log(log_path)
    return {"jobs": jobs, "switches": switches(start, end), "out": out, "started": start.astimezone().isoformat()}


def _by_name(counts: dict[str, int]) -> str:
    """"Sonnet 3, DeepSeek 5": model ids folded into plain names."""
    named: dict[str, int] = {}
    for model, n in counts.items():
        name = model_limits.short_name(model)
        named[name] = named.get(name, 0) + n
    return ", ".join(f"{name} {n}" for name, n in sorted(named.items(), key=lambda kv: -kv[1]))


def _when(iso: str, day: datetime) -> str:
    moment = datetime.fromisoformat(iso).astimezone()
    return f"{moment:%H:%M}" if moment.date() == day.astimezone().date() else f"{moment:%a %d %b %H:%M}"


def _other(model: str) -> str:
    """The name of the model jobo goes to when `model` is out. A model that is not the
    configured backup (the primary, or an old stored id such as claude-agent/sonnet) switches
    to the backup; the backup switches back to the primary."""
    primary, fallback = model_limits.primary_model(), model_limits.fallback_model()
    key = model_limits.block_key(model)
    if key == model_limits.block_key(fallback) and key != model_limits.block_key(primary):
        return model_limits.short_name(primary)
    return model_limits.short_name(fallback)


def lines(data: dict | None, now: datetime | None = None) -> list[str]:
    """Plain lines for a text report; empty when the run used no model and nothing switched."""
    if not data:
        return []
    now = (now or datetime.now()).astimezone()
    run_start = datetime.fromisoformat(data["started"])
    out: list[str] = []
    parts = [f"{stage} {_by_name(data['jobs'][stage])}" for stage in ("triage", "apply") if data["jobs"].get(stage)]
    if parts:
        out.append("Models (jobs each ran): " + "; ".join(parts))
    for event in data["switches"]:
        name = model_limits.short_name(event["model"])
        head = f"{name} ran out of usage at {_when(event['at'], run_start)} ({event['stage'] or 'run'})"
        if not event["until"]:
            out.append(head)
            continue
        back = _when(event["until"], run_start)
        other_out = any(
            model_limits.short_name(e["model"]) != name and e["until"]
            and datetime.fromisoformat(e["at"]) <= datetime.fromisoformat(event["at"]) < datetime.fromisoformat(e["until"])
            for e in data["switches"])
        if other_out:
            out.append(f"{head}, until {back}; {_other(event['model'])} was out too, so no model was left")
            continue
        passed = datetime.fromisoformat(event["until"]) <= now
        out.append(f"{head}: switched to {_other(event['model'])} until {back}"
                   + (f", then back to {name}" if not passed else f"; {name} usable again from then"))
    return out
