#!/usr/bin/env bash
set -uo pipefail

# Timeout, BusyBox fallback, signal-trap ordering, and bounded post-SIGKILL reap tests
# for daemons/backup-fleet.sh autodiscovery.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_DIR="$(mktemp -d "${TMPDIR:-/tmp}/aesop-wd-disc-to-XXXXXX")" || {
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

write_busybox_timeout_stub() {
  local stub_path="$1"
  cat > "$stub_path" <<EOF
#!/usr/bin/env bash
for a in "\$@"; do
  if [ "\$a" = "-k" ]; then
    echo "timeout: unrecognized option '-k'" >&2
    exit 1
  fi
done
exec "$REAL_TIMEOUT" "\$@"
EOF
  chmod +x "$stub_path"
}

write_sigterm_ignoring_git_stub() {
  local stub_path="$1"
  local pid_file="$2"
  cat > "$stub_path" <<EOF
#!/usr/bin/env bash
if [[ "\${PWD##*/}" = "hang-repo" ]]; then
  trap '' TERM
  printf '%s\n' "\$\$" > "$pid_file"
  exec sleep 8
fi
exec "$REAL_GIT" "\$@"
EOF
  chmod +x "$stub_path"
}

test_autodiscovery_timeout_passes_kill_escalation() {
  log "TEST 1: autodiscovery timeout invocation includes -k kill escalation"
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
  log "TEST 2: real timeout -k reaps SIGTERM-ignoring discovery child before 8s sleep completes"
  setup_fixture "case_real_kill"
  local case_dir="$TEST_DIR/case_real_kill"
  local hang_pid_file="$case_dir/hang.pid"
  mkdir -p "$case_dir/home/hang-repo/.git"
  write_sigterm_ignoring_git_stub "$case_dir/bin/git" "$hang_pid_file"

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
    return 1
  fi
  if [ "$elapsed" -ge 6 ]; then
    fail "timeout did not kill SIGTERM-ignoring child promptly (elapsed=${elapsed}s >= 6s)"
    return 1
  fi
  pass "real timeout -k reaps SIGTERM-ignoring child PID $hang_pid in ${elapsed}s (<6s)"
}

test_autodiscovery_kill_after_leading_zero_decimal() {
  log "TEST 3: AUTODISCOVERY_KILL_AFTER=08 must be treated as base-10, not invalid octal"
  setup_fixture "case_octal08"
  AUTODISCOVERY_KILL_AFTER="08" run_watchdog_case "case_octal08" "0"

  if [ "$LAST_RC" -ne 0 ] || ! grep -q "WATCHDOG SMOKE: PASSED" "$LAST_OUT"; then
    fail "run-watchdog.sh --once failed with AUTODISCOVERY_KILL_AFTER=08 (rc=$LAST_RC)"
    cat "$LAST_OUT" >&2
    return 1
  fi
  if grep -qi "value too great for base" "$LAST_OUT" "$LAST_LOG" 2>/dev/null; then
    fail "octal arithmetic error appeared for AUTODISCOVERY_KILL_AFTER=08"
    return 1
  fi
  pass "AUTODISCOVERY_KILL_AFTER=08 parsed as decimal 8 without octal crash"
}

