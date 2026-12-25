#!/usr/bin/env bash
# Drives the REAL scripts/daily_pipeline.sh through its stage verdicts and its
# "both models out of usage" stage exit, without touching real jobs, the real
# lock, the live logs or the network:
#   - the script is copied into a temp "repo", so data/logs is a temp dir;
#   - `uv` is a stub: pipeline stages only record that they ran (an auth-check
#     call would be recorded too: the old sign-in gate is gone and must never
#     be called again).
# There is no usage gate and no sign-in gate: no run is skipped or stopped for
# how much was used or for a login. A stage's exit 77 is an ordinary failure.
set -u
REAL_REPO="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$REAL_REPO/.venv/bin/python"
[ -x "$PY" ] || PY=python3

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/repo/scripts" "$TMP/bin" "$TMP/home"
cp "$REAL_REPO/scripts/daily_pipeline.sh" "$REAL_REPO/scripts/lib_review_webhook.sh" "$TMP/repo/scripts/"
# The temp repo has no .env, so the post-run review webhook (GHO-44) can never
# reach the real routine from here; case 11 points it at a dead local port.
rm -f "$TMP/repo/.env"

cat > "$TMP/bin/uv" <<'EOF'
#!/bin/bash
# `uv run jobo <command> ...`
shift 2
if [ "$1" = "auth-check" ]; then
  echo "auth-check" >> "$STAGES_FILE"
  exit 0
fi
echo "$1" >> "$STAGES_FILE"
echo "$*" >> "$STAGES_FILE.argv"
# FAKE_STAGE_OUT_<command> is printed (e.g. a Gmail auth error); a command in
# FAKE_FAIL_STAGES (space separated) exits 1; FAKE_STAGE_RC_<command> exits
# with that status (6 = both models out of usage; 77 is an ordinary failure now).
var="FAKE_STAGE_OUT_${1//-/_}"
[ -n "${!var:-}" ] && echo "${!var}"
rcvar="FAKE_STAGE_RC_${1//-/_}"
[ -n "${!rcvar:-}" ] && { echo "stub $1 exit ${!rcvar}"; exit "${!rcvar}"; }
case " ${FAKE_FAIL_STAGES:-} " in *" $1 "*) echo "stub $1 failed"; exit 1 ;; esac
echo "stub $1 ok"
EOF
chmod +x "$TMP/bin/uv"
# On macOS the pipeline puts Homebrew in front of PATH, which would run the real `uv` instead of
# the stub; an unknown OS name keeps PATH (and skips the X11 setup) on every machine.
printf '#!/bin/sh\necho TestOS\n' > "$TMP/bin/uname"
chmod +x "$TMP/bin/uname"

fail=0
check() {
  if [ "$1" = "yes" ]; then echo "  PASS  $2"; else echo "  FAIL  $2"; fail=$((fail+1)); fi
}

