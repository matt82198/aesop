#!/usr/bin/env bash
set -uo pipefail

# Behavioral regression test: when autodiscovery setup (mktemp) or execution
# (discover_repos) fails or times out in daemons/backup-fleet.sh, the cycle
# fails closed (exit 1, skipping the end-of-cycle write_heartbeat while retaining
# the cycle-start heartbeat from line 416) so daemons/run-watchdog.sh --once
# prints "WATCHDOG SMOKE: FAILED", never "WATCHDOG SMOKE: PASSED".

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_DIR="$(mktemp -d "${TMPDIR:-/tmp}/aesop-wd-disc-fc-XXXXXX")" || {
  echo "FATAL: mktemp -d failed for TEST_DIR" >&2
  exit 2
}
[ -n "$TEST_DIR" ] && [ -d "$TEST_DIR" ] || {
  echo "FATAL: TEST_DIR is empty or not a directory" >&2
  exit 2
}
PASSED=0
FAILED=0

guard_fixture_path() {
  local p="$1"
  [ -n "${TEST_DIR:-}" ] || { echo "GUARD: TEST_DIR is empty" >&2; exit 2; }
  case "$p" in
    "$TEST_DIR"/*) ;;
    *) echo "GUARD: fixture path escaped TEST_DIR ($TEST_DIR): $p" >&2; exit 2 ;;
  esac
  case "$p" in
    "$HOME/conductor3"|"$HOME/conductor3"/*)
      echo "GUARD: fixture path resolves under LIVE conductor3 root: $p" >&2; exit 2 ;;
  esac
}

cleanup() {
  [ -n "${TEST_DIR:-}" ] && rm -rf "$TEST_DIR" 2>/dev/null || true
}
trap cleanup EXIT

log()  { echo "[TEST] $*"; }
fail() { echo "FAIL: $*" >&2; ((FAILED++)); }
pass() { echo "PASS: $*"; ((PASSED++)); }

REAL_TIMEOUT="$(command -v timeout)"
REAL_MKTEMP="$(command -v mktemp)"
REAL_GIT="$(command -v git)"

setup_fixture() {
  local name="$1"
  local case_dir="$TEST_DIR/$name"
  local fake_home="$case_dir/home"
  local aesop_root="$case_dir/aesop-fixture"
  local conductor_root="$case_dir/conductor-fixture"
  local stub_bin="$case_dir/bin"

  guard_fixture_path "$case_dir"
  mkdir -p "$fake_home" "$aesop_root/state" "$aesop_root/daemons" "$aesop_root/tools" "$conductor_root/state" "$stub_bin"
  cp "$REPO_ROOT"/daemons/*.sh "$aesop_root/daemons/"
  for tool_py in halt.py state_root.py common.py secret_scan.py; do
    cp "$REPO_ROOT/tools/$tool_py" "$aesop_root/tools/$tool_py"
  done
  echo '{"repos": []}' > "$aesop_root/aesop.config.json"

  cat > "$stub_bin/timeout" <<EOF
#!/usr/bin/env bash
for arg in "\$@"; do
  if [[ "\$arg" == *discover_repos* ]]; then
    if [ -n "\${STUB_TIMEOUT_LOG:-}" ]; then
      printf '%s\n' "\$*" >> "\$STUB_TIMEOUT_LOG"
    fi
    if [ -n "\${STUB_DISCOVER_EXIT:-}" ]; then
      exit "\$STUB_DISCOVER_EXIT"
    fi
    break
  fi
done
exec "$REAL_TIMEOUT" "\$@"
EOF
  chmod +x "$stub_bin/timeout"
}

run_watchdog_case() {
  local name="$1"
  local stub_exit="$2"
  local case_dir="$TEST_DIR/$name"
  local fake_home="$case_dir/home"
  local aesop_root="$case_dir/aesop-fixture"
  local conductor_root="$case_dir/conductor-fixture"
  local stub_bin="$case_dir/bin"
  local out_file="$case_dir/watchdog.out"
  local rc=0

  PATH="$stub_bin:$PATH" HOME="$fake_home" AESOP_ROOT="$aesop_root" \
    CONDUCTOR_ROOT="$conductor_root" AESOP_STATE_ROOT="$aesop_root/state" \
    STUB_DISCOVER_EXIT="$stub_exit" \
    STUB_TIMEOUT_LOG="$case_dir/timeout.args" \
    bash "$aesop_root/daemons/run-watchdog.sh" --once > "$out_file" 2>&1 || rc=$?

  LAST_RC=$rc
  LAST_OUT="$out_file"
  LAST_LOG="$aesop_root/state/FLEET-BACKUP.log"
  LAST_TIMEOUT_LOG="$case_dir/timeout.args"
}

test_autodiscovery_exit_127_fails_watchdog_smoke() {
  log "TEST 1: discover_repos failure (exit 127) must fail run-watchdog --once"
  setup_fixture "case127"
  run_watchdog_case "case127" "127"

  if [ "$LAST_RC" -eq 0 ]; then
    fail "run-watchdog.sh --once exited 0 on discover_repos exit 127"
    cat "$LAST_OUT" >&2
    return 1
  fi
  if grep -q "WATCHDOG SMOKE: PASSED" "$LAST_OUT"; then
    fail "run-watchdog.sh --once printed WATCHDOG SMOKE: PASSED despite discover_repos failure"
    cat "$LAST_OUT" >&2
    return 1
  fi
  if ! grep -q "WATCHDOG SMOKE: FAILED" "$LAST_OUT"; then
    fail "run-watchdog.sh --once did not print WATCHDOG SMOKE: FAILED"
    cat "$LAST_OUT" >&2
    return 1
  fi
  if grep -q "=== cycle end ===" "$LAST_LOG"; then
    fail "backup-fleet.sh logged clean cycle end despite discover_repos failure"
    cat "$LAST_LOG" >&2
    return 1
  fi
  pass "discover_repos exit 127 fails closed with WATCHDOG SMOKE: FAILED"
}

test_autodiscovery_timeout_124_fails_watchdog_smoke() {
  log "TEST 2: discover_repos timeout (exit 124) must fail run-watchdog --once"
  setup_fixture "case124"
  run_watchdog_case "case124" "124"

  if [ "$LAST_RC" -eq 0 ]; then
    fail "run-watchdog.sh --once exited 0 on discover_repos timeout (124)"
    cat "$LAST_OUT" >&2
    return 1
  fi
  if grep -q "WATCHDOG SMOKE: PASSED" "$LAST_OUT"; then
    fail "run-watchdog.sh --once printed WATCHDOG SMOKE: PASSED despite discover_repos timeout"
    cat "$LAST_OUT" >&2
    return 1
  fi
  if ! grep -q "WATCHDOG SMOKE: FAILED" "$LAST_OUT"; then
    fail "run-watchdog.sh --once did not print WATCHDOG SMOKE: FAILED on timeout"
    cat "$LAST_OUT" >&2
    return 1
  fi
  pass "discover_repos timeout 124 fails closed with WATCHDOG SMOKE: FAILED"
}

test_autodiscovery_success_still_passes_watchdog_smoke() {
  log "TEST 3: clean autodiscovery cycle still passes run-watchdog --once"
  setup_fixture "case_ok"
  run_watchdog_case "case_ok" "0"

  if [ "$LAST_RC" -ne 0 ]; then
    fail "run-watchdog.sh --once exited $LAST_RC on clean autodiscovery"
    cat "$LAST_OUT" >&2
    return 1
  fi
  if ! grep -q "WATCHDOG SMOKE: PASSED" "$LAST_OUT"; then
    fail "run-watchdog.sh --once did not print WATCHDOG SMOKE: PASSED"
    cat "$LAST_OUT" >&2
    return 1
  fi
  pass "clean autodiscovery exits 0 with WATCHDOG SMOKE: PASSED"
}

test_autodiscovery_mktemp_failure_fails_watchdog_smoke() {
  log "TEST 4: autodiscovery scratch mktemp failure must fail run-watchdog --once"
  setup_fixture "case_mktemp"
  local case_dir="$TEST_DIR/case_mktemp"
  cat > "$case_dir/bin/mktemp" <<EOF
#!/usr/bin/env bash
count_file="$case_dir/mktemp.count"
n=0
if [ -f "\$count_file" ]; then
  n=\$(cat "\$count_file")
fi
n=\$((n + 1))
printf '%s\n' "\$n" > "\$count_file"
if [ "\$n" -eq 2 ]; then
  exit 1
fi
exec "$REAL_MKTEMP" "\$@"
EOF
  chmod +x "$case_dir/bin/mktemp"

  run_watchdog_case "case_mktemp" ""

  if [ "$LAST_RC" -eq 0 ]; then
    fail "run-watchdog.sh --once exited 0 on discovery_file mktemp failure"
    cat "$LAST_OUT" >&2
    return 1
  fi
  if grep -q "WATCHDOG SMOKE: PASSED" "$LAST_OUT"; then
    fail "run-watchdog.sh --once printed WATCHDOG SMOKE: PASSED on mktemp failure"
    cat "$LAST_OUT" >&2
    return 1
  fi
  if ! grep -q "WATCHDOG SMOKE: FAILED" "$LAST_OUT"; then
    fail "run-watchdog.sh --once did not print WATCHDOG SMOKE: FAILED on mktemp failure"
    cat "$LAST_OUT" >&2
    return 1
  fi
  if ! grep -q "ERROR: cannot create autodiscovery scratch file" "$LAST_LOG"; then
    fail "FLEET-BACKUP.log missing mktemp failure error line"
    cat "$LAST_LOG" >&2
    return 1
  fi
  pass "autodiscovery mktemp failure fails closed with WATCHDOG SMOKE: FAILED"
}

test_autodiscovery_timeout_passes_kill_escalation() {
  log "TEST 5: autodiscovery timeout invocation includes -k kill escalation"
  setup_fixture "case_kflag"
  run_watchdog_case "case_kflag" "0"

  if [ ! -f "$LAST_TIMEOUT_LOG" ] || ! grep -q -- " -k \|^-k " "$LAST_TIMEOUT_LOG"; then
    fail "timeout call for discover_repos did not include -k kill escalation"
    [ -f "$LAST_TIMEOUT_LOG" ] && cat "$LAST_TIMEOUT_LOG" >&2
    return 1
  fi
  pass "discover_repos timeout passes -k kill escalation"
}

test_autodiscovery_real_timeout_reaps_sigterm_ignorer() {
  log "TEST 6: real timeout -k reaps SIGTERM-ignoring discovery child before 8s sleep completes"
  if ! command -v timeout >/dev/null 2>&1; then
    fail "timeout command prerequisite missing"
    return 1
  fi
  setup_fixture "case_real_kill"
  local case_dir="$TEST_DIR/case_real_kill"
  local hang_pid_file="$case_dir/hang.pid"
  mkdir -p "$case_dir/home/hang-repo/.git"
  cat > "$case_dir/bin/git" <<EOF
#!/usr/bin/env bash
if [[ "\${PWD##*/}" = "hang-repo" ]]; then
  trap '' TERM
  printf '%s\n' "\$\$" > "$hang_pid_file"
  exec sleep 8