test_autodiscovery_busybox_timeout_without_k_flag() {
  log "TEST 4: BusyBox-style timeout rejecting -k still runs autodiscovery and reaps TERM-ignoring child"
  setup_fixture "case_busybox_ok"
  local ok_dir="$TEST_DIR/case_busybox_ok"
  write_busybox_timeout_stub "$ok_dir/bin/timeout"

  local ok_rc=0
  PATH="$ok_dir/bin:$PATH" HOME="$ok_dir/home" AESOP_ROOT="$ok_dir/aesop-fixture" \
    CONDUCTOR_ROOT="$ok_dir/conductor-fixture" AESOP_STATE_ROOT="$ok_dir/aesop-fixture/state" \
    AUTODISCOVERY_TIMEOUT=5 AUTODISCOVERY_KILL_AFTER=1 \
    bash "$ok_dir/aesop-fixture/daemons/run-watchdog.sh" --once > "$ok_dir/watchdog.out" 2>&1 || ok_rc=$?
  if [ "$ok_rc" -ne 0 ] || ! grep -q "WATCHDOG SMOKE: PASSED" "$ok_dir/watchdog.out"; then
    fail "clean autodiscovery failed under BusyBox timeout without -k (rc=$ok_rc)"
    return 1
  fi

  setup_fixture "case_busybox_hang"
  local hang_dir="$TEST_DIR/case_busybox_hang"
  local hang_pid_file="$hang_dir/hang.pid"
  mkdir -p "$hang_dir/home/hang-repo/.git"
  write_busybox_timeout_stub "$hang_dir/bin/timeout"
  write_sigterm_ignoring_git_stub "$hang_dir/bin/git" "$hang_pid_file"

  local t0 t1 elapsed rc=0 hang_pid=""
  t0=$(date +%s)
  PATH="$hang_dir/bin:$PATH" HOME="$hang_dir/home" AESOP_ROOT="$hang_dir/aesop-fixture" \
    CONDUCTOR_ROOT="$hang_dir/conductor-fixture" AESOP_STATE_ROOT="$hang_dir/aesop-fixture/state" \
    AUTODISCOVERY_TIMEOUT=1 AUTODISCOVERY_KILL_AFTER=1 \
    bash "$hang_dir/aesop-fixture/daemons/run-watchdog.sh" --once > "$hang_dir/watchdog.out" 2>&1 || rc=$?
  t1=$(date +%s)
  elapsed=$((t1 - t0))

  hang_pid="$(cat "$hang_pid_file" 2>/dev/null || true)"
  [ -n "$hang_pid" ] && ! kill -0 "$hang_pid" 2>/dev/null || { fail "BusyBox leaked child"; kill -KILL "$hang_pid" 2>/dev/null || true; return 1; }
  [ "$rc" -ne 0 ] && grep -q "WATCHDOG SMOKE: FAILED" "$hang_dir/watchdog.out" || { fail "BusyBox hang did not fail closed"; return 1; }
  [ "$elapsed" -lt 6 ] || { fail "BusyBox escalation took ${elapsed}s >= 6s"; return 1; }
  pass "BusyBox timeout without -k completes clean pass and reaps hang PID $hang_pid in ${elapsed}s"
}

test_autodiscovery_early_term_trap_installed_before_fork() {
  log "TEST 5: TERM/INT trap must be installed before discover_repos background fork"
  setup_fixture "case_trap_order"
  run_watchdog_case "case_trap_order" "0"

  if [ ! -f "$LAST_TIMEOUT_LOG" ] || ! awk '
    /trap[[:space:]]/ && !seen_trap { seen_trap=NR }
    /discover_repos[[:space:]]+"\$1"/ && !seen_fork { seen_fork=NR }
    END { exit !(seen_trap > 0 && seen_fork > 0 && seen_trap < seen_fork) }
  ' "$LAST_TIMEOUT_LOG"; then
    fail "discover_repos & was forked before TERM/INT trap was installed"
    return 1
  fi

  local race_dir="$TEST_DIR/case_trap_race"
  setup_fixture "case_trap_race"
  local hang_pid_file="$race_dir/hang.pid"
  mkdir -p "$race_dir/home/hang-repo/.git"
  write_sigterm_ignoring_git_stub "$race_dir/bin/git" "$hang_pid_file"
  cat > "$race_dir/bin/timeout" <<EOF
#!/usr/bin/env bash
while [ \$# -gt 0 ]; do
  case "\$1" in -k) shift 2 ;; [0-9]*) shift ;; *) break ;; esac