# run_pipeline [extra env assignments...] -- [script args...]
run_pipeline() {
  rm -rf "$TMP/repo/data" "$TMP/stages" "$TMP/stages.argv"
  : > "$TMP/stages"
  local envs=() args=()
  while [ $# -gt 0 ] && [ "$1" != "--" ]; do envs+=("$1"); shift; done
  [ $# -gt 0 ] && shift
  args=("$@")
  env -i HOME="$TMP/home" PATH="$TMP/bin:/usr/bin:/bin" \
    JOBO_PIPELINE_LOCK="$TMP/pipeline.lock" \
    STAGES_FILE="$TMP/stages" PYTHON_DOTENV_DISABLED=1 \
    "${envs[@]+"${envs[@]}"}" \
    bash "$TMP/repo/scripts/daily_pipeline.sh" "${args[@]+"${args[@]}"}" > "$TMP/out" 2>&1
  RC=$?
  VERDICT="$TMP/repo/data/logs/pipeline_verdicts.jsonl"
  RUNLOG=$(ls "$TMP"/repo/data/logs/run_*.log 2>/dev/null | head -1)
}

stages() { cut -d' ' -f1 "$TMP/stages" | tr '\n' ' ' | sed 's/ $//'; }
# verdict_field <python expression over v> - reads the single verdict line
verdict() { "$PY" -c "import json,sys; v=json.loads(open(sys.argv[1]).read().strip().splitlines()[-1]); print($1)" "$VERDICT"; }
loggrep() { grep -q -- "$1" "$RUNLOG" && echo yes || echo no; }

ALL="collector collect-jobfound replies needs enrich prefilter triage apply"
stage_verdicts() { verdict '",".join(s["stage"]+":"+s["verdict"] for s in v["stages"])'; }
one_verdict() { verdict "[s[\"verdict\"] for s in v[\"stages\"] if s[\"stage\"]==\"$1\"][0]"; }
yes_if() { if "$@"; then echo yes; else echo no; fi; }

echo "1. Proceed: no usage gate, every stage runs, verdict OK"
run_pipeline
check "$(yes_if test "$RC" -eq 0)" "exit 0 (rc=$RC)"
check "$(yes_if test "$(stages)" = "$ALL")" "every stage ran (the needs check included) (ran: '$(stages)')"
check "$(yes_if test "$(verdict 'v["overall"]')" = OK)" "verdict overall OK"
check "$(yes_if test "$(verdict '"auth" in v')" = False)" "the verdict has no sign-in gate record any more"
check "$(yes_if test "$(verdict '"budget" in v')" = False)" "the verdict has no budget record"
check "$(yes_if test "$(grep -ci 'budget\|weekly\|session usage' "$RUNLOG")" = 0)" "the run log says nothing about budgets or usage shares"
check "$(loggrep 'review webhook: skipped (JOBO_REVIEW_WEBHOOK_URL/SECRET not set in .env)')" "no .env -> review webhook skipped, one log line"

echo
echo "2. The old sign-in gate command is never called by the pipeline"
run_pipeline
check "$(yes_if test "$(grep -c '^auth-check$' "$TMP/stages")" = 0)" "no auth-check invocation (ran: '$(stages)')"

echo
echo "3. A stage exiting 77 is an ordinary failure now: triage FAILED, apply still runs, exit 1"
run_pipeline FAKE_STAGE_RC_triage=77
check "$(yes_if test "$RC" -eq 1 -a "$(stages)" = "$ALL")" "exit 1, apply ran (rc=$RC, ran: '$(stages)')"
check "$(yes_if test "$(stage_verdicts)" = "collector:OK,jobfound:OK,replies:OK,needs_check:OK,enrich:OK,prefilter:OK,triage:FAILED,apply:OK")" "stage verdicts: triage:FAILED, apply:OK"
check "$(loggrep '!!! triage FAILED (exit 77) !!!')" "run log says triage failed with exit 77"

echo
echo "4. Triage fails every job for another reason (exit 4) -> FAILED, apply still runs"
run_pipeline FAKE_STAGE_RC_triage=4
check "$(yes_if test "$RC" -eq 1 -a "$(stages)" = "$ALL")" "exit 1, apply ran (rc=$RC, ran: '$(stages)')"
check "$(yes_if test "$(one_verdict triage)" = FAILED -a "$(verdict 'v["overall"]')" = FAILED)" "triage:FAILED, overall FAILED (not OK)"

echo
echo "5. Triage finds both models out (exit 6) -> not a failure, apply still runs, STOPPED_MODELS_OUT"
run_pipeline FAKE_STAGE_RC_triage=6
check "$(yes_if test "$RC" -eq 0 -a "$(stages)" = "$ALL")" "exit 0, apply ran (rc=$RC, ran: '$(stages)')"
check "$(yes_if test "$(one_verdict triage)" = MODELS_OUT -a "$(one_verdict apply)" = OK)" "triage:MODELS_OUT, apply:OK"
check "$(yes_if test "$(verdict 'v["overall"]')" = STOPPED_MODELS_OUT)" "verdict overall STOPPED_MODELS_OUT"
check "$(loggrep 'triage STOPPED: both models are out of usage')" "run log says why"
check "$(loggrep 'review webhook: skipped')" "STOPPED_MODELS_OUT reaches the review webhook"

echo
echo "6. Apply stops with both models out (exit 6) -> STOPPED_MODELS_OUT, exit 0"
run_pipeline FAKE_STAGE_RC_apply=6
check "$(yes_if test "$RC" -eq 0 -a "$(one_verdict apply)" = MODELS_OUT -a "$(verdict 'v["overall"]')" = STOPPED_MODELS_OUT)" "apply:MODELS_OUT, overall STOPPED_MODELS_OUT (rc=$RC)"

echo
echo "7. A real failure elsewhere still wins over models out"
run_pipeline FAKE_STAGE_RC_triage=6 FAKE_STAGE_RC_apply=4
check "$(yes_if test "$RC" -eq 1 -a "$(verdict 'v["overall"]')" = FAILED)" "exit 1, overall FAILED (rc=$RC)"

echo
echo "8. Review webhook failing (dead local port) never changes the exit code or verdict"
printf 'JOBO_REVIEW_WEBHOOK_URL=http://127.0.0.1:1/hook\nJOBO_REVIEW_WEBHOOK_SECRET=test-only\n' > "$TMP/repo/.env"
run_pipeline
rm -f "$TMP/repo/.env"
check "$(yes_if test "$RC" -eq 0 -a "$(verdict 'v["overall"]')" = OK)" "exit 0 and verdict OK (rc=$RC)"
check "$(loggrep 'review webhook: FAILED (curl exit 7')" "the failure is logged once"
check "$(yes_if test "$(grep -c 'review webhook' "$RUNLOG")" = 1)" "exactly one webhook log line"

echo
echo "9. SKIPPED_OVERLAP (lock held) never fires the review webhook, even with a .env"
printf 'JOBO_REVIEW_WEBHOOK_URL=http://127.0.0.1:1/hook\nJOBO_REVIEW_WEBHOOK_SECRET=test-only\n' > "$TMP/repo/.env"
if command -v flock >/dev/null 2>&1; then
  exec 8>"$TMP/pipeline.lock"
  flock 8
  run_pipeline
  exec 8>&-
else # macOS: the pipeline's mkdir lock, held by this (live) process
  mkdir "$TMP/pipeline.lock.d" && echo $$ > "$TMP/pipeline.lock.d/pid"
  run_pipeline
  rm -rf "$TMP/pipeline.lock.d"
fi
rm -f "$TMP/repo/.env"
check "$(yes_if test "$(verdict 'v["overall"]')" = SKIPPED_OVERLAP -a -z "$(stages)")" "verdict SKIPPED_OVERLAP, no stage ran"
check "$([ "$(loggrep 'review webhook')" = no ] && echo yes || echo no)" "no review webhook on SKIPPED_OVERLAP"

echo
echo "10. Script arguments are refused before anything runs (the old override flag too)"
run_pipeline -- --bogus
check "$(yes_if test "$RC" -eq 64 -a -z "$(stages)")" "exit 64, nothing ran (rc=$RC)"
run_pipeline -- --budget-override
check "$(yes_if test "$RC" -eq 64 -a -z "$(stages)")" "--budget-override is gone: exit 64 (rc=$RC)"

echo "11. jobfound stage fails -> the run goes on, its verdict says FAILED (GHO-41)"
run_pipeline FAKE_FAIL_STAGES=collect-jobfound
check "$([ "$(stages)" = "collector collect-jobfound replies needs enrich prefilter triage apply" ] && echo yes || echo no)" "every stage still ran (ran: '$(stages)')"
check "$([ "$RC" -eq 1 ] && [ "$(verdict 'v["overall"]')" = FAILED ] && echo yes || echo no)" "exit 1, overall FAILED (rc=$RC)"
check "$([ "$(verdict '",".join(s["stage"]+":"+s["verdict"] for s in v["stages"])')" = "collector:OK,jobfound:FAILED,replies:OK,needs_check:OK,enrich:OK,prefilter:OK,triage:OK,apply:OK" ] && echo yes || echo no)" "stage verdicts: jobfound:FAILED, the rest OK"

echo
echo "12. JOBO_JOBFOUND_ENABLED=0 -> jobfound stage off, verdict DISABLED"
run_pipeline JOBO_JOBFOUND_ENABLED=0
check "$([ "$(stages)" = "collector replies needs enrich prefilter triage apply" ] && echo yes || echo no)" "jobfound did not run (ran: '$(stages)')"
check "$([ "$RC" -eq 0 ] && [ "$(verdict 'v["overall"]')" = OK ] && echo yes || echo no)" "exit 0, overall OK (rc=$RC)"
check "$([ "$(verdict '[s["verdict"] for s in v["stages"] if s["stage"]=="jobfound"][0]')" = DISABLED ] && echo yes || echo no)" "jobfound verdict DISABLED"

echo
echo "13. replies stage fails -> the run goes on, its verdict says FAILED"
run_pipeline FAKE_FAIL_STAGES=replies
check "$([ "$(stages)" = "collector collect-jobfound replies needs enrich prefilter triage apply" ] && echo yes || echo no)" "every stage still ran (ran: '$(stages)')"
check "$([ "$RC" -eq 1 ] && [ "$(verdict 'v["overall"]')" = FAILED ] && echo yes || echo no)" "exit 1, overall FAILED (rc=$RC)"
check "$([ "$(verdict '[s["verdict"] for s in v["stages"] if s["stage"]=="replies"][0]')" = FAILED ] && echo yes || echo no)" "replies verdict FAILED"

echo
echo "14. JOBO_REPLIES_ENABLED=0 -> replies stage off, verdict DISABLED"
run_pipeline JOBO_REPLIES_ENABLED=0
check "$([ "$(stages)" = "collector collect-jobfound needs enrich prefilter triage apply" ] && echo yes || echo no)" "replies did not run (ran: '$(stages)')"
check "$([ "$RC" -eq 0 ] && [ "$(verdict 'v["overall"]')" = OK ] && echo yes || echo no)" "exit 0, overall OK (rc=$RC)"
check "$([ "$(verdict '[s["verdict"] for s in v["stages"] if s["stage"]=="replies"][0]')" = DISABLED ] && echo yes || echo no)" "replies verdict DISABLED"

echo
echo "15. the needs-check stage is capped: needs check --limit 25"
run_pipeline
check "$(grep -qx 'needs check --limit 25' "$TMP/stages.argv" && echo yes || echo no)" "needs check ran with --limit 25 (args: '$(grep '^needs' "$TMP/stages.argv" | tr '\n' ';')')"

echo
echo "16. needs-check stage fails -> the run goes on, exit and overall verdict untouched, its own verdict says FAILED"
run_pipeline FAKE_FAIL_STAGES=needs
check "$([ "$(stages)" = "collector collect-jobfound replies needs enrich prefilter triage apply" ] && echo yes || echo no)" "every stage still ran (ran: '$(stages)')"
check "$([ "$RC" -eq 0 ] && [ "$(verdict 'v["overall"]')" = OK ] && echo yes || echo no)" "exit 0, overall OK (rc=$RC)"
check "$([ "$(verdict '[s["verdict"] for s in v["stages"] if s["stage"]=="needs_check"][0]')" = FAILED ] && echo yes || echo no)" "needs_check verdict FAILED"

echo
echo "17. JOBO_NEEDS_CHECK_ENABLED=0 -> needs-check stage off, verdict DISABLED"
run_pipeline JOBO_NEEDS_CHECK_ENABLED=0
check "$([ "$(stages)" = "collector collect-jobfound replies enrich prefilter triage apply" ] && echo yes || echo no)" "needs check did not run (ran: '$(stages)')"
check "$([ "$RC" -eq 0 ] && [ "$(verdict '[s["verdict"] for s in v["stages"] if s["stage"]=="needs_check"][0]')" = DISABLED ] && echo yes || echo no)" "needs_check verdict DISABLED (rc=$RC)"

echo
echo "18. Gmail auth expired -> still aborts right after the email collector"
run_pipeline "FAKE_STAGE_OUT_collector=HttpError 401 invalid_grant"
check "$([ "$RC" -eq 2 ] && [ "$(stages)" = "collector" ] && echo yes || echo no)" "exit 2, only the collector ran (rc=$RC, ran: '$(stages)')"
check "$([ "$(verdict 'v["overall"]')" = FAILED_GMAIL_AUTH ] && echo yes || echo no)" "verdict FAILED_GMAIL_AUTH"

echo
echo "19. A jobfound error mentioning 401 does not trip the Gmail-auth abort"
run_pipeline "FAKE_STAGE_OUT_collect_jobfound=HttpError 401 from somewhere"
check "$([ "$RC" -eq 0 ] && [ "$(stages)" = "collector collect-jobfound replies needs enrich prefilter triage apply" ] && echo yes || echo no)" "exit 0, every stage ran (rc=$RC)"

echo
echo
if [ "$fail" -eq 0 ]; then
  echo "ALL CHECKS PASSED"
  exit 0
fi
echo "$fail CHECK(S) FAILED"
sed -n '1,40p' "$TMP/out"
exit 1
