#!/usr/bin/env bash
# The run scripts on macOS and Linux, with `uname` stubbed so both branches are
# checked on either machine. Everything runs in a temp copy with a stub `uv`:
# no real stage, no network, no real lock. Checks that
#   - on macOS the script holds `caffeinate` only while it lives (normal exit,
#     failed stage, TERM and kill -9), and Linux never calls it;
#   - caffeinate never keeps the pipeline's lock, with flock or without;
#   - the macOS PATH additions do not shadow the caller's tools.
set -u
REAL_REPO="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"

TMP=$(mktemp -d)
KILL_LIST="$TMP/pids"
: > "$KILL_LIST"
cleanup() {
  # Only processes this suite started (the stubs record their own pids).
  local p
  while read -r p; do kill -9 "$p" 2>/dev/null; done < "$KILL_LIST"
  rm -rf "$TMP"
}
trap cleanup EXIT
mkdir -p "$TMP/repo/scripts" "$TMP/bin" "$TMP/home"
for f in daily_pipeline.sh collect_sources.sh run_job_batch.sh; do
  cp "$REAL_REPO/scripts/$f" "$TMP/repo/scripts/"
done

cat > "$TMP/bin/uname" <<'EOF'
#!/bin/sh
echo "$FAKE_OS"
EOF
cat > "$TMP/bin/uv" <<'EOF'
#!/bin/bash
# `uv run jobo <command> ...`: record the stage and what the shell gave it.
shift 2
echo "$1" >> "$OUT/stages"
echo "$PATH" > "$OUT/path"
echo "${DISPLAY:-unset} ${XAUTHORITY:-unset}" > "$OUT/display"
echo "$PPID" > "$OUT/shell_pid"
# Is caffeinate holding on while this stage runs? (give its stub a moment to start)
for _ in 1 2 3 4 5 6 7 8 9 10; do [ -s "$OUT/caf.pid" ] && break; [ -n "${NO_WAIT:-}" ] && break; /bin/sleep 0.1; done
[ -s "$OUT/caf.pid" ] && kill -0 "$(cat "$OUT/caf.pid")" 2>/dev/null && echo "$1" >> "$OUT/awake"
if [ "${STUB_HANG:-}" = "$1" ]; then
  echo $$ >> "$KILL_LIST"
  echo $$ > "$OUT/hanging"
  exec /bin/sleep 30
