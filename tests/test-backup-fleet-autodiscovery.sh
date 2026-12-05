#!/usr/bin/env bash
set -uo pipefail

# Behavioral regression test: backup-fleet.sh autodiscovery fallback must run
# discover_repos under `timeout` via bash -c (with its helper functions exported)
# rather than invoking the shell function name directly (which exits 127).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_FLEET_SCRIPT="$SCRIPT_DIR/daemons/backup-fleet.sh"

TEST_DIR="${TMPDIR:-/tmp}/aesop-autodiscovery-$$"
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
      echo "GUARD: fixture path resolves under the LIVE conductor3 root: $p" >&2; exit 2 ;;
  esac
}

cleanup() {
  rm -rf "$TEST_DIR" 2>/dev/null || true
}
trap cleanup EXIT

log()  { echo "[TEST] $*"; }
fail() { echo "FAIL: $*" >&2; ((FAILED++)); }
pass() { echo "PASS: $*"; ((PASSED++)); }

test_autodiscovery_discovers_touched_repo_under_timeout() {
  log "TEST 1: empty repos config triggers autodiscovery and finds touched repo"
  rm -rf "$TEST_DIR"
  mkdir -p "$TEST_DIR"

  local fake_home="$TEST_DIR/home"
  local aesop_root="$TEST_DIR/aesop-fixture"
  local conductor_root="$TEST_DIR/conductor-fixture"
  local bare_origin="$TEST_DIR/origin-demo.git"
  local demo_repo="$fake_home/demo-repo"

  guard_fixture_path "$fake_home"
  guard_fixture_path "$aesop_root"
  guard_fixture_path "$conductor_root"

  mkdir -p "$fake_home" "$aesop_root/state" "$aesop_root/tools" "$conductor_root/state"
  cp "$SCRIPT_DIR/tools/secret_scan.py" "$aesop_root/tools/secret_scan.py"
  echo '{"repos": []}' > "$aesop_root/aesop.config.json"

  git init --bare -q "$bare_origin"
  git init -q "$demo_repo"
  (
    cd "$demo_repo" || exit 1
    git config user.name "Test"
    git config user.email "test@example.com"
    echo "init" > README.md
    git add README.md
    git commit -q -m "init"
    git remote add origin "$bare_origin"
    git push -q -u origin HEAD:main
    echo "dirty" > dirty.txt
  )

  HOME="$fake_home" AESOP_ROOT="$aesop_root" CONDUCTOR_ROOT="$conductor_root" \
    bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/run.out" 2>&1
  local rc=$?

  if [ "$rc" -ne 0 ]; then
    fail "backup-fleet.sh exited $rc (expected 0)"
    cat "$aesop_root/state/FLEET-BACKUP.log" >&2 || true
    return 1
  fi

  if grep -q "autodiscovery failed" "$aesop_root/state/FLEET-BACKUP.log"; then
    fail "FLEET-BACKUP.log recorded autodiscovery failure"
    cat "$aesop_root/state/FLEET-BACKUP.log" >&2
    return 1
  fi

  if ! grep -q '"repo":"demo-repo"' "$aesop_root/state/.watchdog-repos.json"; then
    fail ".watchdog-repos.json did not record discovered repo demo-repo"
    cat "$aesop_root/state/.watchdog-repos.json" >&2 || true
    cat "$aesop_root/state/FLEET-BACKUP.log" >&2 || true
    return 1
  fi

  pass "autodiscovery discovered and processed demo-repo without exit 127"
}

test_autodiscovery_discovers_touched_repo_under_timeout

echo "Summary: $PASSED passed, $FAILED failed"
[ "$FAILED" -eq 0 ]
