#!/usr/bin/env bash
# Narrow tests for the linux-shape gate's stdin wiring and return-code handling in
# hooks/pre-push-policy.sh. Runs in seconds (the full tests/test_pre_push_policy.sh is far
# slower). Each case builds its own fixture clone; nothing reaches a real remote.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOOK_SCRIPT="$REPO_ROOT/hooks/pre-push-policy.sh"
readonly ZERO_SHA=0000000000000000000000000000000000000000

TMPDIR="${TMPDIR:-/tmp}"
TEST_ROOT="$TMPDIR/linux_shape_main_$$"
trap 'rm -rf "$TEST_ROOT"' EXIT
mkdir -p "$TEST_ROOT"
# Run from outside any aesop checkout so resolve_aesop_root uses each fixture's AESOP_ROOT.
cd "$TEST_ROOT" || exit 1

# Sourcing defines the hook functions only; its main() is guarded by BASH_SOURCE.
# shellcheck source=../hooks/pre-push-policy.sh
source "$HOOK_SCRIPT"

test_passed=0
test_failed=0

# record <rc> <label>: counts one case. rc 0 = pass.
record() {
  if [ "$1" -eq 0 ]; then
    test_passed=$((test_passed + 1))
  else
    test_failed=$((test_failed + 1))
    printf 'FAIL: %s\n' "$2"
  fi
}

# shape_fixture <name>: origin/main carries a stub linux_shape_check.py that appends its argv
# to FX_MARKER. The clone is on feature/test, one commit touching tests/x.test.mjs.
# Sets FX_CLONE, FX_MARKER, FX_LOCAL (pushed tip), FX_REMOTE (origin/main).
shape_fixture() {
  local name="$1" origin="$TEST_ROOT/$1.origin"
  FX_CLONE="$TEST_ROOT/$name"
  FX_MARKER="$TEST_ROOT/$name.invoked"
  rm -rf "$origin" "$FX_CLONE"
  mkdir -p "$origin/tools"
  # Python must get a Windows-form path (a /tmp path is not openable by the Windows interpreter).
  local marker_for_py="$FX_MARKER"
  command -v cygpath >/dev/null 2>&1 && marker_for_py=$(cygpath -m "$FX_MARKER")
  printf 'import sys\nopen("%s", "a").write(" ".join(sys.argv[1:]) + "\\n")\n' "$marker_for_py" > "$origin/tools/linux_shape_check.py"
  printf 'base\n' > "$origin/README.md"
  git -C "$origin" init -q -b main
  git -C "$origin" add -A
  git -C "$origin" -c user.email=t@example.com -c user.name=t -c core.autocrlf=false commit -q -m base
  git clone -q "$origin" "$FX_CLONE" 2>/dev/null
  git -C "$FX_CLONE" config user.email t@example.com
  git -C "$FX_CLONE" config user.name t
  git -C "$FX_CLONE" config core.autocrlf false
  git -C "$FX_CLONE" checkout -q -b feature/test
  mkdir -p "$FX_CLONE/tests" "$FX_CLONE/state"
  printf 'export default 1;\n' > "$FX_CLONE/tests/x.test.mjs"
  git -C "$FX_CLONE" add -A
  git -C "$FX_CLONE" -c user.email=t@example.com -c user.name=t commit -q -m shape
  FX_LOCAL=$(git -C "$FX_CLONE" rev-parse HEAD)
  FX_REMOTE=$(git -C "$FX_CLONE" rev-parse origin/main)
  export AESOP_ROOT="$FX_CLONE"
}

# MAIN_STUB_GATES: every gate in main() EXCEPT linux-shape, stubbed to return 0 so a case
# exercises only the wiring under test.
MAIN_STUB_GATES="check_gate_tamper check_secret_scan check_import_resolution check_conflict_markers check_symbol_survival check_tracker_guard check_claudemd_sync check_gen_tool_index check_machinery_map_symbols check_metrics check_claudemd_headroom check_test_suite_count check_pyflakes_ratchet check_inprocess_http_timeout check_subprocess_guard_ratchet check_encoding_lint check_test_coverage check_generated_paths check_generated_regen check_emit_receipt ensure_merge_drivers check_installed_hook_sync"

# run_main_with_stubs <stdin>: drives the REAL main() with <stdin> as git's pre-push tuples.
run_main_with_stubs() {
  printf '%s' "$1" | bash -c '
    source "$1"
    for f in $2; do eval "$f() { return 0; }"; done
    main
  ' _ "$HOOK_SCRIPT" "$MAIN_STUB_GATES"
}

