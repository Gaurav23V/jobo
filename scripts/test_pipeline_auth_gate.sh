#!/usr/bin/env bash
# Drives the REAL scripts/daily_pipeline.sh through its Claude sign-in gates
# (GHO-77) and its "both models out of usage" stage exit, without touching real
# jobs, the real lock, the live logs or the network:
#   - the script is copied into a temp "repo", so data/logs is a temp dir;
#   - `uv` is a stub: pipeline stages only record that they ran, and
#     `uv run jobo auth-check` runs the real main.py CLI with the login check
#     replaced by FAKE_AUTHS (one value per gate call: "ok", "dead" = claude
#     can't authenticate, "unknown" = the probe was inconclusive, "crash" = the
#     gate command itself fails).
# There is no usage gate: no run is skipped or stopped for how much was used.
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

cat > "$TMP/gate_stub.py" <<'EOF'
import os, sys
from pathlib import Path
sys.path.insert(0, os.environ["JOBO_REAL_REPO"])
counter = Path(os.environ["FAKE_COUNTER"])
n = int(counter.read_text()) if counter.exists() else 0
counter.write_text(str(n + 1))
auths = (os.environ.get("FAKE_AUTHS") or "ok").split(",")
auth = auths[min(n, len(auths) - 1)]
if auth == "crash":
    sys.exit(1)
from module3 import claude_auth
EXPIRED = "Failed to authenticate: OAuth session expired and could not be refreshed"
if auth == "dead":
    claude_auth.check_auth = lambda: claude_auth.AuthCheck(
        "FAILED", f"OAuth access token expired; probe call: {EXPIRED}", probed=True)
elif auth == "unknown":
    claude_auth.check_auth = lambda: claude_auth.AuthCheck(
        "UNKNOWN", "OAuth access token expired; auth probe timed out after 90s", probed=True)
else:
    claude_auth.check_auth = lambda: claude_auth.AuthCheck("OK", "stub token")
import main
sys.argv = ["jobo", *sys.argv[1:]]
main.cli()
EOF

cat > "$TMP/bin/uv" <<'EOF'
#!/bin/bash
# `uv run jobo <command> ...`
shift 2
if [ "$1" = "auth-check" ]; then
  exec "$STUB_PY" -B "$STUB_DIR/gate_stub.py" "$@"