done
if [ "\$1" = "bash" ] && [ "\$2" = "-c" ] && [[ "\$3" == *discover_repos* ]]; then
  "\$@" &
  sub=\$!
  for _ in \$(seq 1 40); do [ -s "$hang_pid_file" ] && break; sleep 0.05; done
  kill -TERM "\$sub" 2>/dev/null || true
  wait "\$sub" 2>/dev/null
  exit \$?
fi
exec "$REAL_TIMEOUT" "\$@"
EOF
  chmod +x "$race_dir/bin/timeout"

  local t0 t1 elapsed rc=0 hang_pid=""
  t0=$(date +%s)
  PATH="$race_dir/bin:$PATH" HOME="$race_dir/home" AESOP_ROOT="$race_dir/aesop-fixture" \
    CONDUCTOR_ROOT="$race_dir/conductor-fixture" AESOP_STATE_ROOT="$race_dir/aesop-fixture/state" \
    AUTODISCOVERY_TIMEOUT=5 AUTODISCOVERY_KILL_AFTER=1 \
    bash "$race_dir/aesop-fixture/daemons/run-watchdog.sh" --once > "$race_dir/watchdog.out" 2>&1 || rc=$?
  t1=$(date +%s)
  elapsed=$((t1 - t0))
  hang_pid="$(cat "$hang_pid_file" 2>/dev/null || true)"
  [ -n "$hang_pid" ] && ! kill -0 "$hang_pid" 2>/dev/null || { fail "early TERM leaked child"; kill -KILL "$hang_pid" 2>/dev/null || true; return 1; }
  [ "$rc" -ne 0 ] && grep -q "WATCHDOG SMOKE: FAILED" "$race_dir/watchdog.out" && [ "$elapsed" -lt 6 ] || { fail "early TERM race check failed"; return 1; }
  pass "TERM/INT trap is installed before fork and reaps child PID $hang_pid cleanly"
}

test_autodiscovery_post_sigkill_wait_is_bounded() {
  log "TEST 6: post-SIGKILL wait loop stays bounded when an unreaped zombie keeps kill -0 returning 0"
  setup_fixture "case_zombie_wait"
  local z_dir="$TEST_DIR/case_zombie_wait"
  local hang_pid_file="$z_dir/hang.pid"
  local kill_marker="$z_dir/sigkill.sent"
  mkdir -p "$z_dir/home/hang-repo/.git"
  write_sigterm_ignoring_git_stub "$z_dir/bin/git" "$hang_pid_file"

  cat > "$z_dir/bin/timeout" <<EOF
#!/usr/bin/env bash
for a in "\$@"; do
  if [ "\$a" = "-k" ]; then
    echo "timeout: unrecognized option '-k'" >&2
    exit 1
  fi
done
if [ "\$#" -ge 4 ] && [ "\$2" = "bash" ] && [ "\$3" = "-c" ] && [[ "\$4" == *discover_repos* ]]; then
  wrapper='kill() { local a="" probe=0 sigk=0; for a in "\$@"; do case "\$a" in -0) probe=1 ;; -KILL|-9) sigk=1 ;; esac; done; if [ "\$sigk" -eq 1 ]; then : > "'"$kill_marker"'"; builtin kill "\$@"; return \$?; fi; if [ "\$probe" -eq 1 ] && [ -f "'"$kill_marker"'" ]; then return 0; fi; builtin kill "\$@"; }'$'\n'
  dur="\$1"; shift 3
  script="\$wrapper\$1"; shift
  exec "$REAL_TIMEOUT" "\$dur" bash -c "\$script" "\$@"
fi
exec "$REAL_TIMEOUT" "\$@"
EOF
  chmod +x "$z_dir/bin/timeout"

  local t0 t1 elapsed rc=0 hang_pid=""
  t0=$(date +%s)
  PATH="$z_dir/bin:$PATH" HOME="$z_dir/home" AESOP_ROOT="$z_dir/aesop-fixture" \
    CONDUCTOR_ROOT="$z_dir/conductor-fixture" AESOP_STATE_ROOT="$z_dir/aesop-fixture/state" \
    AUTODISCOVERY_TIMEOUT=1 AUTODISCOVERY_KILL_AFTER=1 \
    "$REAL_TIMEOUT" -k 1 8 bash "$z_dir/aesop-fixture/daemons/run-watchdog.sh" --once > "$z_dir/watchdog.out" 2>&1 || rc=$?
  t1=$(date +%s)
  elapsed=$((t1 - t0))

  hang_pid="$(cat "$hang_pid_file" 2>/dev/null || true)"
  [ -n "$hang_pid" ] && kill -KILL "$hang_pid" 2>/dev/null || true
  if [ ! -f "$kill_marker" ]; then
    fail "SIGKILL was never sent in unreaped-zombie test"
    return 1
  fi
  if [ "$rc" -eq 0 ] || ! grep -q "WATCHDOG SMOKE: FAILED" "$z_dir/watchdog.out"; then
    fail "watchdog hung or failed to report FAILED cycle after bounded post-SIGKILL wait (rc=$rc, elapsed=${elapsed}s)"
    cat "$z_dir/watchdog.out" >&2
    return 1
  fi
  if [ "$elapsed" -ge 7 ]; then
    fail "post-SIGKILL wait exceeded bound (elapsed=${elapsed}s >= 7s)"
    return 1
  fi
  pass "post-SIGKILL wait is bounded despite persistent kill -0 (elapsed=${elapsed}s)"
}

