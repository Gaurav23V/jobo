"""Triage's fallback model: one structured call through `opencode run` (DeepSeek on the OpenCode Go plan).

Used only when the Sonnet subscription is out of usage (module3/llm.py decides). Same contract as
module3.claude_client.generate_structured: system + user text + Pydantic response model ->
validated instance, retried on invalid output.

What differs from `claude -p`:
  * no system-prompt flag: the system text is put in front of the user message;
  * no JSON-schema flag: the prompt carries the schema and asks for ONLY a JSON object, the
    answer is the LAST non-empty `text` event of `--format json`, parsed and validated here;
  * the usage limit is an `error` event (provider.go-limit / provider.free-limit /
    provider.quota, policy.model_limits.LIMIT_ERROR_TYPES) carrying the reset time.

The process is isolated like the apply agent's: empty config dir, no Claude Code / project
config, every permission denied (the model gets no tools), an empty working directory, the
prompt on a stdin pipe, secrets scrubbed from the environment, a timeout.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from module3.claude_client import extract_json, repair_json
from policy import model_limits

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

MAX_ATTEMPTS = 3
DEFAULT_TIMEOUT_SEC = 300
DEFAULT_WORKERS = 4
OPENCODE_CONFIG = {"$schema": "https://opencode.ai/config.json", "permission": {"*": "deny"}}


class DeepSeekLimitError(RuntimeError):
    """The fallback model is out of usage too. `until` is its reset time, None when unreadable.
    Never retried."""

    def __init__(self, message: str, until=None):
        super().__init__(message)
        self.message = message
        self.until = until


class DeepSeekUnavailable(RuntimeError):
    """The fallback cannot run at all (no opencode binary). Never retried."""


def call_timeout() -> int:
    raw = os.environ.get("JOBO_OPENCODE_TRIAGE_TIMEOUT_SEC", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else DEFAULT_TIMEOUT_SEC


def _workers() -> int:
    raw = os.environ.get("JOBO_OPENCODE_TRIAGE_WORKERS", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else DEFAULT_WORKERS


# The fit phase runs up to 12 calls at once; a fallback process is heavier than a `claude -p`
# one, so only a few run side by side (the rest wait their turn).
_slots_lock = threading.Lock()
_slots: tuple[int, threading.Semaphore] | None = None


def _slot() -> threading.Semaphore:
    global _slots
    with _slots_lock:
        size = _workers()
        if _slots is None or _slots[0] != size:
            _slots = (size, threading.Semaphore(size))
        return _slots[1]


def build_prompt(system_instruction: str, user_text: str, schema: dict) -> str:
    return (
        f"{system_instruction.strip()}\n\n"
        "=== INPUT ===\n"
        f"{user_text.strip()}\n\n"
        "=== OUTPUT FORMAT ===\n"
        "Answer with ONLY a single JSON object that matches this JSON schema. No prose before or "
        "after it, no markdown fences, no comments. Every required property must be present.\n"
        f"{json.dumps(schema, ensure_ascii=False)}\n"
    )


def build_command(binary: str, model: str) -> list[str]:
    # --archived keeps hundreds of triage sessions out of the user's OpenCode session list.
    # --title stops opencode's extra title-writing request, which would send the job text
    # a second time and spend Go usage.
    return [binary, "run", "--standalone", "--archived", "--title", "jobo triage",
            "--format", "json", "-m", model]


def parse_events(stdout: str) -> tuple[str, dict | None]:
    """(text of the LAST non-empty `text` event, the last `error` event's error dict or None)."""
    text, error = "", None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "text":
            part = str(((event.get("part") or {}).get("text")) or "")
            if part.strip():
                text = part.strip()
        elif kind == "error":
            err = event.get("error")
            error = err if isinstance(err, dict) else {"type": "error", "message": str(err)}
    return text, error


def _validate(text: str, response_model: type[T]) -> T:
    candidate = extract_json(text)
    try:
        return response_model.model_validate_json(candidate)
    except ValidationError:
        return response_model.model_validate(json.loads(repair_json(candidate)))


def _one_attempt(binary: str, model: str, prompt: str, response_model: type[T]) -> T:
    from module4 import opencode_driver  # lazy: importing module4 pulls in the whole apply runner

    with tempfile.TemporaryDirectory(prefix="jobo-opencode-triage-") as tmp:
        cwd, config_dir = Path(tmp) / "cwd", Path(tmp) / "config"
        cwd.mkdir()
        config_dir.mkdir()
        env = opencode_driver.process_environment(OPENCODE_CONFIG, config_dir)
        with _slot():
            proc = subprocess.run(
                build_command(binary, model),
                input=prompt,
                capture_output=True,
                text=True,
                timeout=call_timeout(),
                cwd=cwd,
                env=env,
            )
    stdout, stderr = proc.stdout or "", proc.stderr or ""
    text, error = parse_events(stdout)
    if error is not None:
        etype = str(error.get("type") or "error")
        if model_limits.is_limit_error(etype):
            raise DeepSeekLimitError(str(error.get("message") or etype)[:300],
                                     model_limits.reset_from_error(error))
        if not text:
            raise RuntimeError(f"opencode error ({etype}): {str(error.get('message') or '')[:300]}")
    if not text:
        # No events at all (a failed start, or the plain-text error format): the limit notice
        # may sit on stderr as "Error: OpenCode Go 5 hour usage limit reached ...".
        if not stdout.strip():
            line = model_limits.find_subscription_limit(stderr)
            if line:
                raise DeepSeekLimitError(line, model_limits.parse_reset_text(stderr))
        raise RuntimeError(f"opencode exited {proc.returncode} with no answer: {stderr.strip()[:300] or stdout.strip()[:300]}")
    return _validate(text, response_model)


def generate_structured(
    *,
    system_instruction: str,
    user_text: str,
    response_model: type[T],
    model: str | None = None,
) -> T:
    """One structured answer from the fallback model; up to MAX_ATTEMPTS tries on bad output.

    Raises DeepSeekLimitError (out of usage, not retried), DeepSeekUnavailable (no opencode),
    or RuntimeError after the last failed attempt."""
    from module4 import opencode_driver  # lazy, see _one_attempt

    model = model or model_limits.fallback_model()
    binary = opencode_driver.opencode_binary()
    if not binary:
        raise DeepSeekUnavailable("the opencode binary was not found (set JOBO_OPENCODE_BIN or install it)")
    prompt = build_prompt(system_instruction, user_text, response_model.model_json_schema())
    last_err: Exception | str | None = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            return _one_attempt(binary, model, prompt, response_model)
        except (DeepSeekLimitError, DeepSeekUnavailable):
            raise
        except subprocess.TimeoutExpired:
            last_err = f"timeout after {call_timeout()}s"
            logger.warning("%s triage call timed out (attempt %s/%s)", model, attempt + 1, MAX_ATTEMPTS)
        except FileNotFoundError as e:  # the binary vanished between lookup and run
            raise DeepSeekUnavailable(f"could not start opencode: {e}") from e
        except Exception as e:  # noqa: BLE001 - invalid output, empty output, other failures: retry
            last_err = e
            logger.warning("%s triage call failed (attempt %s/%s): %s", model, attempt + 1, MAX_ATTEMPTS, e)
        if attempt + 1 < MAX_ATTEMPTS:
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{model} structured call failed after {MAX_ATTEMPTS} attempts: {last_err}")