fi
exec "$REAL_GIT" "\$@"
EOF
  chmod +x "$case_dir/bin/git"

  local t0 t1 elapsed rc=0 hang_pid=""
  t0=$(date +%s)
  PATH="$case_dir/bin:$PATH" HOME="$case_dir/home" AESOP_ROOT="$case_dir/aesop-fixture" \
    CONDUCTOR_ROOT="$case_dir/conductor-fixture" AESOP_STATE_ROOT="$case_dir/aesop-fixture/state" \
    AUTODISCOVERY_TIMEOUT=1 AUTODISCOVERY_KILL_AFTER=1 \
    bash "$case_dir/aesop-fixture/daemons/run-watchdog.sh" --once > "$case_dir/watchdog.out" 2>&1 || rc=$?
  t1=$(date +%s)
  elapsed=$((t1 - t0))

  if [ ! -s "$hang_pid_file" ]; then
    fail "SIGTERM-ignoring child never started ($hang_pid_file missing or empty)"
    cat "$case_dir/watchdog.out" >&2
    return 1
  fi
  hang_pid="$(cat "$hang_pid_file")"
  if kill -0 "$hang_pid" 2>/dev/null; then
    fail "SIGTERM-ignoring child PID $hang_pid still alive after watchdog returned"
    kill -KILL "$hang_pid" 2>/dev/null || true
    return 1
  fi
  if [ "$rc" -eq 0 ] || ! grep -q "WATCHDOG SMOKE: FAILED" "$case_dir/watchdog.out"; then
    fail "real timeout did not fail closed (rc=$rc)"
    cat "$case_dir/watchdog.out" >&2
    return 1
  fi
  if [ "$elapsed" -ge 6 ]; then
    fail "timeout did not kill SIGTERM-ignoring child promptly (elapsed=${elapsed}s >= 6s)"
    return 1
  fi
  pass "real timeout -k reaps SIGTERM-ignoring child PID $hang_pid in ${elapsed}s (<6s)"
}

