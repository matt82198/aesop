#!/usr/bin/env bash
# Bash test verifying tests/test_tools_eod_sweep.py contains no PowerShell subprocess calls.
# Fails closed: grep status 0 means PowerShell is referenced; only status 1 means a clean scan.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TARGET="$REPO_ROOT/tests/test_tools_eod_sweep.py"

grep -Eqi 'powershell|Scripting\.FileSystemObject' "$TARGET"
scan_rc=$?
if [ "$scan_rc" -eq 0 ]; then
  printf 'FAIL: %s still invokes PowerShell or Scripting.FileSystemObject\n' "$TARGET"
  exit 1
fi
if [ "$scan_rc" -ne 1 ]; then
  printf 'FAIL: cannot read %s (grep status %s); a scan that did not run is not a pass\n' "$TARGET" "$scan_rc"
  exit 1
fi
printf 'PASS: %s uses stdlib without PowerShell\n' "$TARGET"