fi
case " ${FAIL_STAGES:-} " in *" $1 "*) exit 1 ;; esac
exit 0
EOF
# Stands in for /usr/bin/caffeinate: like `-w PID`, it lives as long as PID does.
cat > "$TMP/bin/caffeinate" <<'EOF'
#!/bin/bash
echo "$*" >> "$OUT/caf.args"
pid=""
while [ $# -gt 0 ]; do [ "$1" = "-w" ] && pid="$2"; shift; done
echo $$ >> "$KILL_LIST"
{ true >&9; } 2>/dev/null && echo yes > "$OUT/caf.fd9"
echo $$ > "$OUT/caf.pid"
while kill -0 "$pid" 2>/dev/null; do /bin/sleep 0.1; done
echo released >> "$OUT/released"
EOF
# Linux branch only: the pipeline reads the X authority file from `ps`.
cat > "$TMP/bin/ps" <<'EOF'
#!/bin/sh
echo "/usr/bin/Xwayland -auth /run/user/1/.mutter-Xwaylandauth.TEST"
EOF
# A flock that answers FAKE_FLOCK_RC (only on PATH where a case asks for it), so
# the flock branch and a held lock are checked on a machine without flock too.
mkdir -p "$TMP/flockbin"
cat > "$TMP/flockbin/flock" <<'EOF'
#!/bin/sh
exit "${FAKE_FLOCK_RC:-0}"
EOF
chmod +x "$TMP"/bin/* "$TMP"/flockbin/*

fail=0
check() {
  if [ "$1" = "yes" ]; then echo "  PASS  $2"; else echo "  FAIL  $2"; fail=$((fail+1)); fi
}
yes_if() { if "$@"; then echo yes; else echo no; fi; }

OUT="$TMP/out"
# start <os> <script> [env assignments...] : a clean run directory and environment.
in_env() {
  local os="$1" script="$2"; shift 2
  env -i HOME="$TMP/home" PATH="$TMP/bin:/usr/bin:/bin" FAKE_OS="$os" OUT="$OUT" KILL_LIST="$KILL_LIST" \
    JOBO_PIPELINE_LOCK="$TMP/pipeline.lock" JOBO_COLLECT_LOCK="$TMP/collect.lock" "$@" \
    bash "$TMP/repo/scripts/$script"
}
reset() { rm -rf "$OUT" "$TMP/repo/data"; mkdir -p "$OUT"; : > "$OUT/stages"; : > "$OUT/awake"; }
# wait_for <file> : up to 10 s for a non-empty file.
wait_for() { local _i; for _i in $(seq 1 100); do [ -s "$1" ] && return 0; /bin/sleep 0.1; done; return 1; }
released() { wait_for "$OUT/released"; }
alive() { kill -0 "$1" 2>/dev/null; }
stage_count() { wc -l < "$OUT/stages" | tr -d ' '; }

echo "1. macOS, a full run: awake during every stage, released at the end"
reset; in_env Darwin daily_pipeline.sh > "$OUT/log" 2>&1; rc=$?
check "$(yes_if test "$rc" -eq 0 -a "$(stage_count)" = 8)" "exit 0, all 8 stub stages ran (rc=$rc, $(stage_count))"
check "$(yes_if test "$(cat "$OUT/caf.args")" = "-di -w $(cat "$OUT/shell_pid")")" "caffeinate -di -w <the pipeline's pid>"
check "$(yes_if test "$(wc -l < "$OUT/awake" | tr -d ' ')" = 8)" "caffeinate was running during every stage"
check "$(yes_if released)" "released after the run"
check "$(yes_if test ! -e "$TMP/pipeline.lock.d")" "no lock left behind"

echo "2. macOS PATH: Homebrew and TinyTeX are appended, the caller's tools win"
path=$(cat "$OUT/path")
# [[ ]], not `case` inside $( ): bash 3.2 cannot parse that.
before="$TMP/home/.opencode/bin:$TMP/home/.local/bin:$TMP/bin:/usr/bin:/bin"
added="/opt/homebrew/bin:/usr/local/bin:$TMP/home/Library/TinyTeX/bin/universal-darwin"
check "$(yes_if test "$path" = "$before:$added")" "caller's PATH first, then Homebrew, /usr/local/bin and TinyTeX"
check "$(yes_if test "$(cat "$OUT/display")" = "unset unset")" "no X11 variables on macOS"

echo "3. macOS, a stage fails: released"
reset; in_env Darwin daily_pipeline.sh FAIL_STAGES=apply > "$OUT/log" 2>&1; rc=$?
check "$(yes_if test "$rc" -eq 1)" "exit 1 (rc=$rc)"
check "$(yes_if released)" "released"

for sig in TERM KILL; do
  echo "4. macOS, the pipeline is stopped with $sig mid-stage: released"
  reset
  # exec, so $! is the pipeline's own shell and the signal reaches it.
  ( exec env -i HOME="$TMP/home" PATH="$TMP/bin:/usr/bin:/bin" FAKE_OS=Darwin OUT="$OUT" KILL_LIST="$KILL_LIST" \
      JOBO_PIPELINE_LOCK="$TMP/pipeline.lock" STUB_HANG=enrich bash "$TMP/repo/scripts/daily_pipeline.sh" ) > "$OUT/log" 2>&1 &
  run=$!
  check "$(yes_if wait_for "$OUT/hanging")" "$sig: the run reached the stage"
  check "$(yes_if alive "$(cat "$OUT/caf.pid")")" "$sig: awake while it runs"
  kill -"$sig" "$run" 2>/dev/null
  # bash acts on TERM once its foreground command returns: end the stub stage.
  [ "$sig" = TERM ] && kill "$(cat "$OUT/hanging")" 2>/dev/null
  wait "$run" 2>/dev/null
  check "$(yes_if released)" "$sig: released"
  kill -9 "$(cat "$OUT/hanging")" 2>/dev/null
done
echo "5. The lock a killed run left is reclaimed by the next one"
reset; in_env Darwin daily_pipeline.sh > "$OUT/log" 2>&1; rc=$?
check "$(yes_if test "$rc" -eq 0 -a "$(stage_count)" = 8)" "next run goes ahead (rc=$rc)"

echo "6. With flock: caffeinate holds no lock descriptor; a skipped run never calls it"
for script in daily_pipeline.sh collect_sources.sh; do
  reset
  in_env Darwin "$script" PATH="$TMP/flockbin:$TMP/bin:/usr/bin:/bin" > "$OUT/log" 2>&1; rc=$?
  check "$(yes_if wait_for "$OUT/caf.pid")" "$script: caffeinate started (rc=$rc)"
  check "$(yes_if released)" "$script: released"
  check "$(yes_if test ! -e "$OUT/caf.fd9")" "$script: caffeinate did not inherit fd 9"
  reset
  in_env Darwin "$script" PATH="$TMP/flockbin:$TMP/bin:/usr/bin:/bin" FAKE_FLOCK_RC=1 NO_WAIT=1 > "$OUT/log" 2>&1
  check "$(yes_if test ! -e "$OUT/caf.args" -a "$(stage_count)" = 0)" "$script: lock held -> no stage, no caffeinate"
done

echo "7. Linux: no caffeinate, X11 variables as before, PATH untouched"
reset; in_env Linux daily_pipeline.sh NO_WAIT=1 > "$OUT/log" 2>&1; rc=$?
check "$(yes_if test "$rc" -eq 0 -a "$(stage_count)" = 8)" "exit 0, all stub stages ran (rc=$rc)"
check "$(yes_if test ! -e "$OUT/caf.args")" "caffeinate not called"
check "$(yes_if test "$(cat "$OUT/display")" = ":0 /run/user/1/.mutter-Xwaylandauth.TEST")" "DISPLAY and XAUTHORITY exported"
check "$(yes_if test "$(cat "$OUT/path")" = "$TMP/home/.opencode/bin:$TMP/home/.local/bin:$TMP/bin:/usr/bin:/bin")" "PATH as before"
reset; in_env Linux daily_pipeline.sh NO_WAIT=1 DISPLAY=:99 > "$OUT/log" 2>&1
check "$(yes_if test "$(cat "$OUT/display")" = ":99 unset")" "a caller's DISPLAY is kept, XAUTHORITY left alone"

echo "8. collect_sources.sh and run_job_batch.sh"
reset; in_env Darwin collect_sources.sh > "$OUT/log" 2>&1; rc=$?
check "$(yes_if test "$rc" -eq 0 -a "$(cat "$OUT/stages")" = collect-jobfound)" "macOS collect: the caller's uv ran (rc=$rc)"
check "$(yes_if test "$(cat "$OUT/caf.args")" = "-i -w $(cat "$OUT/shell_pid")")" "macOS collect: caffeinate -i -w <pid>"
check "$(yes_if released)" "macOS collect: released"
reset
env -i HOME="$TMP/home" PATH="$TMP/bin:/usr/bin:/bin" FAKE_OS=Darwin OUT="$OUT" KILL_LIST="$KILL_LIST" \
  bash "$TMP/repo/scripts/run_job_batch.sh" "$OUT/batch.log" 1 2 > "$OUT/log" 2>&1
check "$(yes_if test "$(stage_count)" = 2 -a "$(cat "$OUT/caf.args")" = "-di -w $(cat "$OUT/shell_pid")")" "macOS batch: awake for the batch"
check "$(yes_if released)" "macOS batch: released"
reset
env -i HOME="$TMP/home" PATH="$TMP/bin:/usr/bin:/bin" FAKE_OS=Linux OUT="$OUT" KILL_LIST="$KILL_LIST" NO_WAIT=1 \
  bash "$TMP/repo/scripts/run_job_batch.sh" "$OUT/batch.log" 1 > "$OUT/log" 2>&1
check "$(yes_if test ! -e "$OUT/caf.args")" "Linux batch: no caffeinate"

echo
if [ "$fail" -eq 0 ]; then
  echo "ALL CHECKS PASSED"
  exit 0
fi
echo "$fail CHECK(S) FAILED"
[ -f "$OUT/log" ] && sed -n '1,30p' "$OUT/log"
exit 1