test_autodiscovery_mktemp_failure_preserves_blocked_marker() {
  log "TEST 7: autodiscovery mktemp failure must preserve existing .watchdog-blocked marker"
  setup_fixture "case_mktemp_marker"
  local case_dir="$TEST_DIR/case_mktemp_marker"
  local marker="$case_dir/conductor-fixture/state/.watchdog-blocked"
  printf 'previously-blocked-repo\n' > "$marker"
  cat > "$case_dir/bin/mktemp" <<EOF
#!/usr/bin/env bash
count_file="$case_dir/mktemp.count"
n=0
if [ -f "\$count_file" ]; then
  n=\$(cat "\$count_file")
fi
n=\$((n + 1))
printf '%s\n' "\$n" > "\$count_file"
if [ "\$n" -eq 2 ]; then
  exit 1
fi
exec "$REAL_MKTEMP" "\$@"
EOF
  chmod +x "$case_dir/bin/mktemp"

  run_watchdog_case "case_mktemp_marker" ""

  if [ "$LAST_RC" -eq 0 ]; then
    fail "run-watchdog.sh --once exited 0 on discovery_file mktemp failure with existing marker"
    cat "$LAST_OUT" >&2
    return 1
  fi
  if [ ! -f "$marker" ] || ! grep -qx "previously-blocked-repo" "$marker"; then
    fail "existing .watchdog-blocked marker was cleared or altered on mktemp failure"
    return 1
  fi
  pass "autodiscovery mktemp failure preserves existing .watchdog-blocked marker"
}

