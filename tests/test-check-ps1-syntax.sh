#!/usr/bin/env bash
# Hermetic bash tests for tools/check-ps1-syntax.sh (runs on Linux CI via tools/run_shell_tests.sh).
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CHECK_SH="$REPO_ROOT/tools/check-ps1-syntax.sh"
CHECK_PS1="$REPO_ROOT/tools/check-ps1-syntax.ps1"
CI_YML="$REPO_ROOT/.github/workflows/ci.yml"
CHECK_TEST_TIMEOUT="${CHECK_TEST_TIMEOUT:-120}"

TMP_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/check-ps1-syntax-test.XXXXXX")" || {
  printf 'FAIL: mktemp could not create a fixture root; aborting before any fixture cleanup\n' >&2
  exit 1
}
case "$TMP_ROOT" in
  ''|/) printf 'FAIL: refusing unsafe fixture root: %s\n' "$TMP_ROOT" >&2; exit 1 ;;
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

init_fixture_repo() {
  local dir="$1"
  rm -rf "$dir"
  mkdir -p "$dir"
  git -C "$dir" init -q -b main
  git -C "$dir" config user.email "test@example.com"
  git -C "$dir" config user.name "Test"
  git -C "$dir" config core.autocrlf false
}

# run_checker <repo> [VAR=value ...]: runs the checker under a hard test deadline.
# Sets out and rc. Expiry of the deadline is a test failure (exit 1 in the calling subshell),
# so a hung checker can never pass a failure-expecting assertion by accident.
run_checker() {
  local dir="$1"
  shift
  out=$(timeout "$CHECK_TEST_TIMEOUT" env "$@" bash "$CHECK_SH" "$dir" 2>&1)
  rc=$?
  if [ "$rc" -eq 124 ]; then
    printf 'FAIL: checker exceeded the %ss test deadline\n' "$CHECK_TEST_TIMEOUT"
    exit 1
  fi
}

printf '\n=== Test 1: repo with no tracked *.ps1 files passes cleanly ===\n'
(
  [ -f "$CHECK_SH" ] || { printf 'FAIL: %s does not exist\n' "$CHECK_SH"; exit 1; }
  dir="$TMP_ROOT/empty_repo"
  init_fixture_repo "$dir"
  printf 'hello\n' > "$dir/README.md"
  git -C "$dir" add README.md
  git -C "$dir" commit -q -m "seed"

  run_checker "$dir"
  [ "$rc" -eq 0 ] || { printf 'FAIL: expected rc=0 on empty repo, got %s: %s\n' "$rc" "$out"; exit 1; }
  printf '%s\n' "$out" | grep -q "No tracked \*.ps1 files found" || { printf 'FAIL: missing empty message: %s\n' "$out"; exit 1; }
  printf 'PASS: empty repo passes\n'
)
record_result $?