# audit_has <event>: 0 when the fixture audit log records <event> as an event.
audit_has() {
  grep -q "\"event\":\"$1\"" "$FX_CLONE/state/SECURITY-AUDIT.log" 2>/dev/null
}

# audit_blocked <reason>: 0 when the fixture audit log records a push_blocked with <reason>
# (log_block writes the reason field, not an event name).
audit_blocked() {
  grep -q "\"reason\":\"$1\"" "$FX_CLONE/state/SECURITY-AUDIT.log" 2>/dev/null
}

printf '\n=== Linux shape via main(): a push changing tests/*.test.mjs RUNS the checker with --range ===\n'
(
  shape_fixture main_wiring
  cd "$FX_CLONE" || exit 1
  tuples=$(printf 'refs/heads/feature/test %s refs/heads/feature/test %s\n' "$FX_LOCAL" "$FX_REMOTE")
  run_main_with_stubs "$tuples" >/dev/null 2>&1
  [ -s "$FX_MARKER" ] || { printf 'checker never ran (audit: %s)\n' "$(grep -h linux_shape "$FX_CLONE/state/SECURITY-AUDIT.log" 2>/dev/null | tail -n 1)"; exit 1; }
  grep -q -- '--range' "$FX_MARKER" || { printf 'checker ran without --range: %s\n' "$(cat "$FX_MARKER")"; exit 1; }
  ! audit_has linux_shape_skipped_delete_only || { printf 'real push logged as linux_shape_skipped_delete_only\n'; exit 1; }
)
record $? "main() wiring: linux-shape checker must run with --range on a real push"

printf '\n=== Linux shape rc 2 (delete-only push): keeps the skip and its event; checker not run ===\n'
(
  shape_fixture rc2_delete
  cd "$FX_CLONE" || exit 1
  printf 'refs/heads/feature/test %s refs/heads/feature/test %s\n' "$ZERO_SHA" "$FX_REMOTE" | check_linux_shape >/dev/null 2>&1 || exit 1
  audit_has linux_shape_skipped_delete_only || exit 1
  [ ! -e "$FX_MARKER" ] || exit 1
)
record $? "rc 2: delete-only push must return 0, log linux_shape_skipped_delete_only, not run the checker"

printf '\n=== Linux shape rc 1 (malformed tuple): BLOCKS ===\n'
(
  shape_fixture rc1_malformed
  cd "$FX_CLONE" || exit 1
  stderr_output=$( { printf 'refs/heads/feature/test %s\n' "$FX_LOCAL" | check_linux_shape >/dev/null; } 2>&1 ); rc=$?
  [ "$rc" -ne 0 ] || { printf 'malformed stdin returned 0\n'; exit 1; }
  printf '%s' "$stderr_output" | grep -q 'BLOCKED' || { printf 'no BLOCKED message: %s\n' "$stderr_output"; exit 1; }
  audit_blocked linux_shape_stdin_parse_failed || { printf 'no linux_shape_stdin_parse_failed audit event\n'; exit 1; }
  [ ! -e "$FX_MARKER" ] || exit 1
)
record $? "rc 1: malformed stdin must block the push with a message and an audit event"

printf '\n=== Linux shape rc 3 (no push tuples on stdin): BLOCKS with a no-tuples message ===\n'
(
  shape_fixture rc3_empty
  cd "$FX_CLONE" || exit 1
  stderr_output=$( { printf '' | check_linux_shape >/dev/null; } 2>&1 ); rc=$?
  [ "$rc" -ne 0 ] || { printf 'empty stdin returned 0 (gate would silently skip)\n'; exit 1; }
  printf '%s' "$stderr_output" | grep -q 'received no push tuples' || { printf 'missing no-tuples message: %s\n' "$stderr_output"; exit 1; }
  audit_blocked linux_shape_no_push_tuples || { printf 'no linux_shape_no_push_tuples audit event\n'; exit 1; }
  [ ! -e "$FX_MARKER" ] || exit 1
)
record $? "rc 3: empty stdin must block with the no-push-tuples message, never skip"

