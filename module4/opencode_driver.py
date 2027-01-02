"""Run one application attempt by driving OpenCode with jobo's own tool server.

The apply stage's only runner (the Hermes runner was removed after commit df19a5c;
recover it from git history). Returns an agent_driver.ApplyOutcome.

How a job runs
  * One `opencode run --standalone` process per job, in its own process group,
    from an empty working directory. --standalone matters: without it opencode
    attaches to a shared background service and the per-job config and
    environment below land in the wrong process.
  * The config goes in OPENCODE_CONFIG_CONTENT: one local MCP server
    (module4/tool_server.py, started by opencode with the job's CDP port, job id,
    resume path and result path in its `environment`), `codemode: false` so tools
    are called directly (images reach the model), an explicit 10-minute MCP
    `timeout`, and the permission `{"*": "deny", "jobo_*": "allow"}`, which leaves
    the model nothing but our tools (denying only bash/edit/... still leaves
    `question`, `skill`, `execute`).
  * The user's own opencode setup is kept out: OPENCODE_CONFIG_DIR=<empty dir>,
    OPENCODE_DISABLE_CLAUDE_CODE=1, OPENCODE_DISABLE_PROJECT_CONFIG=1.
  * The verdict comes from the `finish` tool (a result file), never from prose.
    The `--format json` event stream is only read for accounting: `step_finish`
    events count model steps against the job's budget (agent_driver's constants,
    plus the extras the tool server grants), a wall-clock deadline covers the rest,
    and either one kills the whole process group.
  * Job-site passwords: opencode (and so the model's process) never gets vault
    access. Its environment is ours minus STRIPPED_ENV (BW_SESSION and friends, other
    secret-bearing variables). The tool server gets the Bitwarden session through a
    0600 file (JOBO_BW_SESSION_FILE in its MCP `environment`, a path, never the key),
    written in a private dir under the job's work dir and deleted with it. A
    `bitwarden_blocker` in the tool server's state turns the outcome into the
    needs-an-account-password park (see outcome_from_report).

Models (no usage thresholds anywhere: a model is used until it says it is unavailable)
  JOBO_APPLY_MODEL           default openkodo/deepseek-v4.1-flash-1214, thinking #high
  JOBO_APPLY_FALLBACK_MODEL  default opencode-go/deepseek-v4.1-flash
  An unavailable model answer (error types provider.quota, provider.go-limit,
  provider.free-limit, provider.auth, provider.rate-limit, provider.internal,
  provider.transport; or a missing OpenKodo key) is the model account/credentials being
  unavailable, not the job's fault: the job is not charged. The base model id (no thinking
  variant) is blocked until the reset time the error names, else for JOBO_MODEL_BLOCK_SEC
  (policy/model_limits.py, shared with triage); later jobs start on the other model and come
  back to the primary by themselves once the block passed. The job that hit it is re-run at
  once on the other model (either direction), with a fresh budget, ONLY if the run that was
  cut off did nothing that could have sent the application: no click, no key press, no
  slider or upload, no key or mouse press sent by set_field's widget driver (the tool server
  counts these in its `actions`). Typing alone does not count. A job that did act is never
  replayed; it is parked as `may_have_been_sent:` (module4/sent_park.py) for a human to
  check, uncharged. When both models are blocked the runner stops starting jobs and leaves
  them queued.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from module4 import agent_driver, bitwarden, captcha_walls, submission_audit
from policy import model_limits, openkodo
from policy.model_limits import (  # noqa: F401 - the shared model settings and block file
    BLOCKED_FILE, DEFAULT_BLOCK_SEC, DEFAULT_FALLBACK_MODEL, DEFAULT_MODEL, MAX_BLOCK_SEC,
    QUOTA_ERROR, RATE_LIMIT_ERROR, block_model, block_seconds, blocked_until, choose_model,
    fallback_model, primary_model, state_dir,
)

logger = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parents[1]
TOOL_SERVER = REPO / "module4" / "tool_server.py"
MCP_TIMEOUT_MS = 600_000
# After the verdict file appears the process should exit on its own; this much
# longer, then the group is killed so no run lingers on a final chat message.
FINISH_GRACE_SEC = 20
SERVER_TERM_GRACE_SEC = 2
KILL_GRACE_SEC = 3
# Short 429 (concurrency_limit / retry-after <= 60 s): OpenCode's own retries cover the first
# few seconds; after this many retry events stop the run and retry the same model with a
# short growing wait + jitter, this many times, before trying the backup for this job.
# 10 tries with a 60 s cap spans roughly 6 minutes of a busy key, and a retry-after up to
# 60 s is always waited out.
SHORT_RATE_LIMIT_EVENTS = 3
MAX_RATE_BUSY_RETRIES = 10
RATE_BUSY_WAIT_BASE_SEC = 2.0
RATE_BUSY_WAIT_MAX_SEC = 60.0


HERMES_LAST_COMMIT = "df19a5c"
RUNNER_REMOVED_NOTE = (
    f"The Hermes apply runner was removed after commit {HERMES_LAST_COMMIT} (recover it from git "
    f"history); OpenCode is the only apply runner. Unset JOBO_APPLY_RUNNER, or set it to opencode"
)
CLI_TIMEOUT_SEC = 15

# What the opencode process must never inherit. The model's process gets no vault access,
# no secret of jobo's own and not the OpenKodo API key (it is stored in OpenCode's own
# credential store instead); other model-provider credentials (ANTHROPIC_*, OPENAI_*,
# OPENCODE_* ...) are NOT here: opencode needs them. Names listed here plus any JOBO_*
# variable whose name says PASSWORD / SECRET / TOKEN (SECRET_JOBO_ENV_RE) are dropped by
# process_environment.
KEY_ERROR = "openkodo.key"  # a report error type: the OpenKodo key/store is not usable
STRIPPED_ENV = frozenset(bitwarden.SECRET_ENV_NAMES) | {
    bitwarden.SESSION_FILE_ENV,
    "JOBO_ACCOUNT_PASSWORD",       # retired, but a leftover export must not reach the model
    "JOBO_LINKEDIN_PASSWORD",
    "JOBO_REVIEW_WEBHOOK_SECRET",
    "OPENKODO_API_KEY",            # reaches OpenCode only via its own sign-in store
}
SECRET_JOBO_ENV_RE = re.compile(r"^JOBO_.*(PASSWORD|SECRET|TOKEN)", re.I)
# Non-secret Bitwarden settings the tool server needs (it does the vault work). Every other *_ENV
# name in module4/bitwarden.py must be here: the tool server builds its Client from this environment,
# so a setting left out silently falls back to the default (JOBO_BW_FOLDER once did).
# The session file path is the exception: it is set per job (bw_session_file) and never copied from ours.
BW_TOOL_SETTINGS = (bitwarden.BIN_ENV, bitwarden.STANDARD_ITEM_ENV, bitwarden.LOCK_FILE_ENV,
                    bitwarden.TIMEOUT_ENV, bitwarden.FOLDER_ENV, bitwarden.SCOPE_ENV)
PRIVATE_DIR = "private"


def runner_setting_error() -> str | None:
    """A message when JOBO_APPLY_RUNNER names anything but OpenCode (unset or blank is fine)."""
    raw = os.environ.get("JOBO_APPLY_RUNNER", "").strip()
    if raw and raw.lower() != "opencode":
        return f"JOBO_APPLY_RUNNER={raw!r} is not supported. {RUNNER_REMOVED_NOTE}."
    return None


def opencode_binary() -> str | None:
    explicit = os.environ.get("JOBO_OPENCODE_BIN", "").strip()
    if explicit:
        return explicit if Path(explicit).exists() else None
    found = shutil.which("opencode")
    if found:
        return found
    home = Path.home() / ".opencode" / "bin" / "opencode"
    return str(home) if home.exists() else None


def cli_environment() -> dict[str, str]:
    """Environment for a short `opencode auth list` / `opencode models` query: jobo's secrets
    (including the OpenKodo key) stay out, and the config carries the OpenKodo provider block
    (no key in it) so the custom provider and its stored credential are listed."""
    env = dict(os.environ)
    for name in list(env):
        if name in STRIPPED_ENV or SECRET_JOBO_ENV_RE.match(name):
            env.pop(name, None)
    env.pop("OPENCODE_CONFIG", None)
    env.update({
        "NO_COLOR": "1",
        "OPENCODE_CONFIG_CONTENT": json.dumps(openkodo.cli_config()),
    })
    return env


def _cli(binary: str, *args: str) -> tuple[int, str]:
    """(exit code, stdout) of a short opencode CLI query; (-1, reason) when it cannot run."""
    try:
        proc = subprocess.run([binary, *args], capture_output=True, text=True, timeout=CLI_TIMEOUT_SEC,
                              stdin=subprocess.DEVNULL, env=cli_environment())
    except (OSError, subprocess.SubprocessError) as e:
        return -1, f"{type(e).__name__}: {e}"
    return proc.returncode, proc.stdout or ""


def _provider_ids(listing_json: str) -> set[str] | None:
    """Provider ids that hold a credential in `opencode auth list --format json`, or None
    when the output is not the shape this reads (never a reason to stop a working install)."""
    try:
        data = json.loads(listing_json)
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    out = set()
    for entry in data:
        if isinstance(entry, dict) and entry.get("id") and entry.get("connections"):
            out.add(str(entry["id"]).lower())
    return out


def _provider_has_auth(provider: str, have: set[str]) -> bool:
    # opencode-go is served under the `opencode` login
    p = provider.lower()
    return any(p == h or p.startswith(h + "-") for h in have)


def auth_problem(binary: str, model: str | None = None) -> str | None:
    """Why `model` (default: the primary) cannot be used: no sign-in for its provider, or no
    usable OpenKodo key (which jobo stores in OpenCode's sign-in store before asking)."""
    model = model or primary_model()
    provider = model.split("/", 1)[0]
    if provider.lower() == openkodo.PROVIDER_ID:
        problem = openkodo.sync_credential()
        if problem:
            return f"OpenKodo is not usable: {problem}"
    code, out = _cli(binary, "--standalone", "auth", "list", "--format", "json")
    if code != 0:
        return f"`opencode auth list` failed (exit {code}: {out.strip()[:120]}); is opencode installed correctly?"
    have = _provider_ids(out)
    if have is None:
        logger.warning("`opencode auth list --format json` printed something unexpected; not checking sign-in.")
        return None
    if not _provider_has_auth(provider, have):
        return (f"opencode is not signed in for provider {provider!r} (model {model}); run `opencode auth login`"
                f" (signed in: {', '.join(sorted(have)) or 'nothing'})")
    return None


def model_problem(binary: str, model: str | None = None, setting: str = "JOBO_APPLY_MODEL") -> str | None:
    """`model` (default: the primary) is not one `opencode models` lists; `setting` names the
    environment variable the message tells the user to fix. Thinking variants (`#high`) are
    not part of the listed id and are stripped before the lookup."""
    model = model or primary_model()
    base = model_limits.block_key(model)
    code, out = _cli(binary, "--standalone", "models")
    if code != 0:
        return f"`opencode models` failed (exit {code}: {out.strip()[:120]})"
    listed = {line.strip() for line in out.splitlines() if line.strip()}
    if listed and base not in listed:
        return f"model {base!r} is not offered by this opencode (see `opencode models`); fix {setting}"
    return None


def _resolve(fn, *args) -> tuple[str | None, str]:
    """(resolved model, problem): a model setting with an unknown thinking level is a problem
    message, not an exception, for preflight and doctor."""
    try:
        return fn(*args), ""
    except ValueError as e:
        return None, str(e)


def preflight_problem() -> str | None:
    """Why the apply stage cannot start, or None. First problem wins; nothing here costs a model call.

    The primary model is OpenKodo (stored key + provider sign-in + model listing); when it
    cannot be used and the fallback is usable, the stage still starts (on the fallback) with
    a warning, as it does when the primary is blocked."""
    problem = runner_setting_error()
    if problem:
        return problem
    binary = opencode_binary()
    if not binary:
        return ("the opencode binary was not found (install OpenCode from https://opencode.ai and sign in with "
                "`opencode auth login`, or set JOBO_OPENCODE_BIN)")
    primary, err = _resolve(primary_model)
    if err:
        return err
    fallback, err = _resolve(fallback_model)
    if err:
        return err
    primary_problem = auth_problem(binary, primary) or model_problem(binary, primary)
    fallback_problem = None
    if model_limits.block_key(fallback) != model_limits.block_key(primary):
        fallback_problem = auth_problem(binary, fallback) or model_problem(binary, fallback,
                                                                            "JOBO_APPLY_FALLBACK_MODEL")
    if primary_problem:
        if fallback_problem or model_limits.block_key(fallback) == model_limits.block_key(primary):
            return primary_problem
        end = model_limits.block_model(primary, primary_problem)
        logger.warning("Primary model %s is not usable: %s; blocked until %s and the apply stage starts "
                       "on the fallback %s.", primary, primary_problem,
                       end.astimezone().strftime("%a %H:%M"), fallback)
        return None
    if fallback_problem:
        until = blocked_until(primary)
        if until:  # nothing left to run a job on
            return (f"{primary} is out of usage until {until.astimezone():%H:%M} "
                    f"and the fallback cannot be used: {fallback_problem}")
        logger.warning("Fallback model %s is not usable: %s", fallback, fallback_problem)
    return None


def event_log_dir() -> Path:
    raw = os.environ.get("JOBO_OPENCODE_EVENT_DIR", "").strip()
    return Path(raw) if raw else REPO / "data" / "logs" / "opencode"


# --- switching models on a usage limit ---------------------------------------------


def model_to_switch_to(*, model: str, limit_hit: bool, actions: int) -> str | None:
    """After a usage limit: the model to run the same job on again now, or None.

    Only when the tool server counted no action at all (clicks, key presses, slider,
    upload, keys sent by set_field: anything that could have sent the application), and
    only to a model that is not itself blocked."""
    if not limit_hit or actions:
        return None
    return model_limits.other_model(model)


# --- the per-job opencode config --------------------------------------------------


def tool_server_command(state_path: Path | str) -> list[str]:
    """How opencode starts the tool server. The extra argument is ignored by the server; it
    puts this job's own state-file path on the process's command line, which is what
    kill_tool_server checks before it kills anything."""
    return [sys.executable, str(TOOL_SERVER), "--job-state", str(state_path)]


def build_config(*, tool_env: dict[str, str], command: list[str] | None = None) -> dict:
    """The OPENCODE_CONFIG_CONTENT document. Nothing secret goes in it (the OpenKodo provider
    block carries no key; the key lives in OpenCode's own sign-in store)."""
    return {
        "$schema": "https://opencode.ai/config.json",
        **openkodo.provider_config(),
        "mcp": {"jobo": {
            "type": "local",
            "command": command or tool_server_command(tool_env.get("JOBO_TOOL_STATE", "")),
            "enabled": True,
            "codemode": False,
            "timeout": MCP_TIMEOUT_MS,
            "environment": dict(tool_env),
        }},
        "permission": {"*": "deny", "jobo_*": "allow"},
    }


def tool_environment(*, cdp_url: str, job_id: int, resume_path: str, cover_path: str | None,
                     result_path: Path, state_path: Path, log_path: Path, guard_file: str,
                     source_url: str, company: str, stop_path: Path | None = None,
                     bw_session_file: str = "") -> dict[str, str]:
    env = {
        "JOBO_TOOL_CDP_URL": cdp_url, "JOBO_TOOL_JOB_ID": str(int(job_id)),
        "JOBO_TOOL_RESUME": resume_path or "", "JOBO_TOOL_RESULT": str(result_path),
        "JOBO_TOOL_STATE": str(state_path), "JOBO_TOOL_LOG": str(log_path),
        "JOBO_TOOL_SOURCE_URL": source_url or "", "JOBO_TOOL_COMPANY": company or "",
        "JOBO_RESUME_GUARD_FILE": guard_file,
    }
    if cover_path:
        env["JOBO_TOOL_COVER"] = cover_path
    if stop_path:
        env["JOBO_TOOL_STOP"] = str(stop_path)
    # Settings the tool server must see exactly as the driver does.
    for name in ("JOBO_PERSONAL_DIR", "JOBO_QUIET_BROWSER", "JOBO_MAIL_TOOLS", "JOBO_UPLOAD_COPY_DIR", "JOBO_TOOL_MAX_CALLS",
                 "JOBO_PASSKEY_CMD",
                 *BW_TOOL_SETTINGS):
        if os.environ.get(name, "").strip():
            env[name] = os.environ[name].strip()
    # Vault access: the PATH of a 0600 session file, never the key itself (this dict is
    # written into OPENCODE_CONFIG_CONTENT).
    if bw_session_file:
        env[bitwarden.SESSION_FILE_ENV] = str(bw_session_file)
    return env


def bw_session_file_for_job(work_dir: Path) -> str:
    """The session file the tool server reads, or "" (no session, or an unsafe session file:
    the tool server then reports Bitwarden as unavailable and the job goes on the needs-you
    list). A BW_SESSION key is written to a 0600 file in a private 0700 dir under the job's
    work dir, which run_once and _run_job delete."""
    private = Path(work_dir) / PRIVATE_DIR
    try:
        private.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(private, 0o700)
        return bitwarden.child_session_file(private, dict(os.environ))
    except bitwarden.BitwardenUnavailable as e:
        logger.warning("Bitwarden session not handed to the tool server: %s", e.reason)
    except OSError as e:
        logger.warning("Bitwarden session not handed to the tool server: could not write the "
                       "private session file (%s)", type(e).__name__)
    return ""


WORK_DIR_PREFIX = "jobo-opencode-"
# A job runs at most ~30 minutes plus grants (agent_driver.AGENT_TIMEOUT_*), so a work dir
# untouched for an hour belongs to a run that was killed.
STALE_PRIVATE_SEC = 3600


def clean_stale_private_dirs(root: Path | str | None = None, *, max_age_sec: int = STALE_PRIVATE_SEC,
                             now: float | None = None) -> int:
    """Delete the `private` dir (the session key file) of work dirs that a killed run left behind.

    Looks only at `<root>/jobo-opencode-*` (default root: the temp dir), real directories we own
    (never a symlink), whose own mtime AND private dir's mtime are older than `max_age_sec`
    (a live job wrote its session file at its start, which is well inside the hour).
    The rest of the work dir is left alone. A symlink named `private` is removed as a link,
    never followed. Returns how many private dirs were removed; never raises."""
    removed = 0
    try:
        root = Path(root) if root else Path(tempfile.gettempdir())
        cutoff = (time.time() if now is None else now) - max_age_sec
        uid = os.getuid() if hasattr(os, "getuid") else None
        with os.scandir(root) as it:
            entries = [e for e in it if e.name.startswith(WORK_DIR_PREFIX)]
    except OSError:
        return 0
    for entry in entries:
        try:
            st = entry.stat(follow_symlinks=False)
            if not stat.S_ISDIR(st.st_mode) or (uid is not None and st.st_uid != uid) or st.st_mtime > cutoff:
                continue
            private = os.path.join(entry.path, PRIVATE_DIR)
            pst = os.lstat(private)
            if pst.st_mtime > cutoff:
                continue
            if stat.S_ISLNK(pst.st_mode):
                os.unlink(private)  # the link itself; its target is not ours
            elif stat.S_ISDIR(pst.st_mode):
                shutil.rmtree(private, ignore_errors=True)  # rmtree never follows a symlink inside
            else:
                continue
            removed += 1
        except OSError:
            continue
    if removed:
        logger.info("Removed %d stale private session dir(s) left by killed runs.", removed)
    return removed


def _drop_session_file(work_dir: Path, session_file: str) -> None:
    """Delete the session file this driver wrote (never a user's own session file)."""
    if not session_file:
        return
    private = Path(work_dir) / PRIVATE_DIR
    try:
        if Path(session_file).parent == private:
            Path(session_file).unlink(missing_ok=True)
    except OSError:
        pass


def process_environment(config: dict, config_dir: Path) -> dict[str, str]:
    """The opencode process's environment: ours minus every vault/secret variable
    (STRIPPED_ENV, SECRET_JOBO_ENV_RE; the key reaches only the tool server, as a file),
    plus per-job config and isolation."""
    env = bitwarden.child_environment(dict(os.environ))
    for name in list(env):
        if name in STRIPPED_ENV or SECRET_JOBO_ENV_RE.match(name):
            env.pop(name, None)
    for stale in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_CONTENT"):
        env.pop(stale, None)
    env.update({
        "OPENCODE_CONFIG_CONTENT": json.dumps(config),
        "OPENCODE_CONFIG_DIR": str(config_dir),
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
    })
    return env


def build_command(binary: str, model: str, prompt: str) -> list[str]:
    return [binary, "run", "--standalone", "--auto", "--archived", "--format", "json", "-m", model, prompt]


# --- one opencode process ----------------------------------------------------------

_EOF = object()


class OpenCodeProcess:
    """`opencode run` in its own process group, stdout lines on a queue."""

    def __init__(self, cmd: list[str], env: dict[str, str], cwd: Path, stderr_path: Path):
        self._err = open(stderr_path, "wb")
        self.proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=self._err,
                                     start_new_session=True, text=True, bufsize=1,
                                     encoding="utf-8", errors="replace")
        self.pid = self.proc.pid
        self._q: queue.Queue = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        try:
            for line in self.proc.stdout:  # type: ignore[union-attr]
                self._q.put(line)
        finally:
            self._q.put(_EOF)

    def next_line(self, timeout: float):
        """A stdout line, _EOF once the stream ended, or None if nothing came in time."""
        try:
            return self._q.get(timeout=max(0.0, timeout))
        except queue.Empty:
            return None

    def kill_group(self) -> None:
        """Kill `opencode run` and whatever shares its process group. That is NOT the whole
        tree: opencode starts `opencode serve --stdio` in a session of its own, and that
        starts the MCP tool server in another, so none of them is in this group. The tool
        server is stopped separately (kill_tool_server) and by the stop file."""
        try:
            os.killpg(self.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            self.proc.wait(timeout=KILL_GRACE_SEC)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def close(self) -> None:
        try:
            self.proc.wait(timeout=KILL_GRACE_SEC)
        except subprocess.TimeoutExpired:
            self.kill_group()
        self._err.close()


def _ps_command(pid: int) -> tuple[int, str]:
    """(parent pid, full command line) of a process, or (0, "") when it is gone."""
    try:
        out = subprocess.run(["ps", "-ww", "-o", "ppid=,command=", "-p", str(int(pid))], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0, ""
    ppid, _, command = out.partition(" ")
    return (int(ppid), command.strip()) if ppid.isdigit() else (0, "")


def kill_tool_server(pid: int | None, marker: str | Path = "") -> bool:
    """Stop the job's tool server (and the `opencode serve --stdio` that started it).

    The pid comes from the state file, and pids get recycled: a process is touched only
    if its full command line names jobo's tool_server.py AND this job's own state-file
    path (`marker`, put there by tool_server_command). Without a marker nothing is killed."""
    if not pid or int(pid) <= 1 or not str(marker):
        return False
    ppid, command = _ps_command(int(pid))
    if "tool_server.py" not in command or str(marker) not in command:
        return False
    targets = [int(pid)]
    parent_cmd = _ps_command(ppid)[1] if ppid > 1 else ""
    if "opencode" in parent_cmd and "serve" in parent_cmd:
        targets.append(ppid)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        alive = []
        for t in targets:
            try:
                os.kill(t, sig)
                alive.append(t)
            except (ProcessLookupError, PermissionError):
                pass
        if not alive:
            break
        deadline = time.monotonic() + SERVER_TERM_GRACE_SEC
        while time.monotonic() < deadline and any(_pid_alive(t) for t in alive):
            time.sleep(0.05)
        targets = [t for t in alive if _pid_alive(t)]
        if not targets:
            break
    return True


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie answers kill(0) until its parent reaps it
    return bool(_ps_command(pid)[1]) and "<defunct>" not in _ps_command(pid)[1]


def spawn(cmd: list[str], env: dict[str, str], cwd: Path, stderr_path: Path) -> OpenCodeProcess:
    """Seam for tests: they replace this with an object that replays an event stream."""
    return OpenCodeProcess(cmd, env, cwd, stderr_path)


# --- reading the event stream -------------------------------------------------------


@dataclass
class RunReport:
    """What one opencode run did, from its event stream and the tool server's files."""

    model: str
    steps: int = 0
    tool_calls: int = 0
    last_text: str = ""
    error_type: str = ""
    error_message: str = ""
    limit_reason: str = ""  # the provider's words when the run ended on a usage limit
    limit_until: datetime | None = None  # ... and when the limit resets, if it said
    rate_limit_retries: int = 0
    retry_streak: int = 0  # consecutive unavailable retry events with no progress between
    short_retry_streak: int = 0  # consecutive short-429 retry events with no progress between
    rate_busy: bool = False  # short 429 (concurrency_limit / short retry-after): wait and retry
    rate_busy_reason: str = ""
    rate_busy_retry_after: float = 1.0
    ended: str = ""  # finished | eof | deadline | step_budget | rate_busy
    result: dict | None = None
    state: dict = field(default_factory=dict)
    events_path: str = ""
    stderr_tail: str = ""

    @property
    def limit_hit(self) -> bool:
        return bool(self.limit_reason)

    @property
    def actions(self) -> int:
        """How many things the tool server did that could have sent the application."""
        return int((self.state or {}).get("action_total") or 0)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return submission_audit.safe_obj(data) if isinstance(data, dict) else None


def apply_event(report: RunReport, event: dict) -> None:
    """Fold one `--format json` event into the report."""
    kind = event.get("type")
    if kind == "step_finish":
        report.steps += 1
    elif kind == "tool_use":
        report.tool_calls += 1
    elif kind == "text":
        text = str(((event.get("part") or {}).get("text")) or "")
        if text.strip():
            report.last_text = text.strip()
    elif kind == "error":
        err = event.get("error") or {}
        report.error_type = str(err.get("type") or "error")
        report.error_message = str(err.get("message") or "")[:300]
        if model_limits.is_short_rate_limit(err):
            report.rate_busy = True
            report.rate_busy_reason = report.error_message or report.error_type
            report.rate_busy_retry_after = _retry_after_seconds(err)
        elif model_limits.is_unavailable_error(report.error_type) \
                or model_limits.find_usage_limit(report.error_message):
            _note_limit(report, err, report.error_message or report.error_type)
    elif kind == "retry":
        err = event.get("error") or {}
        message = str(err.get("message") or "")[:300]
        etype = str(err.get("type") or "error")
        if model_limits.is_short_rate_limit(err):
            # A busy key: OpenCode's own retries cover the first seconds; after a short
            # streak stop and let the caller wait/retry the same model (never a usage block).
            report.error_type = etype
            report.error_message = message
            report.rate_busy_reason = message or etype
            report.rate_busy_retry_after = _retry_after_seconds(err)
            report.short_retry_streak += 1
            if report.short_retry_streak >= SHORT_RATE_LIMIT_EVENTS:
                report.rate_busy = True
            return
        if model_limits.is_unavailable_error(etype) or model_limits.is_limit_notice(message) \
                or model_limits.find_usage_limit(message):
            report.error_type = etype
            report.error_message = message
            if etype == RATE_LIMIT_ERROR:
                report.rate_limit_retries += 1
                # A long rate-limit 429 (retry-after > 60 s or an out-of-usage wording) is a
                # real limit: stop at once (OpenCode would otherwise wait the long retry-after).
                _note_limit(report, err, message or etype)
            else:
                # OpenCode retries transient failures itself. One or two retry events are not an
                # outage: wait for a short streak (or an `error` event) before stopping the run.
                report.retry_streak += 1
                if report.retry_streak >= RETRY_LIMIT_AFTER:
                    _note_limit(report, err, message or etype)
    else:
        report.retry_streak = 0
        report.short_retry_streak = 0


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


def _note_limit(report: RunReport, error: dict, reason: str) -> None:
    report.limit_reason = submission_audit.safe_text(reason)[:300]
    report.limit_until = model_limits.reset_from_error(error)


def _note_silent_limit(report: RunReport) -> None:
    """A run that ended with no verdict and no `error` event may still be a limit: the
    provider's notice as the whole answer, or on stderr with no step run. Without this the
    model is not blocked and every later job starts on it again."""
    if report.result or report.error_type or report.ended != "eof":
        return
    notice = ""
    if model_limits.is_limit_notice(report.last_text):
        notice = report.last_text
    elif not report.steps and not report.tool_calls:
        lines = [l for l in report.stderr_tail.splitlines() if model_limits.is_limit_notice(l)]
        notice = lines[-1] if lines else ""
    if notice:
        report.limit_reason = submission_audit.safe_text(" ".join(notice.split()))[:300]
        report.limit_until = model_limits.parse_reset_text(notice)


def attempt_timeout(*, is_retry: bool, budget_boost: bool) -> int:
    """Seconds one application attempt may run: first try, retry, or escalated (budget-starved retry)."""
    if budget_boost:
        return agent_driver.AGENT_TIMEOUT_ESCALATED_SEC
    if is_retry:
        return agent_driver.AGENT_TIMEOUT_RETRY_SEC
    return agent_driver.AGENT_TIMEOUT_FIRST_SEC


def long_form_lift(*, is_retry: bool, budget_boost: bool, timeout_sec: int) -> tuple[int, int]:
    """(steps, seconds) a retry is lifted by when a long form shows up: up to the first-try budget."""
    if not is_retry or budget_boost or os.environ.get("JOBO_APPLY_MAX_TURNS", "").strip():
        return (0, 0)
    base = agent_driver.step_budget(is_retry=is_retry, budget_boost=budget_boost)
    return (max(0, agent_driver.AGENT_STEPS_FIRST - base),
            max(0, agent_driver.AGENT_TIMEOUT_FIRST_SEC - timeout_sec))


def allowance(state: dict, lift: tuple[int, int] = (0, 0)) -> tuple[int, int]:
    """(extra steps, extra seconds) on top of the base budget: what the tool server grants
    (account setup, a long form) plus the retry lift once it reported a long form."""
    steps, secs = int(state.get("extra_steps") or 0), int(state.get("extra_sec") or 0)
    if state.get("long_form_extra"):
        steps, secs = steps + lift[0], secs + lift[1]
    return steps, secs


def run_once(*, model: str, prompt: str, cdp_url: str, job_id: int, resume_path: str,
             cover_path: str | None, guard_file: str, source_url: str, company: str,
             work_dir: Path, step_limit: int, deadline: float, tag: str,
             long_form_lift: tuple[int, int] = (0, 0)) -> RunReport:
    """One opencode run until it finishes, errors, runs out of steps or time.

    `long_form_lift` (steps, seconds) is added once the tool server reports a long form (its
    `long_form_extra` state flag), on top of the extra it grants itself: a retry is lifted to
    the first-try budget before the long-form allowance (Liberty 3048 ran out at 50/50 on its
    retry, GHO-107)."""
    report = RunReport(model=model)
    binary = opencode_binary()
    if not binary:
        report.ended = "eof"
        report.error_type = "opencode.missing"
        report.error_message = "the opencode binary was not found (set JOBO_OPENCODE_BIN or install it)"
        return report
    if model.startswith(f"{openkodo.PROVIDER_ID}/"):
        problem = openkodo.sync_credential()
        if problem:
            # No OpenKodo key/credential store: the model is unavailable before any process
            # starts. The caller blocks it, uncharged, and switches to the backup.
            report.ended = "eof"
            report.error_type = KEY_ERROR
            report.error_message = submission_audit.safe_text(problem)[:300]
            report.limit_reason = report.error_message
            return report
    work_dir.mkdir(parents=True, exist_ok=True)
    cwd, config_dir = work_dir / "cwd", work_dir / "config"
    cwd.mkdir(exist_ok=True)
    config_dir.mkdir(exist_ok=True)
    result_path, state_path = work_dir / f"{tag}.result.json", work_dir / f"{tag}.state.json"
    stop_path = work_dir / f"{tag}.stop"
    for stale in (result_path, state_path, stop_path):
        stale.unlink(missing_ok=True)
    bw_session_file = bw_session_file_for_job(work_dir)
    tool_env = tool_environment(
        cdp_url=cdp_url, job_id=job_id, resume_path=resume_path, cover_path=cover_path,
        result_path=result_path, state_path=state_path, log_path=work_dir / f"{tag}.tools.log",
        guard_file=guard_file, source_url=source_url, company=company, stop_path=stop_path,
        bw_session_file=bw_session_file)
    config = build_config(tool_env=tool_env)
    events_dir = event_log_dir()
    events_dir.mkdir(parents=True, exist_ok=True)
    events_path = events_dir / f"job{job_id}_{time.strftime('%Y%m%d_%H%M%S')}_{tag}.events.jsonl"
    report.events_path = str(events_path)
    proc = spawn(build_command(binary, model, prompt), process_environment(config, config_dir), cwd,
                 work_dir / f"{tag}.stderr")
    finish_seen_at: float | None = None
    extra_steps = extra_sec = 0
    try:
        with open(events_path, "w", encoding="utf-8", errors="replace") as log:
            while True:
                now = time.monotonic()
                limit = deadline + extra_sec
                if report.ended == "" and now >= limit:
                    report.ended = "deadline"
                    break
                if finish_seen_at is not None and now - finish_seen_at > FINISH_GRACE_SEC:
                    report.ended = "finished"
                    break
                line = proc.next_line(min(1.0, max(0.05, limit - now)))
                state = _read_json(state_path)
                if state:
                    extra_steps, extra_sec = allowance(state, long_form_lift)
                if finish_seen_at is None and result_path.exists():
                    finish_seen_at = time.monotonic()
                if line is None:
                    continue
                if line is _EOF:
                    report.ended = "finished" if finish_seen_at is not None else "eof"
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    log.write(submission_audit.safe_text(submission_audit.scrub_passwords(line.rstrip("\n"))) + "\n")
                    continue
                # The model's own tool arguments land in this file: scrub the parsed values
                # (a password with a quote or backslash no longer matches once JSON-escaped).
                # ensure_ascii: a lone surrogate (valid inside a JSON string) cannot be written as UTF-8.
                log.write(json.dumps(submission_audit.scrub_obj(event)) + "\n")
                if isinstance(event, dict):
                    try:
                        apply_event(report, event)
                    except (AttributeError, TypeError, ValueError):
                        continue  # an event of a shape we do not know: ignore it, keep the run
                    if event.get("type") == "step_finish" and report.steps >= step_limit + extra_steps \
                            and finish_seen_at is None and not result_path.exists():
                        report.ended = "step_budget"
                        break
                    if report.limit_hit and event.get("type") in ("error", "retry"):
                        # opencode exits at once on a usage limit; do not wait for it.
                        report.ended = "eof"
                        break
                    if report.rate_busy and event.get("type") in ("error", "retry"):
                        # Short 429: stop OpenCode's endless own retries; the caller waits and
                        # retries the same model (or parks the job if it had already acted).
                        report.ended = "rate_busy"
                        break
    finally:
        # Stop file first: the tool server refuses every call from now on, even if it
        # outlives the kills below (it is not in opencode run's process group).
        try:
            stop_path.write_text("stop", encoding="utf-8")
        except OSError:
            pass
        if report.ended in ("deadline", "step_budget", "finished", "rate_busy") \
                or finish_seen_at is not None or report.limit_hit:
            proc.kill_group()
        proc.close()
        pid = (_read_json(state_path) or {}).get("pid")
        kill_tool_server(pid if isinstance(pid, int) else None, state_path)
        _drop_session_file(work_dir, bw_session_file)
    report.result = _read_json(result_path)
    report.state = _read_json(state_path) or {}
    try:  # keep the tool server's call log next to the event log (the work dir is deleted)
        shutil.copyfile(work_dir / f"{tag}.tools.log", events_path.with_suffix("").with_suffix(".tools.log"))
    except OSError:
        pass
    try:
        report.stderr_tail = (work_dir / f"{tag}.stderr").read_text(errors="replace")[-300:].strip()
    except OSError:
        pass
    _note_silent_limit(report)
    return report


# --- verdict -----------------------------------------------------------------------


def _action_summary(state: dict) -> str:
    acts = (state or {}).get("actions") or {}
    return ", ".join(f"{k.replace('_', ' ')} x{v}" for k, v in sorted(acts.items()) if v > 0) or "acted"


def _model_note(report: RunReport, switched_from: str = "") -> str:
    note = f" [model: {report.model}"
    if switched_from:
        note += f"; {switched_from} was out of usage, so this job ran on the other model"
    return note + "]"


def verdict_text(result: dict, state: dict) -> str:
    """The tool server's result as the STATUS/DETAIL lines agent_driver.parse_verdict reads,
    so the same rules apply (captcha_wall only on a gate host, email_apply needs a mailto, ...).

    A captcha wall the tool server flagged and still saw on the page at the end beats a
    vaguer 'stuck': the server refused input there, so the verdict must say why."""
    status = str(result.get("status") or "stuck").strip().lower()
    detail = " ".join(str(result.get("detail") or "").split())
    cap = state.get("captcha") or {}
    if cap.get("active") and status in ("stuck", "captcha_failed", "captcha_wall"):
        host, kind = cap.get("host") or "", cap.get("kind") or ""
        if kind in ("hcaptcha", "hcaptcha_site"):
            status = "captcha_wall"
            if not captcha_walls.gate_host_in_text(detail):
                detail = f"hCaptcha challenge at {host or 'this form'}" + (f": {detail}" if detail else "")
        else:
            status = "captcha_failed"
            detail = detail or f"{kind or 'captcha'} wall at {host}; cannot be passed by an agent"
    halt = _halt_reason(state)
    if halt:
        submit_maybe = bool(state.get("submit_maybe"))
        confirmed = bool(state.get("submit_confirmed"))
        if submit_maybe and confirmed:
            if status in ("submitted", "stuck"):
                if status != "submitted":
                    detail = "submission confirmed on the page before the tool limit was hit"
                status = "submitted"
        elif status == "submitted":
            status = "stuck"
            detail = (agent_driver.HALT_MAYBE_SENT_TEMPLATE if submit_maybe
                      else agent_driver.HALT_NOT_SENT_TEMPLATE).format(reason=halt)
        elif status == "stuck" and submit_maybe and not confirmed:
            detail = agent_driver.HALT_MAYBE_SENT_TEMPLATE.format(reason=halt)
    lines = [f"STATUS: {status}", f"DETAIL: {detail}",
             "FIELDS_FILLED_JSON: " + json.dumps(result.get("fields_filled") or {}, ensure_ascii=False)]
    if result.get("mailto"):
        lines.append(f"EMAIL_APPLY: {result['mailto']}")
    return "\n".join(lines)


def _halt_reason(state: dict | None) -> str:
    """The tool server's stop reason when it halted on a limit, else ''."""
    state = state or {}
    if not (state.get("halted") or state.get("halt_reason")):
        return ""
    return " ".join(str(state.get("halt_reason") or "a tool limit").split()) or "a tool limit"


def _budget_detail(base_budget: int, state: dict) -> str:
    extra = int(state.get("extra_steps") or 0)
    # The bracketed number stays the BASE budget: blockers.py keys on it.
    return f"ran out of step budget ({base_budget} model steps) mid-form, before submitting" + (
        f" (plus {extra} granted for account setup / a long form)" if extra else "")


def _bitwarden_blocker(state: dict | None) -> tuple[str, str] | None:
    """(host, reason) from the tool server's `bitwarden_blocker`, as plain one-line text, or None."""
    raw = (state or {}).get("bitwarden_blocker")
    if not isinstance(raw, dict):
        return None

    def clean(value, limit: int) -> str:
        return " ".join(str(value or "").split())[:limit]

    reason = clean(raw.get("reason"), 80) or bitwarden.NO_ANSWER
    return clean(raw.get("host"), 100) or "this site", reason


LINKEDIN_REFUSED_DETAIL = "LinkedIn refused the Easy Apply submission"
RETRY_LIMIT_AFTER = 3  # consecutive OpenCode retry events before a transient error is an outage


def _limit_description(report: RunReport) -> str:
    """Plain words for WHY the model is unavailable, from the last error type."""
    etype = report.error_type
    if etype == KEY_ERROR:
        return "the OpenKodo key or its OpenCode sign-in store is not usable"
    if etype == model_limits.AUTH_ERROR:
        return f"the model provider refused the credentials ({etype})"
    if etype == model_limits.RATE_LIMIT_ERROR:
        return f"the model provider rate limited the request ({etype})"
    if etype == model_limits.INTERNAL_ERROR:
        return f"the model provider failed with an internal error ({etype})"
    if etype == model_limits.TRANSPORT_ERROR:
        return f"the model provider could not be reached ({etype})"
    return "the model provider says the account is out of usage (hit your usage limit)"


def outcome_from_report(report: RunReport, *, base_budget: int, timeout_sec: int,
                        switched_from: str = "") -> agent_driver.ApplyOutcome:
    """Turn a finished run into the ApplyOutcome the runner expects."""
    note = _model_note(report, switched_from)
    if report.result:
        outcome = agent_driver.parse_verdict(verdict_text(report.result, report.state))
        outcome.detail += note
    elif report.ended == "step_budget":
        outcome = agent_driver.ApplyOutcome("stuck", _budget_detail(base_budget, report.state) + note)
    elif report.ended == "deadline" and report.rate_limit_retries:
        outcome = agent_driver.ApplyOutcome(
            "stuck", f"agent produced no verdict; the model provider kept answering {RATE_LIMIT_ERROR} "
                     f"({report.rate_limit_retries} retries) until the time budget ended" + note)
    elif report.ended == "deadline":
        outcome = agent_driver.ApplyOutcome("stuck", f"agent timed out after {timeout_sec}s (no verdict printed)" + note)
    elif report.rate_busy:
        outcome = agent_driver.ApplyOutcome(
            "stuck", "agent produced no verdict; model provider busy (short rate limit) on "
                     f"{report.model}: {report.rate_busy_reason or 'rate limited'}" + note)
    elif report.limit_hit:
        outcome = agent_driver.ApplyOutcome(
            "stuck", "agent produced no verdict; model provider unavailable: "
                     f"{_limit_description(report)} on {report.model}: {report.limit_reason}" + note)
    elif report.error_type:
        outcome = agent_driver.ApplyOutcome(
            "stuck", f"agent produced no verdict; model provider error {report.error_type}: "
                     f"{report.error_message or report.stderr_tail}" + note)
    else:
        tail = " ".join((report.last_text or report.stderr_tail or "").split())[-400:]
        outcome = agent_driver.ApplyOutcome(
            "stuck", (f"agent produced no verdict; last output: {tail}" if tail
                      else "agent produced no output and no verdict") + note)
    # Storable text only: a lone surrogate here would raise in persist/audit and end the stage.
    blocker = _bitwarden_blocker(report.state)
    # The tool server clears `bitwarden_blocker` when a later fill_password succeeds, so a
    # blocker still in the state means the LAST password attempt failed. Even so it only
    # explains a job that did not get anywhere: it may replace a `stuck` verdict (the model's
    # own, or the budget / deadline / error outcomes above, which are all `stuck`). Every other
    # status is a verdict about the page that the blocker does not contradict (submitted,
    # closed, already_applied, blocked_employer, captcha_*, paused_site, email_apply, ...), so
    # it stands: overriding it would re-queue or mis-park a job whose outcome is already known.
    # A run cut off by a usage limit stays "the limit": it is uncharged and the job is retried
    # (or parked); a password attempt inside it says nothing final about the job.
    if blocker and outcome.status == "stuck" and not (report.limit_hit and not report.result):
        # Bitwarden could not supply a password: this job needs the user (needs_you lists
        # "needs an account password" as a sign-in need).
        outcome.detail = f"needs an account password: {blocker[0]} ({blocker[1]})" + note
    # The tool server halted on a per-tool limit: a stop is a stop. Never record "submitted"
    # because the agent said so after it; without a confirmed submission it is not sent, and
    # after any action that could have submitted it may already be out (parked, never retried).
    halt = _halt_reason(report.state)
    state = report.state or {}
    submit_maybe = bool(state.get("submit_maybe"))
    confirmed = bool(state.get("submit_confirmed"))
    refused = " ".join(str(state.get("submit_refused") or "").split())
    if refused and not confirmed and outcome.status in ("submitted", "stuck"):
        # LinkedIn answered that it did not take the application, so it was not sent and the
        # halt that followed is no reason to park it as "may have been sent".
        outcome.status = "stuck"
        outcome.detail = f"{LINKEDIN_REFUSED_DETAIL}: {refused}" + note
        outcome.submit_refused = True
        halt = ""
    if not halt and not report.result and submit_maybe and confirmed and outcome.status == "stuck":
        # The page confirmed the submission before the run ended (budget/deadline), with no
        # tool-limit halt: it WAS sent, never retry it as stuck.
        outcome.status = "submitted"
        outcome.detail = "submission confirmed on the page before the run ended" + note
    if halt:
        if submit_maybe and confirmed:
            # The page confirmed the submission before the limit was hit: it WAS sent.
            # Only submitted/stuck are promoted; a specific verdict (closed, captcha, ...) stands.
            if outcome.status in ("submitted", "stuck"):
                if outcome.status != "submitted":
                    outcome.detail = "submission confirmed on the page before the tool limit was hit" + note
                outcome.status = "submitted"
        else:
            if outcome.status in ("submitted", "stuck"):
                if submit_maybe and not confirmed:
                    outcome.status = "stuck"
                    outcome.detail = agent_driver.HALT_MAYBE_SENT_TEMPLATE.format(reason=halt) + note
                elif not submit_maybe:
                    outcome.status = "stuck"
                    outcome.detail = agent_driver.HALT_NOT_SENT_TEMPLATE.format(reason=halt) + note
            if submit_maybe and not confirmed and outcome.status != "submitted":
                outcome.may_have_been_sent = True
    outcome.detail = submission_audit.safe_text(submission_audit.scrub_passwords(outcome.detail))
    outcome.fields_filled = submission_audit.safe_obj(outcome.fields_filled)
    outcome.email_mailto = submission_audit.safe_text(outcome.email_mailto)
    outcome.model = report.model
    return outcome


def _absorb_resume_evidence(state: dict) -> None:
    """The tool server's resume bookkeeping -> agent_driver._JOB, for _check_resume_rule."""
    r = state.get("resume") or {}
    job = agent_driver._JOB
    job.resume_uploads_ok = int(r.get("uploads_ok") or 0)
    job.easy_apply_seen = bool(r.get("easy_apply_seen"))
    job.easy_apply_verified = bool(r.get("easy_apply_verified"))
    job.upload_no_file_input = int(r.get("upload_no_file_input") or 0)
    job.resume_upload_failed = str(r.get("upload_failed") or "")
    job.resume_seen_on_page = bool(r.get("seen_on_page"))
    job.no_resume_field_at_submit = bool(r.get("no_resume_field_at_submit"))


def run_apply_agent(
    *,
    system_prompt: str,
    user_prompt: str,
    cdp_url: str,
    job_id: int,
    is_retry: bool = False,
    resume_path: str = "",
    cover_path: str | None = None,
    budget_boost: bool = False,
    source_url: str = "",
    company: str = "",
) -> agent_driver.ApplyOutcome:
    """Same contract as agent_driver.run_apply_agent, run by OpenCode and jobo's tools."""
    from module4 import browser_session, upload_names

    resume_path = upload_names.prepare(job_id, resume_path, "resume") or resume_path
    cover_path = upload_names.prepare(job_id, cover_path, "cover") if cover_path else cover_path
    upload_name = Path(resume_path).name if resume_path and Path(resume_path).is_file() else ""
    guard_file = str(upload_names.copies_dir() / str(int(job_id)) / "resume_guard.json") if upload_name else ""
    agent_driver._JOB = agent_driver._JobContext(job_id, upload_name, guard_file)
    agent_driver._JOB._write()
    agent_driver._JOB.clear_page_evidence()
    browser_session.forget_tabs(cdp_url)
    try:
        outcome = _run_job(system_prompt=system_prompt, user_prompt=user_prompt, cdp_url=cdp_url,
                           job_id=job_id, is_retry=is_retry, resume_path=resume_path,
                           cover_path=cover_path, budget_boost=budget_boost, source_url=source_url,
                           company=company, guard_file=guard_file)
        return agent_driver._check_resume_rule(outcome, job_id)
    finally:
        agent_driver._JOB = agent_driver._JobContext()


def _run_job(*, system_prompt, user_prompt, cdp_url, job_id, is_retry, resume_path, cover_path,
             budget_boost, source_url, company, guard_file) -> agent_driver.ApplyOutcome:
    prompt = (f"{system_prompt.strip()}\n\n# Task\n{user_prompt.strip()}\n\n"
              "Begin now. Work autonomously until submitted or blocked, then call finish.")
    timeout_sec = attempt_timeout(is_retry=is_retry, budget_boost=budget_boost)
    base_budget = agent_driver.step_budget(is_retry=is_retry, budget_boost=budget_boost)
    lift = long_form_lift(is_retry=is_retry, budget_boost=budget_boost, timeout_sec=timeout_sec)
    model, switched_from = choose_model(), ""
    if model != primary_model():
        switched_from = primary_model()
        logger.info("[%s] %s is out of usage until %s; this job runs on %s.", job_id, switched_from,
                    blocked_until(), model)
    clean_stale_private_dirs()
    work_root = Path(tempfile.mkdtemp(prefix=f"{WORK_DIR_PREFIX}{int(job_id)}-"))
    try:
        run_no = 0
        rate_tries = 0
        switched = False
        while True:
            run_no += 1
            logger.info("[%s] OpenCode run %d on %s (budget %d steps / %ds).", job_id, run_no, model,
                        base_budget, timeout_sec)
            report = run_once(
                model=model, prompt=prompt, cdp_url=cdp_url, job_id=job_id, resume_path=resume_path,
                cover_path=cover_path, guard_file=guard_file, source_url=source_url, company=company,
                work_dir=work_root, step_limit=base_budget, deadline=time.monotonic() + timeout_sec,
                tag=f"run{run_no}", long_form_lift=lift)
            logger.info("[%s] OpenCode run %d ended: %s (%d steps, %d tool calls, error=%s).", job_id,
                        run_no, report.ended or "?", report.steps, report.tool_calls, report.error_type or "-")
            _absorb_resume_evidence(report.state)
            if report.rate_busy and not report.result:
                if report.actions:
                    # The agent already acted on the page: never re-run (it may have submitted).
                    break
                if rate_tries < MAX_RATE_BUSY_RETRIES:
                    wait = min(RATE_BUSY_WAIT_MAX_SEC,
                               max(RATE_BUSY_WAIT_BASE_SEC * (2 ** rate_tries),
                                   report.rate_busy_retry_after))
                    wait += random.uniform(0.0, 1.0)
                    rate_tries += 1
                    logger.warning("[%s] %s busy (short rate limit: %s); waiting %.1fs then retrying "
                                   "the same model (%d/%d).", job_id, model,
                                   report.rate_busy_reason or "429", wait, rate_tries,
                                   MAX_RATE_BUSY_RETRIES)
                    time.sleep(wait)
                    continue
                # Still busy after several waits: try the backup for this job only, no block.
                other = model_limits.other_model(model)
                if not switched and other and not model_limits.blocked_until(other) \
                        and model_limits.block_key(other) != model_limits.block_key(model):
                    switched_from, model = model, other
                    switched = True
                    rate_tries = 0
                    logger.warning("[%s] Still busy after retries; trying %s for this job "
                                   "(nothing blocked).", job_id, model)
                    continue
                break
            if not report.limit_hit:
                break
            # Out of usage. Never the job's fault.
            until = model_limits.record_limit(model, report.limit_reason, stage="apply",
                                              until=report.limit_until)
            logger.warning("[%s] %s is out of usage; not used again until %s.", job_id, model,
                           until.astimezone().strftime("%a %H:%M"))
            if report.result:
                break
            other = model_to_switch_to(model=model, limit_hit=True, actions=report.actions)
            if not switched and other:
                switched_from, model = model, other
                switched = True
                rate_tries = 0
                logger.warning("[%s] Nothing was done on the page yet; running the job again on %s.",
                               job_id, model)
                continue
            break
        outcome = outcome_from_report(report, base_budget=base_budget, timeout_sec=timeout_sec,
                                      switched_from=switched_from if report.model != switched_from else "")
        if report.rate_busy and not report.result:
            outcome.usage_limit = True  # uncharged; no usage block was written
            if report.actions:
                outcome.may_have_been_sent = True
                outcome.detail = submission_audit.safe_text(
                    f"agent produced no verdict; model provider busy (short rate limit) on "
                    f"{report.model} after the agent had acted on the page "
                    f"({_action_summary(report.state)}), so the job was not re-run "
                    "(it may already have been sent)"
                    + _model_note(report, switched_from if report.model != switched_from else ""))
        elif report.limit_hit and not report.result:
            outcome.usage_limit = True
            if report.actions:
                # The model ran out after the agent had acted on the page: a human decides.
                outcome.may_have_been_sent = True
                outcome.detail = submission_audit.safe_text(
                    f"agent produced no verdict; {_limit_description(report)} on {report.model} after the "
                    f"agent had acted on the page ({_action_summary(report.state)}), so the job was not "
                    "re-run on another model (it may already have been sent)"
                    + _model_note(report, switched_from if report.model != switched_from else ""))
        if outcome.status != "submitted":
            agent_driver._dump_debug_transcript(job_id, json.dumps(
                {"detail": outcome.detail, "events": report.events_path, "stderr": report.stderr_tail,
                 "state": report.state}, indent=2))
        logger.info("Agent verdict: %s (%s)", outcome.status, outcome.detail[:120])
        return outcome
    finally:
        shutil.rmtree(work_root, ignore_errors=True)