test_autodiscovery_exit_127_preserves_blocked_marker() {
  log "TEST 8: autodiscovery exit 127 must preserve existing .watchdog-blocked marker"
  setup_fixture "case127_marker"
  local marker="$TEST_DIR/case127_marker/conductor-fixture/state/.watchdog-blocked"
  printf 'previously-blocked-repo\n' > "$marker"

  run_watchdog_case "case127_marker" "127"

  if [ "$LAST_RC" -eq 0 ]; then
    fail "run-watchdog.sh --once exited 0 on discover_repos exit 127 with existing marker"
    cat "$LAST_OUT" >&2
    return 1
  fi
  if [ ! -f "$marker" ] || ! grep -qx "previously-blocked-repo" "$marker"; then
    fail "existing .watchdog-blocked marker was cleared or altered on discover_repos failure"
    return 1
  fi
  pass "autodiscovery failure preserves existing .watchdog-blocked marker"
}

test_autodiscovery_exit_127_fails_watchdog_smoke
test_autodiscovery_timeout_124_fails_watchdog_smoke
test_autodiscovery_success_still_passes_watchdog_smoke
test_autodiscovery_mktemp_failure_fails_watchdog_smoke
test_autodiscovery_timeout_passes_kill_escalation
test_autodiscovery_real_timeout_reaps_sigterm_ignorer
test_autodiscovery_mktemp_failure_preserves_blocked_marker
test_autodiscovery_exit_127_preserves_blocked_marker

echo "Summary: $PASSED passed, $FAILED failed"
[ "$FAILED" -eq 0 ]