printf '\n=== Linux shape rc 0 with an empty range: BLOCKS (matches the import and secret gates) ===\n'
(
  shape_fixture rc0_empty
  cd "$FX_CLONE" || exit 1
  get_commit_range() { return 0; }
  printf 'refs/heads/feature/test %s refs/heads/feature/test %s\n' "$FX_LOCAL" "$FX_REMOTE" | check_linux_shape >/dev/null 2>&1; rc=$?
  [ "$rc" -ne 0 ] || { printf 'empty range with rc 0 returned 0\n'; exit 1; }
  audit_blocked linux_shape_stdin_parse_failed || { printf 'no linux_shape_stdin_parse_failed audit event\n'; exit 1; }
  [ ! -e "$FX_MARKER" ] || exit 1
)
record $? "rc 0 with empty range: must block, as the import and secret gates do"

printf '\n=== Linux shape via main(): a two-ref push hands the checker BOTH ranges as separate --range args ===\n'
(
  shape_fixture multi_ref
  cd "$FX_CLONE" || exit 1
  remote_sha="$FX_REMOTE"
  # Second pushed ref: a different branch from origin/main, touching a different covered file.
  git -C "$FX_CLONE" checkout -q -b feature/other "$remote_sha"
  mkdir -p hooks && printf 'echo other\n' > hooks/other.sh
  git -C "$FX_CLONE" add -A
  git -C "$FX_CLONE" -c user.email=t@example.com -c user.name=t commit -q -m other
  other_sha=$(git -C "$FX_CLONE" rev-parse HEAD)
  tuples=$(printf 'refs/heads/feature/test %s refs/heads/feature/test %s\nrefs/heads/feature/other %s refs/heads/feature/other %s\n' \
    "$FX_LOCAL" "$remote_sha" "$other_sha" "$remote_sha")
  run_main_with_stubs "$tuples" >/dev/null 2>&1
  [ -s "$FX_MARKER" ] || { printf 'checker never ran for the two-ref push\n'; exit 1; }
  grep -q -- "--range $remote_sha..$FX_LOCAL" "$FX_MARKER" || { printf 'first ref range missing: %s\n' "$(cat "$FX_MARKER")"; exit 1; }
  grep -q -- "--range $remote_sha..$other_sha" "$FX_MARKER" || { printf 'second ref range missing: %s\n' "$(cat "$FX_MARKER")"; exit 1; }
)
record $? "two-ref push: the checker must receive every pushed range as its own --range"

# ---- Changed-file listing (tools/linux_shape_check.py get_changed_files) and the hook's probe ----
# py_native <path>: the Windows-form path for Python when running under Git Bash.
py_native() {
  if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi
}

# list_fixture <name>: origin/main holds hooks/r.sh, docs/x.txt and README.md. The clone sits on
# feature/test with no commits yet. Sets FX_CLONE; the range under test is origin/main..HEAD.
list_fixture() {
  local name="$1" origin="$TEST_ROOT/$1.origin"
  FX_CLONE="$TEST_ROOT/$name"
  rm -rf "$origin" "$FX_CLONE"
  mkdir -p "$origin/hooks" "$origin/docs"
  printf 'echo r\n' > "$origin/hooks/r.sh"
  printf 'x\n' > "$origin/docs/x.txt"
  printf 'base\n' > "$origin/README.md"
  git -C "$origin" init -q -b main
  git -C "$origin" add -A
  git -C "$origin" -c user.email=t@example.com -c user.name=t -c core.autocrlf=false commit -q -m base
  # autocrlf off at clone time: a global autocrlf=true would write CRLF files and the feature
  # commit would then "change" every base file.
  git -c core.autocrlf=false clone -q "$origin" "$FX_CLONE" 2>/dev/null
  git -C "$FX_CLONE" config user.email t@example.com
  git -C "$FX_CLONE" config user.name t
  git -C "$FX_CLONE" config core.autocrlf false
  git -C "$FX_CLONE" checkout -q -b feature/test
}

# commit_all <clone> <message>: git add -A, then commit on the clone.
commit_all() {
  git -C "$1" add -A
  git -C "$1" -c user.email=t@example.com -c user.name=t commit -q -m "$2"
}

# probe_listing <clone> <range>: prints "covered=<0|1> paths=<json>" using the checker's OWN
# listing (get_changed_files) and coverage rule. json.dumps escapes non-ASCII and newlines.
probe_listing() {
  local py
  py=$(resolve_py_bin) || return 1
  "$py" -c '
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import linux_shape_check as g
paths = g.get_changed_files(sys.argv[2], Path(sys.argv[3]))
print("covered=%d paths=%s" % (int(g.should_check_linux_shape(paths)), json.dumps(paths)))
' "$(py_native "$REPO_ROOT/tools")" "$2" "$(py_native "$1")"
}