printf '\n=== Test 2: valid tracked *.ps1 under the POSIX structural fallback is UNVERIFIED, never PASSED ===\n'
(
  [ -f "$CHECK_SH" ] || { printf 'FAIL: %s does not exist\n' "$CHECK_SH"; exit 1; }
  dir="$TMP_ROOT/valid_repo"
  init_fixture_repo "$dir"
  cat > "$dir/valid.ps1" <<'PSEOF'
param([string]$Name = 'world')
function Say-Hello {
    param([string]$Target)
    $pattern = '*"*'
    $msg = "Hello `$Target (`$Name)"
    $here = @"
unpaired { inside here-string is literal
"@
    Write-Host "$msg $pattern $here"
}
Say-Hello -Target $Name
PSEOF
  git -C "$dir" add valid.ps1
  git -C "$dir" commit -q -m "valid ps1"

  run_checker "$dir" CHECK_PS1_FORCE_POSIX=1
  [ "$rc" -eq 2 ] || { printf 'FAIL: expected rc=2 (unverified) under POSIX fallback, got %s:\n%s\n' "$rc" "$out"; exit 1; }
  printf '%s\n' "$out" | grep -q "OK: valid.ps1" || { printf 'FAIL: missing OK line:\n%s\n' "$out"; exit 1; }
  printf '%s\n' "$out" | grep -q "UNVERIFIED" || { printf 'FAIL: fallback must say UNVERIFIED:\n%s\n' "$out"; exit 1; }
  if printf '%s\n' "$out" | grep -q "PASSED"; then
    printf 'FAIL: POSIX structural fallback must never claim PASSED:\n%s\n' "$out"; exit 1
  fi
  printf 'PASS: valid *.ps1 under POSIX fallback is reported UNVERIFIED (exit 2)\n'
)
record_result $?

printf '\n=== Test 3: broken *.ps1 files fail closed under both default and POSIX Linux modes ===\n'
(
  [ -f "$CHECK_SH" ] || { printf 'FAIL: %s does not exist\n' "$CHECK_SH"; exit 1; }
  dir="$TMP_ROOT/broken_repo"
  init_fixture_repo "$dir"
  cat > "$dir/broken_brace.ps1" <<'PSEOF'
function Broken-Brace {
    Write-Host "missing closing brace"
PSEOF
  cat > "$dir/broken_quote.ps1" <<'PSEOF'
$x = "unterminated string literal
Write-Host $x
PSEOF
  git -C "$dir" add broken_brace.ps1 broken_quote.ps1
  git -C "$dir" commit -q -m "broken ps1"

  for mode in default posix; do
    if [ "$mode" = "posix" ]; then
      run_checker "$dir" CHECK_PS1_FORCE_POSIX=1
    else
      run_checker "$dir"
    fi
    [ "$rc" -ne 0 ] || { printf 'FAIL [%s]: broken .ps1 should exit non-zero, got 0:\n%s\n' "$mode" "$out"; exit 1; }
    printf '%s\n' "$out" | grep -q "FAIL: broken_brace.ps1" || { printf 'FAIL [%s]: did not report broken_brace.ps1:\n%s\n' "$mode" "$out"; exit 1; }
    printf '%s\n' "$out" | grep -q "FAIL: broken_quote.ps1" || { printf 'FAIL [%s]: did not report broken_quote.ps1:\n%s\n' "$mode" "$out"; exit 1; }
    printf '%s\n' "$out" | grep -q "PowerShell syntax check FAILED" || { printf 'FAIL [%s]: missing FAILED summary:\n%s\n' "$mode" "$out"; exit 1; }
  done
  printf 'PASS: broken *.ps1 files fail closed in both default and POSIX Linux modes\n'
)
record_result $?

printf '\n=== Test 4: real repo *.ps1 has no structural errors under POSIX, and ci.yml ps1-syntax-check stays on pwsh + check-ps1-syntax.ps1 AST parser ===\n'
(
  [ -f "$CHECK_SH" ] || { printf 'FAIL: %s does not exist\n' "$CHECK_SH"; exit 1; }
  [ -f "$CHECK_PS1" ] || { printf 'FAIL: %s must stay retained for the CI AST gate\n' "$CHECK_PS1"; exit 1; }
  run_checker "$REPO_ROOT" CHECK_PS1_FORCE_POSIX=1
  [ "$rc" -eq 2 ] || { printf 'FAIL: real repo under POSIX fallback must be UNVERIFIED (rc=2), got rc=%s:\n%s\n' "$rc" "$out"; exit 1; }
  if printf '%s\n' "$out" | grep -q "FAIL:"; then
    printf 'FAIL: real repo *.ps1 has structural errors under POSIX fallback:\n%s\n' "$out"; exit 1
  fi

  py_bin="python3"
  command -v python3 >/dev/null 2>&1 || py_bin="python"
  timeout 60 "$py_bin" - "$CI_YML" "$CHECK_PS1" <<'PYEOF' || exit 1
import pathlib
import sys
import yaml

ci_doc = yaml.safe_load(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
ps1_src = pathlib.Path(sys.argv[2]).read_text(encoding="utf-8")

job = (ci_doc.get("jobs") or {}).get("ps1-syntax-check")
if not isinstance(job, dict):
    sys.exit("FAIL: jobs.ps1-syntax-check missing from ci.yml")
if job.get("runs-on") != "windows-latest":
    sys.exit(f"FAIL: ps1-syntax-check runs-on must be 'windows-latest', got {job.get('runs-on')!r}")
if job.get("continue-on-error"):
    sys.exit("FAIL: ps1-syntax-check must not set continue-on-error")

steps = [s for s in (job.get("steps") or []) if s.get("name") == "Check PowerShell syntax"]
if len(steps) != 1:
    sys.exit(f"FAIL: expected 1 'Check PowerShell syntax' step, got {len(steps)}")
step = steps[0]
if step.get("shell") != "pwsh":
    sys.exit(f"FAIL: ps1-syntax-check step must use shell: pwsh, got {step.get('shell')!r}")
run_norm = (step.get("run") or "").replace("\\", "/")
if "tools/check-ps1-syntax.ps1" not in run_norm:
    sys.exit(f"FAIL: ps1-syntax-check step must invoke tools/check-ps1-syntax.ps1, got {step.get('run')!r}")
if "check-ps1-syntax.sh" in run_norm:
    sys.exit("FAIL: ps1-syntax-check CI gate must not substitute check-ps1-syntax.sh for PowerShell AST parser")
if "[System.Management.Automation.Language.Parser]::ParseInput" not in ps1_src:
    sys.exit("FAIL: tools/check-ps1-syntax.ps1 missing native PowerShell AST Parser::ParseInput")
PYEOF
  printf 'PASS: real repo *.ps1 has no structural errors under POSIX fallback (UNVERIFIED), and ci.yml ps1-syntax-check uses pwsh + check-ps1-syntax.ps1 AST parser\n'
)
record_result $?

printf '\n=== Test 5: git-quoted (non-ASCII) tracked names are read exactly and validated ===\n'
(
  [ -f "$CHECK_SH" ] || { printf 'FAIL: %s does not exist\n' "$CHECK_SH"; exit 1; }
  dir="$TMP_ROOT/quoted_repo"
  init_fixture_repo "$dir"
  printf 'function Broken {\n' > "$dir/café.ps1"
  git -C "$dir" add -- café.ps1
  git -C "$dir" commit -q -m "non-ascii broken ps1"

  for mode in default posix; do
    if [ "$mode" = "posix" ]; then
      run_checker "$dir" CHECK_PS1_FORCE_POSIX=1
    else
      run_checker "$dir"
    fi
    [ "$rc" -ne 0 ] || { printf 'FAIL [%s]: broken non-ASCII-named script was skipped (rc=0):\n%s\n' "$mode" "$out"; exit 1; }
    printf '%s\n' "$out" | grep -q "FAIL: café.ps1" || { printf 'FAIL [%s]: did not report café.ps1 by its real name:\n%s\n' "$mode" "$out"; exit 1; }
  done
  printf 'PASS: git-quoted tracked names are validated under their real names\n'
)
record_result $?

printf '\n=== Test 6: names are not trimmed, so a leading-space script is checked on its own ===\n'
(
  [ -f "$CHECK_SH" ] || { printf 'FAIL: %s does not exist\n' "$CHECK_SH"; exit 1; }
  dir="$TMP_ROOT/trim_repo"
  init_fixture_repo "$dir"
  printf 'function Broken {\n' > "$dir/ build.ps1"
  printf 'Write-Host ok\n' > "$dir/build.ps1"
  git -C "$dir" add -- ' build.ps1' build.ps1
  git -C "$dir" commit -q -m "leading-space and plain build.ps1"

  run_checker "$dir"
  [ "$rc" -ne 0 ] || { printf 'FAIL: broken " build.ps1" was masked by trimming into "build.ps1" (rc=0):\n%s\n' "$out"; exit 1; }
  printf 'PASS: leading-space tracked name is validated exactly\n'
)
record_result $?

printf '\n=== Test 7: a tracked script missing from the working tree is a failure, not a pass ===\n'
(
  [ -f "$CHECK_SH" ] || { printf 'FAIL: %s does not exist\n' "$CHECK_SH"; exit 1; }
  dir="$TMP_ROOT/missing_repo"
  init_fixture_repo "$dir"
  printf 'Write-Host ok\n' > "$dir/deleted.ps1"
  git -C "$dir" add deleted.ps1
  git -C "$dir" commit -q -m "tracked ps1"
  rm -f "$dir/deleted.ps1"

  for mode in default posix; do
    if [ "$mode" = "posix" ]; then
      run_checker "$dir" CHECK_PS1_FORCE_POSIX=1
    else
      run_checker "$dir"
    fi
    [ "$rc" -ne 0 ] || { printf 'FAIL [%s]: missing tracked script counted as valid (rc=0):\n%s\n' "$mode" "$out"; exit 1; }
    printf '%s\n' "$out" | grep -q "deleted.ps1" || { printf 'FAIL [%s]: missing script not named in output:\n%s\n' "$mode" "$out"; exit 1; }
  done
  printf 'PASS: missing tracked script fails in both modes\n'
)
record_result $?

printf '\n=== Test 8: the POSIX structural fallback never accepts a dangling assignment ===\n'
(
  [ -f "$CHECK_SH" ] || { printf 'FAIL: %s does not exist\n' "$CHECK_SH"; exit 1; }
  dir="$TMP_ROOT/assign_repo"
  init_fixture_repo "$dir"
  printf '$value =\n' > "$dir/assign.ps1"
  git -C "$dir" add assign.ps1
  git -C "$dir" commit -q -m "dangling assignment"

  run_checker "$dir" CHECK_PS1_FORCE_POSIX=1
  [ "$rc" -ne 0 ] || { printf 'FAIL: dangling "$value =" reported as valid (rc=0):\n%s\n' "$out"; exit 1; }
  if printf '%s\n' "$out" | grep -q "PASSED"; then
    printf 'FAIL: dangling assignment reported PASSED:\n%s\n' "$out"; exit 1
  fi
  printf 'PASS: dangling assignment does not pass the POSIX fallback\n'
)
record_result $?

printf '\n=== Test 9: a hung external call (git) hits the checker deadline and fails closed ===\n'
(
  [ -f "$CHECK_SH" ] || { printf 'FAIL: %s does not exist\n' "$CHECK_SH"; exit 1; }
  dir="$TMP_ROOT/hang_repo"
  init_fixture_repo "$dir"
  printf 'Write-Host ok\n' > "$dir/ok.ps1"
  git -C "$dir" add ok.ps1
  git -C "$dir" commit -q -m "ok"

  fakebin="$TMP_ROOT/hang-bin"
  mkdir -p "$fakebin"
  printf '#!/usr/bin/env bash\nsleep 15\n' > "$fakebin/git"
  chmod +x "$fakebin/git"

  run_checker "$dir" "PATH=$fakebin:$PATH" CHECK_PS1_TIMEOUT=2 CHECK_PS1_FORCE_POSIX=1
  [ "$rc" -ne 0 ] || { printf 'FAIL: hung git enumeration reported success (rc=0):\n%s\n' "$out"; exit 1; }
  printf 'PASS: hung external call fails closed at the deadline\n'
)
record_result $?

printf '\n=== Summary: %d passed, %d failed ===\n' "$passed" "$failed"
[ "$failed" -eq 0 ]
