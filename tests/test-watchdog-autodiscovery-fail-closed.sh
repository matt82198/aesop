#!/usr/bin/env bash
set -uo pipefail

# Behavioral regression test: when autodiscovery (discover_repos) fails or
# times out in daemons/backup-fleet.sh, the cycle must fail closed (exit 1,
# no end heartbeat) so daemons/run-watchdog.sh --once prints
# "WATCHDOG SMOKE: FAILED", never "WATCHDOG SMOKE: PASSED".

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_DIR="$(mktemp -d "${TMPDIR:-/tmp}/aesop-wd-disc-fc-XXXXXX")"
PASSED=0
FAILED=0

guard_fixture_path() {
  local p="$1"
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
  rm -rf "$TEST_DIR" 2>/dev/null || true
}
trap cleanup EXIT

log()  { echo "[TEST] $*"; }
fail() { echo "FAIL: $*" >&2; ((FAILED++)); }
pass() { echo "PASS: $*"; ((PASSED++)); }

REAL_TIMEOUT="$(command -v timeout)"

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
  if [[ "\$arg" == *discover_repos* ]] && [ -n "\${STUB_DISCOVER_EXIT:-}" ]; then
    exit "\$STUB_DISCOVER_EXIT"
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
    bash "$aesop_root/daemons/run-watchdog.sh" --once > "$out_file" 2>&1 || rc=$?

  LAST_RC=$rc
  LAST_OUT="$out_file"
  LAST_HB="$conductor_root/state/.watchdog-heartbeat"
  LAST_LOG="$aesop_root/state/FLEET-BACKUP.log"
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
  # Simulate clean discover_repos (0) via stub when testing against pre-#1566 base
  # OR real discover_repos if function is wrapped; pass empty STUB_DISCOVER_EXIT=0
  # only if discover_repos itself would exit 127 without #1566. Here we stub 0
  # when testing the fail-closed handler cleanly.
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

test_autodiscovery_exit_127_fails_watchdog_smoke
test_autodiscovery_timeout_124_fails_watchdog_smoke
test_autodiscovery_success_still_passes_watchdog_smoke

echo "Summary: $PASSED passed, $FAILED failed"
[ "$FAILED" -eq 0 ]