printf '\n=== Changed files: a non-ASCII covered path is listed by its real name and is covered ===\n'
(
  list_fixture nonascii
  printf 'echo e\n' > "$FX_CLONE/$(printf 'hooks/\303\251.sh')"
  commit_all "$FX_CLONE" nonascii
  out=$(probe_listing "$FX_CLONE" origin/main..HEAD) || exit 1
  # The JSON escape is six ASCII characters (backslash u 0 0 e 9); printf's \\ yields one backslash.
  expected=$(printf 'covered=1 paths=["hooks/\\u00e9.sh"]')
  [ "$out" = "$expected" ] || { printf 'got: %s\n' "$out"; exit 1; }
)
record $? "non-ASCII covered path: listed unquoted and checked (git C-quotes it without -z)"

printf '\n=== Changed files: a covered file renamed OUT of a covered path still counts (deletion side) ===\n'
(
  list_fixture rename_out
  git -C "$FX_CLONE" mv hooks/r.sh docs/r.txt
  commit_all "$FX_CLONE" rename_out
  out=$(probe_listing "$FX_CLONE" origin/main..HEAD) || exit 1
  printf '%s' "$out" | grep -q 'covered=1' || { printf 'got: %s\n' "$out"; exit 1; }
  printf '%s' "$out" | grep -q 'hooks/r.sh' || { printf 'deleted covered path missing: %s\n' "$out"; exit 1; }
)
record $? "rename out of a covered path: the deleted covered path must be listed and covered"

printf '\n=== Changed files: a rename INTO a covered path is checked (both sides listed) ===\n'
(
  list_fixture rename_in
  git -C "$FX_CLONE" mv docs/x.txt hooks/x.sh
  commit_all "$FX_CLONE" rename_in
  out=$(probe_listing "$FX_CLONE" origin/main..HEAD) || exit 1
  printf '%s' "$out" | grep -q 'covered=1' || { printf 'got: %s\n' "$out"; exit 1; }
  printf '%s' "$out" | grep -q 'docs/x.txt' || { printf 'source side of the rename missing: %s\n' "$out"; exit 1; }
)
record $? "rename into a covered path: covered, and the source side listed"

printf '\n=== Changed files: a path with a space is listed as one entry ===\n'
(
  list_fixture space_name
  printf 'echo s\n' > "$FX_CLONE/hooks/a b.sh"
  commit_all "$FX_CLONE" space_name
  out=$(probe_listing "$FX_CLONE" origin/main..HEAD) || exit 1
  [ "$out" = 'covered=1 paths=["hooks/a b.sh"]' ] || { printf 'got: %s\n' "$out"; exit 1; }
)
record $? "path with a space: one entry, covered"

printf '\n=== Changed files: a path with a newline is listed as one entry (index-only: NTFS cannot hold it) ===\n'
(
  list_fixture newline_name
  blob=$(printf 'echo n\n' | git -C "$FX_CLONE" hash-object -w --stdin) || exit 1
  # protectNTFS=false: Windows refuses control characters in index paths by default.
  git -C "$FX_CLONE" -c core.protectNTFS=false update-index --add --cacheinfo "100644,$blob,$(printf 'hooks/nl\nx.sh')" || exit 1
  # Not commit_all: git add -A would stage a deletion of this index-only path.
  git -C "$FX_CLONE" -c user.email=t@example.com -c user.name=t commit -q -m newline_name
  out=$(probe_listing "$FX_CLONE" origin/main..HEAD) || exit 1
  [ "$out" = 'covered=1 paths=["hooks/nl\nx.sh"]' ] || { printf 'got: %s\n' "$out"; exit 1; }
)
record $? "path with a newline: one entry, covered (never split on newline)"

printf '\n=== Coverage probe: a non-ASCII covered path is covered (rc 0), not NOT-COVERED ===\n'
(
  list_fixture probe_nonascii
  printf 'echo e\n' > "$FX_CLONE/$(printf 'hooks/\303\251.sh')"
  commit_all "$FX_CLONE" probe_nonascii
  py=$(resolve_py_bin) || exit 1
  linux_shape_range_covered "$py" "$(py_native "$REPO_ROOT")" "$(py_native "$FX_CLONE")" origin/main..HEAD
  rc=$?
  [ "$rc" -eq 0 ] || { printf 'probe rc %s (1 = not covered: fail-open)\n' "$rc"; exit 1; }
)
record $? "hook coverage probe: non-ASCII covered path must be covered"

