#!/usr/bin/env bash
# Guards for the shell tests added with the PS1 checker (ACR P1s):
#  1. a failed mktemp aborts tests/test-check-ps1-syntax.sh before any fixture rm/mkdir runs;
#  2. tests/test-eod-sweep-no-powershell.sh fails closed when its target cannot be read.
# Hermetic: fake mktemp/rm/mkdir binaries sit first on PATH, so nothing real is created or removed.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
INNER_CHECK_TEST="$REPO_ROOT/tests/test-check-ps1-syntax.sh"
EOD_SWEEP="$REPO_ROOT/tests/test-eod-sweep-no-powershell.sh"
GUARD_TIMEOUT="${CHECK_TEST_TIMEOUT:-120}"

TMP_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/check-ps1-guards-test.XXXXXX")" || {
  printf 'FAIL: mktemp could not create a scratch root\n' >&2
  exit 1
}
case "$TMP_ROOT" in
  ''|/) printf 'FAIL: refusing unsafe scratch root: %s\n' "$TMP_ROOT" >&2; exit 1 ;;
esac
trap 'rm -rf "$TMP_ROOT"' EXIT

passed=0
failed=0

record_result() {
  if [ "$1" -eq 0 ]; then
    passed=$((passed + 1))
  else
    failed=$((failed + 1))
  fi
}

printf '\n=== Test 1: a failed mktemp aborts test-check-ps1-syntax.sh before any fixture rm/mkdir ===\n'
(
  fakebin="$TMP_ROOT/mktemp-bin"
  calls="$TMP_ROOT/fixture-calls.log"
  mkdir -p "$fakebin"
  : > "$calls"
  printf '#!/bin/sh\nexit 1\n' > "$fakebin/mktemp"
  printf '#!/bin/sh\necho "rm $*" >> "%s"\nexit 0\n' "$calls" > "$fakebin/rm"
  printf '#!/bin/sh\necho "mkdir $*" >> "%s"\nexit 1\n' "$calls" > "$fakebin/mkdir"
  chmod +x "$fakebin/mktemp" "$fakebin/rm" "$fakebin/mkdir"

  out=$(timeout "$GUARD_TIMEOUT" env PATH="$fakebin:$PATH" bash "$INNER_CHECK_TEST" 2>&1)
  rc=$?
  [ "$rc" -ne 124 ] || { printf 'FAIL: inner test exceeded the deadline:\n%s\n' "$out"; exit 1; }
  [ "$rc" -ne 0 ] || { printf 'FAIL: mktemp failure was ignored (rc=0):\n%s\n' "$out"; exit 1; }
  if [ -s "$calls" ]; then
    printf 'FAIL: fixture rm/mkdir ran after mktemp failed:\n'
    cat "$calls"
    exit 1
  fi
  printf 'PASS: mktemp failure aborts before fixture cleanup or creation\n'
)
record_result $?

printf '\n=== Test 2: eod-sweep PowerShell scan fails closed when its target is missing ===\n'
(
  [ -f "$EOD_SWEEP" ] || { printf 'FAIL: %s does not exist\n' "$EOD_SWEEP"; exit 1; }
  scratch="$TMP_ROOT/eod-missing"
  mkdir -p "$scratch/tests"
  cp "$EOD_SWEEP" "$scratch/tests/test-eod-sweep-no-powershell.sh"
  out=$(timeout "$GUARD_TIMEOUT" bash "$scratch/tests/test-eod-sweep-no-powershell.sh" 2>&1)
  rc=$?
  [ "$rc" -ne 124 ] || { printf 'FAIL: eod sweep exceeded the deadline\n'; exit 1; }
  [ "$rc" -ne 0 ] || { printf 'FAIL: eod sweep passed with its target missing (rc=0): %s\n' "$out"; exit 1; }
  if printf '%s\n' "$out" | grep -q "^PASS:"; then
    printf 'FAIL: eod sweep reported PASS with an unreadable target: %s\n' "$out"; exit 1
  fi
  printf 'PASS: eod sweep fails closed on an unreadable target\n'
)
record_result $?

printf '\n=== Summary: %d passed, %d failed ===\n' "$passed" "$failed"
[ "$failed" -eq 0 ]