fi
echo "$1" >> "$STAGES_FILE"
echo "$*" >> "$STAGES_FILE.argv"
# FAKE_STAGE_OUT_<command> is printed (e.g. a Gmail auth error); a command in
# FAKE_FAIL_STAGES (space separated) exits 1; FAKE_STAGE_RC_<command> exits
# with that status (77 = Claude can't authenticate, GHO-77).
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
  rm -rf "$TMP/repo/data" "$TMP/stages" "$TMP/stages.argv" "$TMP/counter"
  : > "$TMP/stages"
  local envs=() args=()
  while [ $# -gt 0 ] && [ "$1" != "--" ]; do envs+=("$1"); shift; done
  [ $# -gt 0 ] && shift
  args=("$@")
  env -i HOME="$TMP/home" PATH="$TMP/bin:/usr/bin:/bin" \
    JOBO_PIPELINE_LOCK="$TMP/pipeline.lock" JOBO_REAL_REPO="$REAL_REPO" \
    STUB_PY="$PY" STUB_DIR="$TMP" STAGES_FILE="$TMP/stages" \
    FAKE_COUNTER="$TMP/counter" PYTHON_DOTENV_DISABLED=1 \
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

echo "1. Proceed: no usage gate, every stage runs, verdict OK with the sign-in check"
run_pipeline
check "$(yes_if test "$RC" -eq 0)" "exit 0 (rc=$RC)"
check "$(yes_if test "$(stages)" = "$ALL")" "every stage ran (the needs check included) (ran: '$(stages)')"
check "$(yes_if test "$(verdict 'v["overall"]')" = OK)" "verdict overall OK"
check "$(yes_if test "$(verdict 'v["auth"]["decision"]')" = OK)" "verdict carries the sign-in check"
check "$(yes_if test "$(cat "$TMP/counter")" = 2)" "gate checked twice (start + before triage)"
check "$(yes_if test "$(verdict '"budget" in v')" = False)" "the verdict has no budget record"
check "$(yes_if test "$(grep -ci 'budget\|weekly\|session usage' "$RUNLOG")" = 0)" "the run log says nothing about budgets or usage shares"
check "$(loggrep 'review webhook: skipped (JOBO_REVIEW_WEBHOOK_URL/SECRET not set in .env)')" "no .env -> review webhook skipped, one log line"

echo
echo "2. Claude login dead at the start -> no stage runs, FAILED_CLAUDE_AUTH, exit 2 (GHO-77)"
run_pipeline FAKE_AUTHS=dead
check "$(yes_if test "$RC" -eq 2 -a -z "$(stages)")" "exit 2, no stage ran (rc=$RC, ran: '$(stages)')"
check "$(yes_if test "$(verdict 'v["overall"]')" = FAILED_CLAUDE_AUTH)" "verdict overall FAILED_CLAUDE_AUTH"
check "$(yes_if test "$(stage_verdicts)" = "claude_auth:FAILED")" "stage verdicts: claude_auth:FAILED"
check "$(yes_if test "$(verdict 'v["auth"]["decision"]')" = FAILED_CLAUDE_AUTH)" "gate record decision FAILED_CLAUDE_AUTH"
check "$(loggrep 'CLAUDE AUTH GATE (pipeline): FAILED - Claude can.t authenticate')" "run log has the auth gate line"
check "$(loggrep 'OAuth session expired and could not be refreshed')" "run log has claude's own words"
check "$(loggrep 'review webhook: skipped')" "FAILED_CLAUDE_AUTH reaches the review webhook"

echo
echo "3. Login dies between the gates -> stops before triage, triage/apply SKIPPED_CLAUDE_AUTH"
run_pipeline FAKE_AUTHS=ok,dead
check "$(yes_if test "$RC" -eq 2 -a "$(stages)" = "collector collect-jobfound replies needs enrich prefilter")" "exit 2, triage and apply did not run (rc=$RC, ran: '$(stages)')"
check "$(yes_if test "$(stage_verdicts)" = "collector:OK,jobfound:OK,replies:OK,needs_check:OK,enrich:OK,prefilter:OK,claude_auth:FAILED,triage:SKIPPED_CLAUDE_AUTH,apply:SKIPPED_CLAUDE_AUTH")" "stage verdicts show the auth stop"
check "$(loggrep 'CLAUDE AUTH GATE (triage): FAILED')" "run log names the triage gate"

echo
echo "4. Triage itself stops on the login (exit 77) -> apply skipped, FAILED_CLAUDE_AUTH"
run_pipeline FAKE_STAGE_RC_triage=77
check "$(yes_if test "$RC" -eq 2 -a "$(stages)" = "collector collect-jobfound replies needs enrich prefilter triage")" "exit 2, apply did not run (rc=$RC, ran: '$(stages)')"
check "$(yes_if test "$(stage_verdicts)" = "collector:OK,jobfound:OK,replies:OK,needs_check:OK,enrich:OK,prefilter:OK,triage:FAILED_CLAUDE_AUTH,apply:SKIPPED_CLAUDE_AUTH")" "stage verdicts: triage:FAILED_CLAUDE_AUTH, apply:SKIPPED_CLAUDE_AUTH"
check "$(loggrep '!!! triage FAILED: Claude can.t authenticate (claude_auth)')" "run log says why triage failed"

echo
echo "5. Triage fails every job for another reason (exit 4) -> FAILED, apply still runs"
run_pipeline FAKE_STAGE_RC_triage=4
check "$(yes_if test "$RC" -eq 1 -a "$(stages)" = "$ALL")" "exit 1, apply ran (rc=$RC, ran: '$(stages)')"
check "$(yes_if test "$(one_verdict triage)" = FAILED -a "$(verdict 'v["overall"]')" = FAILED)" "triage:FAILED, overall FAILED (not OK)"

echo
echo "6. Auth probe inconclusive -> proceeds, logged"
run_pipeline FAKE_AUTHS=unknown
check "$(yes_if test "$RC" -eq 0 -a "$(stages)" = "$ALL")" "exit 0, every stage ran (rc=$RC)"
check "$(loggrep 'CLAUDE AUTH GATE (pipeline): UNKNOWN')" "run log says UNKNOWN"
check "$(yes_if test "$(verdict 'v["auth"]["claude_auth"]["decision"]')" = UNKNOWN)" "verdict records the auth check"

echo
echo "7. The gate command itself crashing -> proceeds, logged, verdict stays valid JSON"
run_pipeline FAKE_AUTHS=crash
check "$(yes_if test "$(stages)" = "$ALL")" "every stage ran (ran: '$(stages)')"
check "$(loggrep 'the gate command itself failed (exit 1)')" "run log says the gate failed"
check "$(yes_if test "$(verdict 'v["auth"]["decision"]')" = GATE_ERROR)" "verdict decision GATE_ERROR"

echo
echo "8. Triage finds both models out (exit 6) -> not a failure, apply still runs, STOPPED_MODELS_OUT"
run_pipeline FAKE_STAGE_RC_triage=6
check "$(yes_if test "$RC" -eq 0 -a "$(stages)" = "$ALL")" "exit 0, apply ran (rc=$RC, ran: '$(stages)')"
check "$(yes_if test "$(one_verdict triage)" = MODELS_OUT -a "$(one_verdict apply)" = OK)" "triage:MODELS_OUT, apply:OK"
check "$(yes_if test "$(verdict 'v["overall"]')" = STOPPED_MODELS_OUT)" "verdict overall STOPPED_MODELS_OUT"
check "$(loggrep 'triage STOPPED: both models are out of usage')" "run log says why"
check "$(loggrep 'review webhook: skipped')" "STOPPED_MODELS_OUT reaches the review webhook"

echo
echo "9. Apply stops with both models out (exit 6) -> STOPPED_MODELS_OUT, exit 0"
run_pipeline FAKE_STAGE_RC_apply=6
check "$(yes_if test "$RC" -eq 0 -a "$(one_verdict apply)" = MODELS_OUT -a "$(verdict 'v["overall"]')" = STOPPED_MODELS_OUT)" "apply:MODELS_OUT, overall STOPPED_MODELS_OUT (rc=$RC)"

echo
echo "10. A real failure elsewhere still wins over models out"
run_pipeline FAKE_STAGE_RC_triage=6 FAKE_STAGE_RC_apply=4
check "$(yes_if test "$RC" -eq 1 -a "$(verdict 'v["overall"]')" = FAILED)" "exit 1, overall FAILED (rc=$RC)"

echo
echo "11. Review webhook failing (dead local port) never changes the exit code or verdict"
printf 'JOBO_REVIEW_WEBHOOK_URL=http://127.0.0.1:1/hook\nJOBO_REVIEW_WEBHOOK_SECRET=test-only\n' > "$TMP/repo/.env"
run_pipeline
rm -f "$TMP/repo/.env"
check "$(yes_if test "$RC" -eq 0 -a "$(verdict 'v["overall"]')" = OK)" "exit 0 and verdict OK (rc=$RC)"
check "$(loggrep 'review webhook: FAILED (curl exit 7')" "the failure is logged once"
check "$(yes_if test "$(grep -c 'review webhook' "$RUNLOG")" = 1)" "exactly one webhook log line"

echo
echo "12. SKIPPED_OVERLAP (lock held) never fires the review webhook, even with a .env"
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
echo "13. Script arguments are refused before anything runs (the old override flag too)"
run_pipeline -- --bogus
check "$(yes_if test "$RC" -eq 64 -a -z "$(stages)")" "exit 64, nothing ran (rc=$RC)"
run_pipeline -- --budget-override
check "$(yes_if test "$RC" -eq 64 -a -z "$(stages)")" "--budget-override is gone: exit 64 (rc=$RC)"

echo "14. jobfound stage fails -> the run goes on, its verdict says FAILED (GHO-41)"
run_pipeline FAKE_FAIL_STAGES=collect-jobfound
check "$([ "$(stages)" = "collector collect-jobfound replies needs enrich prefilter triage apply" ] && echo yes || echo no)" "every stage still ran (ran: '$(stages)')"
check "$([ "$RC" -eq 1 ] && [ "$(verdict 'v["overall"]')" = FAILED ] && echo yes || echo no)" "exit 1, overall FAILED (rc=$RC)"
check "$([ "$(verdict '",".join(s["stage"]+":"+s["verdict"] for s in v["stages"])')" = "collector:OK,jobfound:FAILED,replies:OK,needs_check:OK,enrich:OK,prefilter:OK,triage:OK,apply:OK" ] && echo yes || echo no)" "stage verdicts: jobfound:FAILED, the rest OK"

echo
echo "15. JOBO_JOBFOUND_ENABLED=0 -> jobfound stage off, verdict DISABLED"
run_pipeline JOBO_JOBFOUND_ENABLED=0
check "$([ "$(stages)" = "collector replies needs enrich prefilter triage apply" ] && echo yes || echo no)" "jobfound did not run (ran: '$(stages)')"
check "$([ "$RC" -eq 0 ] && [ "$(verdict 'v["overall"]')" = OK ] && echo yes || echo no)" "exit 0, overall OK (rc=$RC)"
check "$([ "$(verdict '[s["verdict"] for s in v["stages"] if s["stage"]=="jobfound"][0]')" = DISABLED ] && echo yes || echo no)" "jobfound verdict DISABLED"

echo
echo "16. replies stage fails -> the run goes on, its verdict says FAILED"
run_pipeline FAKE_FAIL_STAGES=replies
check "$([ "$(stages)" = "collector collect-jobfound replies needs enrich prefilter triage apply" ] && echo yes || echo no)" "every stage still ran (ran: '$(stages)')"
check "$([ "$RC" -eq 1 ] && [ "$(verdict 'v["overall"]')" = FAILED ] && echo yes || echo no)" "exit 1, overall FAILED (rc=$RC)"
check "$([ "$(verdict '[s["verdict"] for s in v["stages"] if s["stage"]=="replies"][0]')" = FAILED ] && echo yes || echo no)" "replies verdict FAILED"

echo
echo "17. JOBO_REPLIES_ENABLED=0 -> replies stage off, verdict DISABLED"
run_pipeline JOBO_REPLIES_ENABLED=0
check "$([ "$(stages)" = "collector collect-jobfound needs enrich prefilter triage apply" ] && echo yes || echo no)" "replies did not run (ran: '$(stages)')"
check "$([ "$RC" -eq 0 ] && [ "$(verdict 'v["overall"]')" = OK ] && echo yes || echo no)" "exit 0, overall OK (rc=$RC)"
check "$([ "$(verdict '[s["verdict"] for s in v["stages"] if s["stage"]=="replies"][0]')" = DISABLED ] && echo yes || echo no)" "replies verdict DISABLED"

echo
echo "18. the needs-check stage is capped: needs check --limit 25"
run_pipeline 
check "$(grep -qx 'needs check --limit 25' "$TMP/stages.argv" && echo yes || echo no)" "needs check ran with --limit 25 (args: '$(grep '^needs' "$TMP/stages.argv" | tr '\n' ';')')"

echo
echo "19. needs-check stage fails -> the run goes on, exit and overall verdict untouched, its own verdict says FAILED"
run_pipeline FAKE_FAIL_STAGES=needs
check "$([ "$(stages)" = "collector collect-jobfound replies needs enrich prefilter triage apply" ] && echo yes || echo no)" "every stage still ran (ran: '$(stages)')"
check "$([ "$RC" -eq 0 ] && [ "$(verdict 'v["overall"]')" = OK ] && echo yes || echo no)" "exit 0, overall OK (rc=$RC)"
check "$([ "$(verdict '[s["verdict"] for s in v["stages"] if s["stage"]=="needs_check"][0]')" = FAILED ] && echo yes || echo no)" "needs_check verdict FAILED"

echo
echo "20. JOBO_NEEDS_CHECK_ENABLED=0 -> needs-check stage off, verdict DISABLED"
run_pipeline JOBO_NEEDS_CHECK_ENABLED=0
check "$([ "$(stages)" = "collector collect-jobfound replies enrich prefilter triage apply" ] && echo yes || echo no)" "needs check did not run (ran: '$(stages)')"
check "$([ "$RC" -eq 0 ] && [ "$(verdict '[s["verdict"] for s in v["stages"] if s["stage"]=="needs_check"][0]')" = DISABLED ] && echo yes || echo no)" "needs_check verdict DISABLED (rc=$RC)"

echo
echo "21. Gmail auth expired -> still aborts right after the email collector"
run_pipeline "FAKE_STAGE_OUT_collector=HttpError 401 invalid_grant"
check "$([ "$RC" -eq 2 ] && [ "$(stages)" = "collector" ] && echo yes || echo no)" "exit 2, only the collector ran (rc=$RC, ran: '$(stages)')"
check "$([ "$(verdict 'v["overall"]')" = FAILED_GMAIL_AUTH ] && echo yes || echo no)" "verdict FAILED_GMAIL_AUTH"

echo
echo "22. A jobfound error mentioning 401 does not trip the Gmail-auth abort"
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