printf '\n=== Unevaluable range: the BLOCKED message names the cause and the fix (orphan branch) ===\n'
(
  list_fixture orphan_msg
  py=$(resolve_py_bin) || exit 1
  msg=$("$py" -c '
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import linux_shape_check as g
try:
    g.get_changed_files(sys.argv[2], Path(sys.argv[3]))
except g.RangeError as exc:
    print(exc)
' "$(py_native "$REPO_ROOT/tools")" "0000000000000000000000000000000000000001..HEAD" "$(py_native "$FX_CLONE")") || exit 1
  printf '%s' "$msg" | grep -q 'orphan' || { printf 'no fix guidance: %s\n' "$msg"; exit 1; }
)
record $? "unevaluable range: message must say an orphan branch cannot be diffed and what to do"

# ---- CRLF pre-push stdin: git on Windows may terminate each tuple line with CR LF ----
printf '\n=== CRLF stdin, existing branch: get_commit_range emits a clean remote..local range ===\n'
(
  shape_fixture crlf_existing
  cd "$FX_CLONE" || exit 1
  out=$(printf 'refs/heads/feature/test %s refs/heads/feature/test %s\r\n' "$FX_LOCAL" "$FX_REMOTE" | get_commit_range) || exit 1
  [ "$out" = "$FX_REMOTE..$FX_LOCAL" ] || { printf 'got: %s\n' "$(printf '%s' "$out" | od -c | head -n 3)"; exit 1; }
)
record $? "CRLF existing branch: trailing CR must not leak into the remote sha"

printf '\n=== CRLF stdin, new branch (all-zero remote sha): the new-branch merge-base path still runs ===\n'
(
  shape_fixture crlf_new
  cd "$FX_CLONE" || exit 1
  out=$(printf 'refs/heads/feature/test %s refs/heads/feature/test %s\r\n' "$FX_LOCAL" "$ZERO_SHA" | get_commit_range) || exit 1
  [ "$out" = "$FX_REMOTE..$FX_LOCAL" ] || { printf 'got: %s\n' "$(printf '%s' "$out" | od -c | head -n 3)"; exit 1; }
)
record $? "CRLF new branch: all-zero remote sha must be recognised despite the CR"

printf '\n=== CRLF stdin, malformed (3 fields): still fail-closed, rc 1 ===\n'
(
  shape_fixture crlf_malformed
  cd "$FX_CLONE" || exit 1
  printf 'refs/heads/feature/test %s\r\n' "$FX_LOCAL" | get_commit_range >/dev/null 2>&1
  [ "$?" -eq 1 ] || { printf 'malformed CRLF line did not return 1\n'; exit 1; }
)
record $? "CRLF malformed: a short tuple must still block (rc 1), never be read as valid"

printf '\n=== CRLF stdin via check_linux_shape: the checker receives a clean --range for a new branch ===\n'
(
  shape_fixture crlf_shape
  cd "$FX_CLONE" || exit 1
  printf 'refs/heads/feature/test %s refs/heads/feature/test %s\r\n' "$FX_LOCAL" "$ZERO_SHA" | check_linux_shape >/dev/null 2>&1
  [ -s "$FX_MARKER" ] || { printf 'checker never ran for CRLF new-branch stdin\n'; exit 1; }
  ! grep -q "$(printf '\r')" "$FX_MARKER" || { printf 'CR leaked into checker argv: %s\n' "$(cat "$FX_MARKER")"; exit 1; }
  grep -q -- "--range $FX_REMOTE..$FX_LOCAL" "$FX_MARKER" || { printf 'range wrong: %s\n' "$(cat "$FX_MARKER")"; exit 1; }
)
record $? "CRLF via check_linux_shape: range must be clean and derived from the merge-base"

printf '\n=== Portability: the hook uses no bash-4-only array reads (macOS ships bash 3.2) ===\n'
(
  ! grep -Eq '(^|[^[:alnum:]_])(mapfile|readarray)([^[:alnum:]_]|$)' "$HOOK_SCRIPT"
)
record $? "hook must not use mapfile or readarray; a portable read loop instead"

printf '\n=== Test Summary ===\n'
printf 'Tests PASSED: %d\n' "$test_passed"
printf 'Tests FAILED: %d\n' "$test_failed"

if [ "$test_failed" -eq 0 ]; then
  printf '\nAll tests passed.\n'
  exit 0
fi
printf '\nSome tests failed.\n'
exit 1