test_autodiscovery_term_zombie_is_reaped() {
  log "TEST 7: TERM-responsive discovery must be reaped even when kill -0 still succeeds"
  setup_fixture "case_term_zombie"
  local z_dir="$TEST_DIR/case_term_zombie"
  mkdir -p "$z_dir/home/hang-repo/.git"
  printf '%s\n' '#!/usr/bin/env bash' 'exec sleep 8' > "$z_dir/bin/git"
  chmod +x "$z_dir/bin/git"

  # Model a zombie leader alongside the real process table. Keep all live
  # members visible so the wrapper must still let the group finish.
  (
    kill() {
      case "$1" in
        -TERM) zombie_pid="$child_pid" ;;
        -0) [ -z "${zombie_pid:-}" ] || return 0 ;;
        -KILL) touch "$TRACE_DIR/escalated" ;;
      esac
      builtin kill "$@"
    }
    ps() {
      command ps "$@" 2>/dev/null || true
      [ -z "${zombie_pid:-}" ] || printf '%s %s Z\n' "$zombie_pid" "$zombie_pid"
    }
    wait() {
      local rc=0
      builtin wait "$@" || rc=$?
      if [ -n "${zombie_pid:-}" ] && [ "$1" = "$zombie_pid" ]; then
        touch "$TRACE_DIR/reaped"
      fi
      return "$rc"
    }
    export -f kill ps wait
    export TRACE_DIR="$z_dir"
    AUTODISCOVERY_TIMEOUT=1 AUTODISCOVERY_KILL_AFTER=1 run_watchdog_case case_term_zombie ""
    [ "$LAST_RC" -ne 0 ] && grep -q "autodiscovery timed out after 1s" "$LAST_LOG"
  ) || { fail "TERM-responsive discovery lost the timeout (124) result"; return 1; }
  if [ -f "$z_dir/escalated" ] || [ ! -f "$z_dir/reaped" ]; then
    fail "TERM-responsive discovery was escalated or left unreaped"
    return 1
  fi
  pass "TERM-responsive discovery is reaped without SIGKILL and reports timeout 124"
}

test_autodiscovery_timeout_passes_kill_escalation
test_autodiscovery_real_timeout_reaps_sigterm_ignorer
test_autodiscovery_kill_after_leading_zero_decimal
test_autodiscovery_busybox_timeout_without_k_flag
test_autodiscovery_early_term_trap_installed_before_fork
test_autodiscovery_post_sigkill_wait_is_bounded
test_autodiscovery_term_zombie_is_reaped

echo "Summary: $PASSED passed, $FAILED failed"
[ "$FAILED" -eq 0 ]
