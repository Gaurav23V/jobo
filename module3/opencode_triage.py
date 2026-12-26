"""One structured call through `opencode run` (every triage model step).

OpenCode is the only model runner for triage: the primary model is OpenKodo's
`deepseek-v4.1-flash-1214` with its thinking variant (`-m openkodo/...#high|max`), and the
backup is `opencode-go/deepseek-v4.1-flash`, each chosen by module3/llm.py through
policy/model_limits.py. Contract: system + user text + Pydantic response model -> validated
instance, retried only on invalid / incomplete output, a timeout or another ordinary failure.

What is specific to `opencode run`:
  * the system text is put in front of the user message and the prompt carries the schema,
    asking for ONLY a JSON object; the answer is the LAST non-empty `text` event of
    `--format json`, parsed and validated here;
  * an unavailable model is an `error` event (provider.quota / provider.go-limit /
    provider.free-limit / provider.auth) or a `retry` event (provider.rate-limit /
    provider.internal / provider.transport, which OpenCode would retry forever). The stream is
    read while it runs, so the first such event aborts the process at once and raises
    ModelUnavailable with the reset time, if any; never retried;
  * the OpenKodo key is synced into OpenCode's own sign-in store (policy/openkodo.py) before
    an OpenKodo model runs; a missing key or store is OpenCodeUnavailable without starting a
    process;
  * the process is isolated like the apply agent's: empty config dir, the CLI's own
    compatibility layer and project config off, every tool permission denied (the model gets no tools), an empty working
    directory, the prompt on a stdin pipe, secrets (including OPENKODO_API_KEY) scrubbed from
    the environment, a timeout.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import random
import signal
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from module3.json_utils import extract_json, repair_json
from policy import model_limits, openkodo

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

MAX_ATTEMPTS = 3
# OpenCode retries a 429 itself (exponential backoff) and never gives up; after this many
# consecutive short-429 retry events the run is stopped and the same call is retried by jobo
# with a short growing wait and jitter, this many times, before the backup model is used.
# 10 tries with a 60 s cap spans roughly 6 minutes of a busy key (shared concurrency limit),
# and a retry-after up to 60 s is always waited out.
SHORT_RATE_LIMIT_EVENTS = 3
MAX_RATE_LIMIT_RETRIES = 10
RATE_LIMIT_WAIT_BASE_SEC = 2.0
RATE_LIMIT_WAIT_MAX_SEC = 60.0
DEFAULT_TIMEOUT_SEC = 300
DEFAULT_WORKERS = 2

_EOF = object()


class ModelUnavailable(RuntimeError):
    """The model cannot answer now: out of usage, refused credentials, rate limited, provider
    or transport failure. `until` is the reset time its error named, None when unreadable.
    Never retried; the caller blocks the base model id and switches to its backup."""

    def __init__(self, message: str, until=None):
        super().__init__(message)
        self.message = message
        self.until = until


class OpenCodeUnavailable(RuntimeError):
    """The call cannot be made at all (no opencode binary, no usable OpenKodo key/store).
    Never retried."""


class RateLimitBusy(RuntimeError):
    """A short 429 (concurrency_limit, or retry-after up to 60 s): wait and retry the same call.

    Not a usage limit: never blocks the model; the caller retries with a short growing wait
    and jitter, then falls back to the backup for this call only."""

    def __init__(self, message: str, retry_after: float = 1.0):
        super().__init__(message)
        self.message = message
        self.retry_after = max(0.5, float(retry_after))


def _retry_after_seconds(err: dict) -> float:
    raw = err.get("retryAfterMs")
    if raw is not None:
        try:
            seconds = float(raw) / 1000.0
        except (TypeError, ValueError):
            seconds = 1.0
    else:
        until = model_limits.reset_from_error(err)
        seconds = ((until - datetime.now(timezone.utc)).total_seconds()
                   if until is not None else 1.0)
    return max(0.5, min(float(model_limits.SHORT_RATE_LIMIT_MAX_SEC), seconds))


def opencode_config() -> dict:
    """The per-call OpenCode config: the OpenKodo provider block (no key in it) and no tools."""
    return {
        "$schema": "https://opencode.ai/config.json",
        "permission": {"*": "deny"},
        **openkodo.provider_config(),
    }


def call_timeout() -> int:
    raw = os.environ.get("JOBO_OPENCODE_TRIAGE_TIMEOUT_SEC", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else DEFAULT_TIMEOUT_SEC


def _workers() -> int:
    raw = os.environ.get("JOBO_OPENCODE_TRIAGE_WORKERS", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else DEFAULT_WORKERS


# The fit phase runs many calls at once; an opencode process is heavier than a plain HTTP
# call, so only a few run side by side (the rest wait their turn). 2 at once fits OpenKodo's
# concurrency limit (~3 requests in flight for the whole key, shared with other tools);
# JOBO_OPENCODE_TRIAGE_WORKERS overrides it. This counts every module3 model call, including
# the cover-letter fact-check.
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
    # a second time and spend usage.
    return [binary, "run", "--standalone", "--archived", "--title", "jobo triage",
            "--format", "json", "-m", model]


def start_process(cmd: list[str], *, env: dict[str, str], cwd: str) -> subprocess.Popen:
    """Seam for tests: start `opencode run` in its own process group."""
    return subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=cwd, env=env, start_new_session=True, text=True, encoding="utf-8",
        errors="replace", bufsize=1,
    )


def _kill_process(proc) -> None:
    try:
        pid = getattr(proc, "pid", 0) or 0
        if isinstance(pid, int) and pid > 1:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        proc.kill()
    except Exception:  # noqa: BLE001 - best effort cleanup only
        pass


def _pump(stream, q: queue.Queue) -> None:
    try:
        for line in stream:
            q.put(line)
    except Exception:  # noqa: BLE001 - a broken pipe ends the stream
        pass
    finally:
        q.put(_EOF)


def _pump_text(stream, buf: list[str]) -> None:
    try:
        for line in stream:
            buf.append(line)
    except Exception:  # noqa: BLE001
        pass


def _validate(text: str, response_model: type[T]) -> T:
    candidate = extract_json(text)
    try:
        return response_model.model_validate_json(candidate)
    except ValidationError:
        return response_model.model_validate(json.loads(repair_json(candidate)))


def _run_stream(binary: str, model: str, prompt: str, env: dict[str, str],
                cwd: str) -> tuple[str, int, dict | None, str]:
    """(last non-empty text event, exit code, last non-unavailable error dict or None, stderr).

    Raises ModelUnavailable at once on an unavailable error/retry event (killing the process)
    and subprocess.TimeoutExpired when the call runs past JOBO_OPENCODE_TRIAGE_TIMEOUT_SEC.
    """
    timeout = call_timeout()
    cmd = build_command(binary, model)
    proc = start_process(cmd, env=env, cwd=cwd)
    out_q: queue.Queue = queue.Queue()
    err_buf: list[str] = []
    out_thread = threading.Thread(target=_pump, args=(proc.stdout, out_q), daemon=True)
    err_thread = threading.Thread(target=_pump_text, args=(proc.stderr, err_buf), daemon=True)
    out_thread.start()
    err_thread.start()
    try:
        if proc.stdin is not None:
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        deadline = time.monotonic() + timeout
        text, last_error = "", None
        retry_streak = 0
        short_streak = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_process(proc)
                raise subprocess.TimeoutExpired(cmd, timeout)
            try:
                item = out_q.get(timeout=min(0.2, remaining))
            except queue.Empty:
                continue
            if item is _EOF:
                break
            line = str(item).strip()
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
                retry_streak = 0
                short_streak = 0
            elif kind in ("step_start", "step_finish", "tool_use"):
                retry_streak = 0
                short_streak = 0
            elif kind in ("error", "retry"):
                err = event.get("error")
                err = err if isinstance(err, dict) else {"type": "error", "message": str(err)}
                etype = str(err.get("type") or ("error" if kind == "error" else "retry"))
                message = str(err.get("message") or "")
                if model_limits.is_short_rate_limit(err):
                    # A busy key (concurrency_limit / short retry-after): OpenCode's own
                    # retries cover the first few seconds; after a short streak stop and let
                    # the caller wait and retry the same call (never a usage block).
                    if kind == "error":
                        _kill_process(proc)
                        raise RateLimitBusy(message[:300] or etype, _retry_after_seconds(err))
                    short_streak += 1
                    if short_streak >= SHORT_RATE_LIMIT_EVENTS:
                        _kill_process(proc)
                        raise RateLimitBusy(message[:300] or etype, _retry_after_seconds(err))
                    continue
                unavailable = model_limits.is_unavailable_error(etype)
                if kind == "retry" and not unavailable:
                    unavailable = bool(model_limits.is_limit_notice(message)
                                       or model_limits.find_usage_limit(message))
                if kind == "retry":
                    # A long rate-limit 429 is a real limit (OpenCode would wait the long
                    # retry-after); other transient failures get a short streak tolerance.
                    if unavailable and etype == model_limits.RATE_LIMIT_ERROR:
                        _kill_process(proc)
                        raise ModelUnavailable(message[:300] or etype,
                                               model_limits.reset_from_error(err))
                    if unavailable:
                        retry_streak += 1
                        if retry_streak >= 3:
                            _kill_process(proc)
                            raise ModelUnavailable(message[:300] or etype,
                                                   model_limits.reset_from_error(err))
                    else:
                        retry_streak = 0
                elif unavailable:
                    _kill_process(proc)
                    raise ModelUnavailable(message[:300] or etype,
                                           model_limits.reset_from_error(err))
                else:
                    last_error = {"type": etype, "message": message}
        try:
            rc = proc.wait(timeout=max(0.2, min(2.0, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            _kill_process(proc)
            rc = proc.wait()
    finally:
        try:
            if proc.poll() is None:
                _kill_process(proc)
        except Exception:  # noqa: BLE001
            pass
        # Let the stderr reader finish so a usage-limit notice on stderr is never missed
        # (the test seam's generator, like a real pipe, can deliver after stdout ends).
        for thread in (out_thread, err_thread):
            try:
                thread.join(timeout=1.0)
            except Exception:  # noqa: BLE001
                pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass
    return text, int(rc or 0), last_error, "".join(err_buf)


def _one_attempt(binary: str, model: str, prompt: str, response_model: type[T]) -> T:
    from module4 import opencode_driver  # lazy: importing module4 pulls in the whole apply runner

    if model.startswith(f"{openkodo.PROVIDER_ID}/"):
        problem = openkodo.sync_credential()
        if problem:
            raise OpenCodeUnavailable(problem)
    with tempfile.TemporaryDirectory(prefix="jobo-opencode-triage-") as tmp:
        cwd, config_dir = Path(tmp) / "cwd", Path(tmp) / "config"
        cwd.mkdir()
        config_dir.mkdir()
        env = opencode_driver.process_environment(opencode_config(), config_dir)
        with _slot():
            text, rc, error, stderr = _run_stream(binary, model, prompt, env, str(cwd))
    if error is not None and not text:
        raise RuntimeError(f"opencode error ({error['type']}): {str(error.get('message') or '')[:300]}")
    if not text:
        # No events at all (a failed start, or the plain-text error format): a usage-limit
        # notice may sit on stderr as "Error: OpenCode Go 5 hour usage limit reached ...".
        if not error:
            line = model_limits.find_usage_limit(stderr)
            if line:
                raise ModelUnavailable(line, model_limits.parse_reset_text(stderr))
        raise RuntimeError(f"opencode exited {rc} with no answer: {stderr.strip()[:300] or 'no output'}")
    return _validate(text, response_model)


def generate_structured(
    *,
    system_instruction: str,
    user_text: str,
    response_model: type[T],
    model: str,
) -> T:
    """One structured answer from `model` (a full `provider/model#variant` id); up to
    MAX_ATTEMPTS tries on bad output.

    Raises ModelUnavailable (the model cannot answer now: not retried), OpenCodeUnavailable
    (no opencode binary or no usable OpenKodo key; not retried), or RuntimeError after the
    last failed attempt.
    """
    from module4 import opencode_driver  # lazy, see _one_attempt

    binary = opencode_driver.opencode_binary()
    if not binary:
        raise OpenCodeUnavailable("the opencode binary was not found (set JOBO_OPENCODE_BIN or install it)")
    prompt = build_prompt(system_instruction, user_text, response_model.model_json_schema())
    last_err: Exception | str | None = None
    invalid_attempts = 0
    rate_tries = 0
    while True:
        try:
            return _one_attempt(binary, model, prompt, response_model)
        except RateLimitBusy as e:
            if rate_tries >= MAX_RATE_LIMIT_RETRIES:
                raise
            wait = min(RATE_LIMIT_WAIT_MAX_SEC,
                       max(RATE_LIMIT_WAIT_BASE_SEC * (2 ** rate_tries), e.retry_after))
            wait += random.uniform(0.0, 1.0)
            rate_tries += 1
            logger.warning("%s busy (short rate limit: %s); waiting %.1fs then retrying the same model (%s/%s).",
                           model, e.message, wait, rate_tries, MAX_RATE_LIMIT_RETRIES)
            time.sleep(wait)
            continue
        except (ModelUnavailable, OpenCodeUnavailable):
            raise
        except subprocess.TimeoutExpired:
            last_err = f"timeout after {call_timeout()}s"
            invalid_attempts += 1
            logger.warning("%s triage call timed out (attempt %s/%s)", model, invalid_attempts, MAX_ATTEMPTS)
        except FileNotFoundError as e:  # the binary vanished between lookup and run
            raise OpenCodeUnavailable(f"could not start opencode: {e}") from e
        except Exception as e:  # noqa: BLE001 - invalid output, empty output, other failures: retry
            last_err = e
            invalid_attempts += 1
            logger.warning("%s triage call failed (attempt %s/%s): %s", model, invalid_attempts, MAX_ATTEMPTS, e)
        if invalid_attempts >= MAX_ATTEMPTS:
            break
        time.sleep(2 * invalid_attempts)
    raise RuntimeError(f"{model} structured call failed after {invalid_attempts} attempts: {last_err}")
