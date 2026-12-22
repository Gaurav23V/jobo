"""LLM via Claude Code one-shot (`claude -p`): the triage backend.

A pure text-in, JSON-out job, so Claude Code runs with tools, settings, MCP and
slash commands all switched off: ~1k tokens of overhead, and --json-schema
validates the reply for us.

Contract: system + user text + Pydantic response model -> validated instance,
retried on failure.

Put the part of the prompt that is identical across jobs (instructions,
profile, base resume) in system_instruction: Claude Code caches the system
prompt, so parallel fit calls re-read it cheaply instead of paying full price
for it on every job.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from module3.claude_auth import ClaudeAuthError, is_auth_error
from policy import model_limits

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

DEFAULT_MODEL = "sonnet"
DEFAULT_EFFORT = "low"
DEFAULT_TIMEOUT_SEC = 300
MAX_ATTEMPTS = 3


class ClaudeLimitError(RuntimeError):
    """`claude -p` says the subscription is out of usage (session / weekly / usage limit).

    Never retried: a second call a few seconds later gets the same answer. `until` is the
    reset time the message names (aware UTC datetime), None when it names none. The caller
    (module3/llm.py) blocks the subscription until then and switches to the fallback model."""

    def __init__(self, message: str, until=None):
        super().__init__(message)
        self.message = message
        self.until = until


# Longest `result` text of a NON-error envelope still scanned for the limit wording: a real
# limit notice is one short line, a model answer that merely quotes a job description is not.
_LIMIT_SCAN_MAX_CHARS = 500


def _load_envelope(stdout: str | None) -> dict | None:
    try:
        envelope = json.loads(stdout or "")
    except ValueError:
        return None
    return envelope if isinstance(envelope, dict) else None


def detect_limit(stdout: str | None, stderr: str | None) -> ClaudeLimitError | None:
    """The subscription-limit error hiding in a failed `claude -p` call, or None.

    UNVERIFIED: the exact wording, exit code and stream of `claude -p`'s limit notice are not
    captured anywhere in this repo (the CLI binary carries "You've hit your session limit",
    "You've hit your limit", "usage limit reached" ...). So this is deliberately robust: the
    envelope's `result`, stdout and stderr are all scanned, whatever the exit code and whether
    or not `is_error` is set (policy.model_limits.find_subscription_limit).

    Only call it for a call that produced NO usable answer. An answer that merely quotes the
    words (a job description about "usage limit reached") must never be read as a limit:
      * a JSON envelope with `is_error` set: its `result` (and stderr) are scanned;
      * a JSON envelope without `is_error` and without structured output (the answer was
        unparseable): only a short `result` is scanned, plus stderr;
      * anything else (plain text or empty stdout): stdout and stderr are scanned.
    """
    envelope = _load_envelope(stdout)
    if envelope is not None:
        if not envelope.get("is_error") and envelope.get("structured_output") is not None:
            return None
        result = str(envelope.get("result") or "")
        if not envelope.get("is_error") and len(result.strip()) > _LIMIT_SCAN_MAX_CHARS:
            result = ""
        texts = [result, stderr]
    else:
        texts = [stdout, stderr]
    line = model_limits.find_subscription_limit(*texts)
    if line is None:
        return None
    until = model_limits.parse_reset_text(line)
    if until is None:
        for text in texts:
            until = model_limits.parse_reset_text(text)
            if until is not None:
                break
    return ClaudeLimitError(line, until)


_JSON_BLOCK_RE = re.compile(r"[\[{].*[\]}]", re.DOTALL)

# A literal newline/tab inside a JSON string value (common when models emit
# multi-line LaTeX in a JSON field). Escape control chars that sit between
# unescaped quotes so json.loads can parse it.
_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"')


def repair_json(raw_json: str) -> str:
    """Escape bare control characters inside JSON string literals."""

    def _fix(m: re.Match) -> str:
        s = m.group(0)
        return s.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")

    return _STRING_RE.sub(_fix, raw_json)


def extract_json(raw: str) -> str:
    """Pull the first JSON object/array out of CLI output."""
    text = (raw or "").strip()
    # Strip markdown fences if present.
    fence = re.search(r"```(?:json)?\s*(.+?)\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    m = _JSON_BLOCK_RE.search(text)
    if m:
        return m.group(0)
    return text


def _claude_bin() -> str:
    explicit = os.environ.get("JOBO_CLAUDE_BIN", "").strip()  # tests point it at a fake `claude`
    if explicit:
        return explicit
    path = shutil.which("claude")
    if not path:
        raise RuntimeError("claude CLI not found on PATH; install Claude Code first.")
    return path


def default_model() -> str:
    return os.environ.get("JOBO_CLAUDE_MODEL", "").strip() or DEFAULT_MODEL


def effort() -> str:
    return os.environ.get("JOBO_CLAUDE_EFFORT", "").strip() or DEFAULT_EFFORT


def call_timeout() -> int:
    raw = os.environ.get("JOBO_CLAUDE_TIMEOUT_SEC", "").strip()
    if raw.isdigit():
        return int(raw)
    return DEFAULT_TIMEOUT_SEC


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens

    def summary(self) -> str:
        per_call = self.prompt_tokens // self.calls if self.calls else 0
        return (
            f"calls={self.calls} prompt_tokens={self.prompt_tokens} "
            f"(uncached={self.input_tokens} cache_read={self.cache_read_tokens} "
            f"cache_write={self.cache_write_tokens}) output={self.output_tokens} "
            f"avg_prompt_per_call={per_call}"
        )


# Running totals for this process. Fit calls run on a thread pool, hence the lock.
_usage = Usage()
_usage_lock = threading.Lock()


def usage_snapshot() -> Usage:
    with _usage_lock:
        return Usage(**vars(_usage))


def _record_usage(u: dict) -> None:
    with _usage_lock:
        _usage.calls += 1
        _usage.input_tokens += int(u.get("input_tokens") or 0)
        _usage.cache_read_tokens += int(u.get("cache_read_input_tokens") or 0)
        _usage.cache_write_tokens += int(u.get("cache_creation_input_tokens") or 0)
        _usage.output_tokens += int(u.get("output_tokens") or 0)


def build_command(*, system_prompt_file: Path, schema: dict, model: str) -> list[str]:
    return [
        _claude_bin(),
        "-p",
        "--model", model,
        "--effort", effort(),
        "--system-prompt-file", str(system_prompt_file),
        # No tools, no MCP servers, no user/project settings or CLAUDE.md, no
        # skills: this is a single structured answer, not an agent task.
        "--tools", "",
        "--strict-mcp-config",
        "--setting-sources", "",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--output-format", "json",
        "--json-schema", json.dumps(schema, ensure_ascii=False),
    ]


def parse_response(stdout: str, response_model: type[T]) -> T:
    """Validate the `--output-format json` envelope against response_model."""
    envelope = json.loads(stdout)
    if not isinstance(envelope, dict):
        raise ValueError(f"unexpected claude output: {stdout[:300]}")
    usage = envelope.get("usage")
    if isinstance(usage, dict):
        _record_usage(usage)
    if envelope.get("is_error"):
        message = (
            f"claude returned an error ({envelope.get('subtype')}): "
            f"{str(envelope.get('result'))[:500]}"
        )
        if is_auth_error(str(envelope.get("result"))):
            raise ClaudeAuthError(message)
        raise RuntimeError(message)
    structured = envelope.get("structured_output")
    if structured is not None:
        return response_model.model_validate(structured)
    # No structured_output: fall back to parsing JSON out of the text result.
    candidate = extract_json(str(envelope.get("result") or ""))
    try:
        return response_model.model_validate_json(candidate)
    except ValidationError:
        return response_model.model_validate(json.loads(repair_json(candidate)))


def generate_structured(
    *,
    system_instruction: str,
    user_text: str,
    response_model: type[T],
    model: str | None = None,
) -> T:
    """Call `claude -p` once per attempt; validate against response_model; retry on failure."""
    schema = response_model.model_json_schema()
    model = model or default_model()

    last_err: Exception | str | None = None
    # A scratch dir doubles as cwd so no project CLAUDE.md or .claude/ is picked up.
    with tempfile.TemporaryDirectory(prefix="jobo-claude-") as tmp:
        system_file = Path(tmp) / "system.md"
        system_file.write_text(system_instruction.strip(), encoding="utf-8")
        cmd = build_command(system_prompt_file=system_file, schema=schema, model=model)

        for attempt in range(MAX_ATTEMPTS):
            try:
                proc = subprocess.run(
                    cmd,
                    input=user_text.strip(),
                    capture_output=True,
                    text=True,
                    timeout=call_timeout(),
                    cwd=tmp,
                )
                if proc.returncode != 0 and not (proc.stdout or "").strip():
                    message = f"claude exited {proc.returncode}: {(proc.stderr or '')[:500]}"
                    if is_auth_error(proc.stderr):
                        raise ClaudeAuthError(message)
                    limit = detect_limit(proc.stdout, proc.stderr)
                    if limit is not None:
                        raise limit
                    raise RuntimeError(message)
                try:
                    return parse_response(proc.stdout or "", response_model)
                except (ClaudeAuthError, ClaudeLimitError):
                    raise
                except Exception:
                    limit = detect_limit(proc.stdout, proc.stderr)
                    if limit is not None:
                        raise limit
                    raise
            except ClaudeAuthError:
                # The login is gone: a retry two seconds later gets the same
                # answer (GHO-77: 3 calls a job, 462 for nothing). The runner
                # stops the stage after a few of these.
                raise
            except ClaudeLimitError:
                # Out of usage: a retry gets the same answer. The caller blocks the
                # subscription and switches to the fallback model.
                raise
            except subprocess.TimeoutExpired:
                last_err = f"timeout after {call_timeout()}s"
                logger.warning(
                    "Claude call timed out (attempt %s/%s)", attempt + 1, MAX_ATTEMPTS
                )
            except Exception as e:  # noqa: BLE001 - keep retrying any failure
                last_err = e
                logger.warning(
                    "Claude call failed (attempt %s/%s): %s", attempt + 1, MAX_ATTEMPTS, e
                )
            time.sleep(2 * (attempt + 1))

    raise RuntimeError(f"Claude structured call failed after {MAX_ATTEMPTS} attempts: {last_err}")
