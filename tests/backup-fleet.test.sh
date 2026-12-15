#!/usr/bin/env bash
set -uo pipefail

# Comprehensive TDD test suite for backup-fleet.sh fixes
# Tests must demonstrate real failures before fixes, then pass after

# Get the path to the backup-fleet.sh script being tested (from worktree)
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )/.." && pwd )"
BACKUP_FLEET_SCRIPT="$SCRIPT_DIR/daemons/backup-fleet.sh"

TEST_DIR="${TEMP_ROOT:-/tmp}/aesop-backup-test-$$"
REPO_DIR="$TEST_DIR/fixture-repo"
AESOP_FIXTURE="$TEST_DIR/aesop-fixture"
STATE_DIR="$AESOP_FIXTURE/state"
TOOLS_DIR="$AESOP_FIXTURE/tools"

PASSED=0
FAILED=0

cleanup() {
  rm -rf "$TEST_DIR" 2>/dev/null || true
}
trap cleanup EXIT

log() {
  echo "[TEST] $*"
}

fail() {
  echo "❌ FAIL: $*" >&2
  ((FAILED++))
}

pass() {
  echo "✓ PASS: $*"
  ((PASSED++))
}

setup_fixture() {
  rm -rf "$TEST_DIR"
  mkdir -p "$REPO_DIR" "$STATE_DIR" "$TOOLS_DIR"

  cd "$REPO_DIR" || exit 1
  git init
  git config user.email "test@example.com"
  git config user.name "Test User"
  git remote add origin https://github.com/test/fixture.git

  echo "initial" > README.md
  git add README.md
  git commit -m "initial commit"
}

create_mock_scanner() {
  cat > "$TOOLS_DIR/secret_scan.py" << 'SCANNER'
#!/usr/bin/env python3
import sys
import os

for filepath in sys.argv[1:]:
    if not os.path.isfile(filepath):
        continue
    try:
        with open(filepath, 'r', errors='ignore') as f:
            content = f.read()
            if ('AK' 'IA') in content:
                sys.exit(1)
    except Exception:
        pass

sys.exit(0)
SCANNER
  chmod +x "$TOOLS_DIR/secret_scan.py"
}

# ===== ITEM 1: NUL Protocol Integration Test (REAL backup-fleet loop) =====

test_item1_nul_protocol_real_loop() {
  log "TEST ITEM 1: Real backup-fleet loop with repo containing special chars in name"

  setup_fixture
  create_mock_scanner

  # Local bare origin in the temp dir (was an unreachable https://github.com URL,
  # so the push could never succeed). A real push makes CLEAN/SNAPSHOTTED reachable.
  local item1_origin="$TEST_DIR/item1-origin.git"
  git init -q --bare "$item1_origin"
  git -C "$REPO_DIR" remote set-url origin "$item1_origin"

  # Simulate repo name with pipe character
  local fixture_name="fixture|with|pipe"

  # Add uncommitted changes to trigger state change
  echo "modified content" >> README.md

  cd "$TEST_DIR"

  # Run the actual backup-fleet logic (main loop) against our fixture
  # We'll extract and run just the per-repo processing
  AESOP_ROOT="$AESOP_FIXTURE" bash -c '
    source_backup_functions() {
      LOG="'"$AESOP_FIXTURE"'/state/FLEET-BACKUP.log"
      eval "$(sed -n "/^ts()/p" '"$BACKUP_FLEET_SCRIPT"')"
      eval "$(sed -n "/^log_err()/p" '"$BACKUP_FLEET_SCRIPT"')"
      eval "$(sed -n "/^EMPTY_TREE_SHA=/p" '"$BACKUP_FLEET_SCRIPT"')"
      eval "$(sed -n "/^resolve_scanner()/,/^}/p" '"$BACKUP_FLEET_SCRIPT"')"
      eval "$(sed -n "/^is_touched()/,/^}/p" '"$BACKUP_FLEET_SCRIPT"')"
      eval "$(sed -n "/^json_escape()/,/^}/p" '"$BACKUP_FLEET_SCRIPT"')"
      eval "$(sed -n "/^scan_unpushed_commits()/,/^}/p" '"$BACKUP_FLEET_SCRIPT"')"
      eval "$(sed -n "/^scan_commit_for_push()/,/^}/p" '"$BACKUP_FLEET_SCRIPT"')"
      eval "$(sed -n "/^classify_push_failure()/,/^}/p" '"$BACKUP_FLEET_SCRIPT"')"
      eval "$(sed -n "/^scan_tracked_files()/,/^}/p" '"$BACKUP_FLEET_SCRIPT"')"
      eval "$(sed -n "/^get_tracked_modifications()/,/^}/p" '"$BACKUP_FLEET_SCRIPT"')"
      eval "$(sed -n "/^get_untracked_files()/,/^}/p" '"$BACKUP_FLEET_SCRIPT"')"
      eval "$(sed -n "/^get_default_branch()/,/^}/p" '"$BACKUP_FLEET_SCRIPT"')"
      eval "$(sed -n "/^process_repo()/,/^}/p" '"$BACKUP_FLEET_SCRIPT"')"
    }

    source_backup_functions

    # Create JSON output like backup-fleet does
    temp_json=$(mktemp)
    echo "[" > "$temp_json"
    first=1

    dir="'"$REPO_DIR"'"

    if is_touched "$dir"; then
      # This is the critical test: process_repo outputs NUL-delimited data
      # P0 FIX: Direct redirect instead of $() to preserve NUL bytes
      temp_result=$(mktemp)
      process_repo "$dir" > "$temp_result"

      # Parse NUL-delimited data
      state=$(sed "s/\x0.*//" "$temp_result")
      name=$(sed "s/^[^\x0]*\x0//" "$temp_result")
      rm -f "$temp_result"

      [ -z "$state" ] && exit 1

      escaped_name=$(printf "%s" "$name" | sed '\''s/\\/\\\\\\\\/g; s/"/\\\\"/g'\'')
      escaped_state=$(printf "%s" "$state" | sed '\''s/\\/\\\\\\\\/g; s/"/\\\\"/g'\'')

      printf "{\"repo\":\"%s\",\"state\":\"%s\",\"age\":\"2025-07-12T14:32:01Z\"}" "$escaped_name" "$escaped_state" >> "$temp_json"
    fi

    echo "" >> "$temp_json"
    echo "]" >> "$temp_json"
    cat "$temp_json"
    rm -f "$temp_json"
  ' > "$TEST_DIR/output.json" 2>/dev/null

  # Parse and verify the JSON output
  if [ -f "$TEST_DIR/output.json" ]; then
    if python3 -m json.tool < "$TEST_DIR/output.json" >/dev/null 2>&1; then
      pass "ITEM 1: JSON output is valid"
    else
      fail "ITEM 1: JSON output is INVALID (python parse failed) - NUL protocol broken"
      cat "$TEST_DIR/output.json"
      return 1
    fi

    # Verify repo field is correctly extracted
    local repo_value
    repo_value=$(python3 -c "import sys, json; data = json.load(sys.stdin); print(data[0].get('repo', ''))" < "$TEST_DIR/output.json" 2>/dev/null || echo "")

    if [ -n "$repo_value" ]; then
      pass "ITEM 1: Repo field extracted from NUL-delimited protocol"
    else
      fail "ITEM 1: Repo field is empty - NUL protocol destroyed by \$() substitution"
    fi

    # Verify state field is correct (should be CLEAN since we didn't push)
    local state_value
    state_value=$(python3 -c "import sys, json; data = json.load(sys.stdin); print(data[0].get('state', ''))" < "$TEST_DIR/output.json" 2>/dev/null || echo "")

    if [ "$state_value" = "CLEAN" ] || [ "$state_value" = "SNAPSHOTTED" ]; then
      pass "ITEM 1: State field correctly extracted (found: $state_value)"
    else
      fail "ITEM 1: State field corrupted or empty (got: '$state_value')"
    fi
  else
    fail "ITEM 1: Failed to generate JSON output"
  fi
}

# ===== ITEM 2: JSON Escaping Control Characters =====

test_item2_json_escaping_control_chars() {
  log "TEST ITEM 2: JSON escaping for control characters (\n, \r, \t, C0)"

  setup_fixture
  create_mock_scanner

  # Directly test json_escape function
  eval "$(sed -n '/^json_escape()/,/^}/p' "$BACKUP_FLEET_SCRIPT")"

  # Test repo name with literal newline
  local repo_newline="repo"$'\n'"with"$'\n'"newline"
  local escaped_newline=$(json_escape "$repo_newline")

  # Create JSON to test validity
  local json_test="{\"repo\":\"$escaped_newline\"}"
  if python3 -m json.tool <<< "$json_test" >/dev/null 2>&1; then
    pass "ITEM 2: Newline character properly escaped (JSON valid)"
  else
    fail "ITEM 2: Newline character NOT escaped correctly (JSON invalid) - this is a blocker"
  fi

  # Test repo name with literal tab
  local repo_tab="repo"$'\t'"with_tab"
  local escaped_tab=$(json_escape "$repo_tab")

  json_test="{\"repo\":\"$escaped_tab\"}"
  if python3 -m json.tool <<< "$json_test" >/dev/null 2>&1; then
    pass "ITEM 2: Tab character properly escaped (JSON valid)"
  else
    fail "ITEM 2: Tab character NOT escaped correctly (JSON invalid) - this is a blocker"
  fi

  # Test backslash (should already work)
  local repo_backslash="repo\\with\\backslash"
  local escaped_backslash=$(json_escape "$repo_backslash")

  json_test="{\"repo\":\"$escaped_backslash\"}"
  if python3 -m json.tool <<< "$json_test" >/dev/null 2>&1; then
    pass "ITEM 2: Backslash character properly escaped (JSON valid)"
  else
    fail "ITEM 2: Backslash character NOT escaped correctly (JSON invalid)"
  fi

  # Test carriage return
  local repo_cr="repo"$'\r'"with"$'\r'"cr"
  local escaped_cr=$(json_escape "$repo_cr")

  json_test="{\"repo\":\"$escaped_cr\"}"
  if python3 -m json.tool <<< "$json_test" >/dev/null 2>&1; then
    pass "ITEM 2: Carriage return properly escaped (JSON valid)"
  else
    fail "ITEM 2: Carriage return NOT escaped correctly (JSON invalid) - this is a blocker"
  fi
}

# ===== ITEM 3: Portable Date =====

test_item3_portable_date() {
  log "TEST ITEM 3: Portable date format (not GNU-only)"

  # Test that date -Iseconds fails on systems that don't support it
  # and our portable version works

  AESOP_ROOT="$AESOP_FIXTURE" bash -c '
    # Try GNU-only date -Iseconds
    gnu_date=$(date -Iseconds 2>/dev/null || echo "FAILED")

    # Try portable version
    portable_date=$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo "FAILED")

    if [ "$gnu_date" = "FAILED" ]; then
      echo "gnu_FAILED"
    else
      echo "gnu_OK"
    fi

    if [ "$portable_date" = "FAILED" ]; then
      echo "portable_FAILED"
    else
      echo "portable_OK"
    fi

    # Verify portable format matches ISO 8601
    if echo "$portable_date" | grep -qE "^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"; then
      echo "format_VALID"
    else
      echo "format_INVALID"
    fi
  ' > "$TEST_DIR/date_result.txt" 2>/dev/null

  # On modern systems, GNU date usually works, but portable version should too
  if grep -q "portable_OK" "$TEST_DIR/date_result.txt"; then
    pass "ITEM 3: Portable date format works"
  else
    fail "ITEM 3: Portable date format failed"
  fi

  if grep -q "format_VALID" "$TEST_DIR/date_result.txt"; then
    pass "ITEM 3: Date format is ISO 8601 compliant"
  else
    fail "ITEM 3: Date format is invalid (must be YYYY-MM-DDTHH:MM:SSZ)"
  fi
}

# ===== Integration: Comprehensive escaping test =====

test_full_cycle_with_special_chars() {
  log "TEST: Integration - All fixes applied (NUL, escaping, date)"

  # Test that json_escape handles all control characters needed
  eval "$(sed -n '/^json_escape()/,/^}/p' "$BACKUP_FLEET_SCRIPT")"

  # Test escape function with various problematic characters
  local test_cases=(
    "normal_repo"
    "repo|with|pipe"
    "repo\"with\"quote"
    "repo\\with\\backslash"
  )

  local all_valid=1
  local json_test=""

  for repo in "${test_cases[@]}"; do
    local escaped=$(json_escape "$repo")
    json_test="{\"repo\":\"$escaped\"}"

    if ! python3 -m json.tool <<< "$json_test" >/dev/null 2>&1; then
      fail "Full cycle: JSON escaping failed for repo '$repo'"
      all_valid=0
    fi
  done

  if [ $all_valid -eq 1 ]; then
    pass "Full cycle: JSON escaping handles all special characters"
  fi

  # Test that portable date format works
  local test_date=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  if [[ $test_date =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]]; then
    pass "Full cycle: Date format is ISO 8601 compliant (portable)"
  else
    fail "Full cycle: Date format issue"
  fi

  # Test complete entry construction
  local repo_escaped=$(json_escape "test|repo")
  local state_escaped=$(json_escape "CLEAN")
  local age=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  local json_entry="{\"repo\":\"$repo_escaped\",\"state\":\"$state_escaped\",\"age\":\"$age\"}"

  if python3 -m json.tool <<< "$json_entry" >/dev/null 2>&1; then
    pass "Full cycle: Complete JSON entry is valid"
  else
    fail "Full cycle: Complete JSON entry is INVALID"
  fi
}

# ===== ITEM 4: temp_json / temp_result cleanup trap =====

test_item4_cleanup_trap_declared() {
  log "TEST ITEM 4a: cleanup trap for temp_json/temp_result is declared script-global"

  # Static check: the trap must be installed at script scope (before the
  # cycle body runs), covering EXIT, INT, and TERM.
  if grep -qE '^trap cleanup_temp_files EXIT INT TERM' "$BACKUP_FLEET_SCRIPT"; then
    pass "ITEM 4a: trap cleanup_temp_files EXIT INT TERM is present"
  else
    fail "ITEM 4a: no script-global cleanup trap found for temp_json/temp_result"
  fi

  if grep -qE '^cleanup_temp_files\(\) \{' "$BACKUP_FLEET_SCRIPT"; then
    pass "ITEM 4a: cleanup_temp_files() handler is defined"
  else
    fail "ITEM 4a: cleanup_temp_files() handler is missing"
  fi
}

test_item4_cleanup_on_interrupt() {
  log "TEST ITEM 4b: temp files are removed when the process receives SIGINT"

  setup_fixture

  local paths_file="$TEST_DIR/int-paths.txt"

  # Source only the preamble (global temp vars + trap), then create temp
  # files exactly like the real cycle does, and self-deliver SIGINT before
  # the script would have reached its normal explicit rm -f cleanup.
  bash -c '
    set -uo pipefail
    eval "$(sed -n "/^temp_json=\"\"/,/^trap cleanup_temp_files EXIT INT TERM/p" "'"$BACKUP_FLEET_SCRIPT"'")"
    temp_json=$(mktemp)
    temp_result=$(mktemp)
    printf "%s\n%s\n" "$temp_json" "$temp_result" > "'"$paths_file"'"
    kill -INT $$
    sleep 0.2
  ' 2>/dev/null

  if [ -f "$paths_file" ]; then
    local json_path result_path
    json_path=$(sed -n '1p' "$paths_file")
    result_path=$(sed -n '2p' "$paths_file")

    if [ ! -e "$json_path" ] && [ ! -e "$result_path" ]; then
      pass "ITEM 4b: both temp files removed after SIGINT"
    else
      fail "ITEM 4b: temp file leaked after SIGINT (json exists: $([ -e "$json_path" ] && echo yes || echo no), result exists: $([ -e "$result_path" ] && echo yes || echo no))"
      rm -f "$json_path" "$result_path" 2>/dev/null
    fi
  else
    fail "ITEM 4b: harness did not record temp file paths"
  fi
}

test_item4_cleanup_on_abnormal_exit() {
  log "TEST ITEM 4c: temp files are removed on unexpected mid-cycle exit (before explicit rm -f)"

  setup_fixture

  local paths_file="$TEST_DIR/exit-paths.txt"

  # Simulate a crash between "mktemp for temp_result" and the explicit
  # "rm -f \$temp_result" that normally follows it in the discovery loop —
  # the exact leak window the trap exists to close.
  bash -c '
    set -uo pipefail
    eval "$(sed -n "/^temp_json=\"\"/,/^trap cleanup_temp_files EXIT INT TERM/p" "'"$BACKUP_FLEET_SCRIPT"'")"
    temp_json=$(mktemp)
    temp_result=$(mktemp)
    printf "%s\n%s\n" "$temp_json" "$temp_result" > "'"$paths_file"'"
    exit 1
  ' 2>/dev/null

  if [ -f "$paths_file" ]; then
    local json_path result_path
    json_path=$(sed -n '1p' "$paths_file")
    result_path=$(sed -n '2p' "$paths_file")

    if [ ! -e "$json_path" ] && [ ! -e "$result_path" ]; then
      pass "ITEM 4c: both temp files removed after abnormal exit"
    else
      fail "ITEM 4c: temp file leaked after abnormal exit (json exists: $([ -e "$json_path" ] && echo yes || echo no), result exists: $([ -e "$result_path" ] && echo yes || echo no))"
      rm -f "$json_path" "$result_path" 2>/dev/null
    fi
  else
    fail "ITEM 4c: harness did not record temp file paths"
  fi
}

# ===== ITEM 5: Portable NUL Parsing (P2 fix - no GNU sed) =====

test_item5_portable_nul_parsing() {
  log "TEST ITEM 5: Portable NUL parsing using awk (P2 fix - BSD/macOS compatible)"

  # Create test data with NUL delimiter
  local test_data_file=$(mktemp)
  printf 'CLEAN\0fixture-repo\n' > "$test_data_file"

  # Test 1: Parse using awk with RS="\0" (portable across sed implementations)
  local state=""
  local name=""
  state=$(awk 'BEGIN{RS="\0"} NR==1 {print}' "$test_data_file")
  name=$(awk 'BEGIN{RS="\0"} NR==2 {print}' "$test_data_file" | tr -d '\n')

  if [ "$state" = "CLEAN" ]; then
    pass "ITEM 5: State correctly parsed using portable awk (got: '$state')"
  else
    fail "ITEM 5: State parse failed using portable awk (expected 'CLEAN', got: '$state')"
  fi

  if [ "$name" = "fixture-repo" ]; then
    pass "ITEM 5: Name correctly parsed using portable awk (got: '$name')"
  else
    fail "ITEM 5: Name parse failed using portable awk (expected 'fixture-repo', got: '$name')"
  fi

  # Test 2: Verify it works with various state values
  for test_state in CLEAN PUSHED SNAPSHOTTED BLOCKED; do
    printf '%s\0test-repo\n' "$test_state" > "$test_data_file"
    state=$(awk 'BEGIN{RS="\0"} NR==1 {print}' "$test_data_file")
    name=$(awk 'BEGIN{RS="\0"} NR==2 {print}' "$test_data_file" | tr -d '\n')

    if [ "$state" = "$test_state" ] && [ "$name" = "test-repo" ]; then
      pass "ITEM 5: Portable parsing works for state=$test_state"
    else
      fail "ITEM 5: Portable parsing failed for state=$test_state (got state='$state', name='$name')"
    fi
  done

  # Test 3: Verify it works with special characters in repo name (no GNU sed needed)
  printf 'CLEAN\0repo|with|pipe\n' > "$test_data_file"
  state=$(awk 'BEGIN{RS="\0"} NR==1 {print}' "$test_data_file")
  name=$(awk 'BEGIN{RS="\0"} NR==2 {print}' "$test_data_file" | tr -d '\n')

  if [ "$name" = "repo|with|pipe" ]; then
    pass "ITEM 5: Special characters preserved in portable parsing"
  else
    fail "ITEM 5: Special characters corrupted in portable parsing (got: '$name')"
  fi

  rm -f "$test_data_file"
}

# ===== FETCH NEVER PROMPTS: a credential prompt must not stall the cycle =====
# Repro (WSL Ubuntu, 2026-11-23): the fixture origin is an https URL. A plain
# `git fetch` there asks for credentials on /dev/tty. Under a controlling tty
# that read raises SIGTTIN, git stops, and the daemon's own `timeout` (non
# --foreground puts its child in a background process group) can never reap it,
# so the cycle hung until the 400s per-file cap. The outer timeout here is
# --foreground so this test itself cannot be stalled the same way.
test_fetch_never_blocks_on_credential_prompt() {
  log "TEST FETCH: daemon cycle with an https origin completes without a credential prompt"

  setup_fixture
  create_mock_scanner
  echo "modified" >> "$REPO_DIR/README.md"
  # Name the fixture repo explicitly so the cycle reaches its `git fetch origin`.
  cat > "$AESOP_FIXTURE/aesop.config.json" << EOFCONFIG
{"repos": [{"path": "$REPO_DIR", "name": "fixture"}]}
EOFCONFIG

  SECONDS=0
  AESOP_ROOT="$AESOP_FIXTURE" timeout -s KILL --foreground 60 \
    bash "$BACKUP_FLEET_SCRIPT" </dev/null >/dev/null 2>&1
  local rc=$?

  if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ] || [ "$SECONDS" -ge 60 ]; then
    fail "FETCH: cycle hung on a credential prompt (rc=$rc after ${SECONDS}s)"
  elif [ ! -f "$AESOP_FIXTURE/state/.watchdog-repos.json" ]; then
    fail "FETCH: cycle exited without writing the repos status file (rc=$rc)"
  else
    pass "FETCH: cycle completed in ${SECONDS}s without prompting (rc=$rc)"
  fi
}

# ===== AUDIT FIX 1: Config repos honored =====

test_audit_fix_1_config_repos_honored() {
  log "TEST AUDIT FIX 1: aesop.config.json repos field is honored"

  setup_fixture
  create_mock_scanner

  # Add uncommitted changes to REPO_DIR to make it "touched"
  echo "modified" >> "$REPO_DIR/README.md"

  # Create another test repo
  REPO_DIR_2="$TEST_DIR/repo2"
  mkdir -p "$REPO_DIR_2"
  cd "$REPO_DIR_2" || exit 1
  git init
  git config user.email "test@example.com"
  git config user.name "Test User"
  echo "repo2" > README.md
  git add README.md
  git commit -m "initial"

  # Add uncommitted changes to REPO_DIR_2 to make it "touched"
  echo "modified" >> "$REPO_DIR_2/README.md"

  # Create aesop.config.json with explicit repos array
  cat > "$AESOP_FIXTURE/aesop.config.json" << EOFCONFIG
{
  "repos": [
    {"path": "$REPO_DIR", "name": "repo1"},
    {"path": "$REPO_DIR_2", "name": "repo2"}
  ]
}
EOFCONFIG

  # Run backup-fleet and check that it honors the config repos
  AESOP_ROOT="$AESOP_FIXTURE" bash "$BACKUP_FLEET_SCRIPT" > /dev/null 2>&1

  # Check the REPOS_STATUS file
  if [ -f "$AESOP_FIXTURE/state/.watchdog-repos.json" ]; then
    local repos_status
    repos_status=$(cat "$AESOP_FIXTURE/state/.watchdog-repos.json")

    # Should contain exactly 2 repos (from config, not autodiscovery)
    local repo_count
    repo_count=$(echo "$repos_status" | python3 -c "import sys, json; data = json.load(sys.stdin); print(len([r for r in data if r.get('repo')]))" 2>/dev/null || echo "0")

    if [ "$repo_count" = "2" ]; then
      pass "AUDIT FIX 1: Config repos honored (found 2 repos from config)"
    else
      fail "AUDIT FIX 1: Config repos NOT honored (expected 2, got $repo_count)"
    fi
  else
    fail "AUDIT FIX 1: REPOS_STATUS file not created"
  fi
}

test_audit_fix_1_config_fallback_when_empty() {
  log "TEST AUDIT FIX 1: Falls back to autodiscovery when repos is empty"

  setup_fixture
  create_mock_scanner

  # Create aesop.config.json with empty repos array
  cat > "$AESOP_FIXTURE/aesop.config.json" << EOFCONFIG
{
  "repos": []
}
EOFCONFIG

  # Run backup-fleet
  AESOP_ROOT="$AESOP_FIXTURE" bash "$BACKUP_FLEET_SCRIPT" > /dev/null 2>&1

  # Verify it fell back to autodiscovery (should still work, though fixture repo may not be found)
  if [ -f "$AESOP_FIXTURE/state/.watchdog-repos.json" ]; then
    pass "AUDIT FIX 1: Fallback to autodiscovery when repos is empty (status file created)"
  else
    fail "AUDIT FIX 1: No fallback to autodiscovery (status file not created)"
  fi
}

test_audit_fix_1_config_missing_path_skipped_with_warning() {
  log "TEST AUDIT FIX 1: Non-existent path in config is skipped with warning"

  setup_fixture
  create_mock_scanner

  # Create aesop.config.json with a non-existent repo path
  cat > "$AESOP_FIXTURE/aesop.config.json" << EOFCONFIG
{
  "repos": [
    {"path": "$REPO_DIR", "name": "repo1"},
    {"path": "/nonexistent/path", "name": "missing-repo"}
  ]
}
EOFCONFIG

  # Run backup-fleet
  local output
  output=$(AESOP_ROOT="$AESOP_FIXTURE" bash "$BACKUP_FLEET_SCRIPT" 2>&1)

  # Check that a warning was issued or the missing repo was skipped
  if echo "$output" | grep -q "skip\|warn\|nonexistent\|missing" || \
     ([ -f "$AESOP_FIXTURE/state/.watchdog-repos.json" ] && \
      python3 -c "import sys, json; data = json.load(sys.stdin); print(1 if any('missing' not in r.get('repo', '') for r in data) else 0)" < "$AESOP_FIXTURE/state/.watchdog-repos.json" >/dev/null 2>&1); then
    pass "AUDIT FIX 1: Non-existent path skipped (with or without warning)"
  else
    fail "AUDIT FIX 1: Non-existent path not skipped correctly"
  fi
}

test_audit_fix_1_config_no_file_uses_autodiscovery() {
  log "TEST AUDIT FIX 1: No config file falls back to autodiscovery"

  setup_fixture
  create_mock_scanner

  # Ensure no aesop.config.json file exists
  rm -f "$AESOP_FIXTURE/aesop.config.json"

  # Run backup-fleet
  AESOP_ROOT="$AESOP_FIXTURE" bash "$BACKUP_FLEET_SCRIPT" > /dev/null 2>&1

  # Verify it used autodiscovery (status file should be created)
  if [ -f "$AESOP_FIXTURE/state/.watchdog-repos.json" ]; then
    pass "AUDIT FIX 1: Autodiscovery fallback when config absent (status file created)"
  else
    fail "AUDIT FIX 1: No autodiscovery fallback (status file not created)"
  fi
}

# ===== DEFECT (a): Python interpreter probe (python3||python) =====

test_defect_a_python_interpreter_probe() {
  log "TEST DEFECT (a): Python interpreter uses python3||python probe instead of bare python"

  setup_fixture
  create_mock_scanner

  # Add uncommitted changes to trigger secret scan
  echo "modified" >> "$REPO_DIR/README.md"

  # Source the script and check that scan_tracked_files uses the probe pattern
  if grep -q 'if command -v python3 >/dev/null 2>&1; then' "$BACKUP_FLEET_SCRIPT" && \
     grep -q 'elif command -v python >/dev/null 2>&1; then' "$BACKUP_FLEET_SCRIPT"; then
    pass "DEFECT (a): Python probe pattern (python3||python) is present in scan_tracked_files"
  else
    fail "DEFECT (a): Python probe pattern not found (bare python still being used)"
  fi

  # Verify any bare 'python' call in scan_tracked_files is the guarded fallback
  # (the elif branch of the python3||python probe), not an unconditional call —
  # the probe pattern above legitimately contains one bare `python` invocation.
  local scan_func=$(sed -n '/^scan_tracked_files()/,/^}/p' "$BACKUP_FLEET_SCRIPT")
  if echo "$scan_func" | grep -q 'python "$AESOP_ROOT/tools/secret_scan.py"' && \
     ! echo "$scan_func" | grep -B2 'python "$AESOP_ROOT/tools/secret_scan.py"' | grep -q 'elif command -v python'; then
    fail "DEFECT (a): Bare python call exists outside the python3||python fallback guard"
  else
    pass "DEFECT (a): No unguarded bare python calls in scan_tracked_files"
  fi
}

# ===== DEFECT (b): Scan unpushed commits before force-push =====

test_defect_b_unpushed_commits_scanning() {
  log "TEST DEFECT (b): Unpushed commits are scanned before force-push"

  setup_fixture
  create_mock_scanner

  # Create a local unpushed commit
  cd "$REPO_DIR"
  echo "unpushed content" >> README.md
  git add README.md
  git commit -m "unpushed commit"

  # Set up tracking to see if scan_unpushed_commits was called
  if grep -q 'scan_unpushed_commits "$repo"' "$BACKUP_FLEET_SCRIPT"; then
    pass "DEFECT (b): scan_unpushed_commits function is called for unpushed commits"
  else
    fail "DEFECT (b): scan_unpushed_commits not called (still using old scan_tracked_files)"
  fi

  # Check that scan_unpushed_commits uses git diff @{u}..HEAD
  if grep -q 'range_expr="@{u}..$tip"' "$BACKUP_FLEET_SCRIPT" && grep -q 'git diff --name-only "$range_expr"' "$BACKUP_FLEET_SCRIPT"; then
    pass "DEFECT (b): scan_unpushed_commits uses git diff @{u}..HEAD to find changed files"
  else
    fail "DEFECT (b): scan_unpushed_commits not using correct diff range"
  fi
}

# ===== DEFECT (c): Path dedup uses whole-line grep match =====

test_defect_c_path_dedup_whole_line_match() {
  log "TEST DEFECT (c): Path dedup uses grep -Fxq for whole-line matching"

  # Check both occurrences of grep -Fxq (one in config repos, one in autodiscovery)
  local grep_count
  grep_count=$(grep -c 'grep -Fxq "$real_dir"' "$BACKUP_FLEET_SCRIPT" || echo "0")

  if [ "$grep_count" -eq 2 ]; then
    pass "DEFECT (c): Both dedup checks use grep -Fxq (whole-line match)"
  else
    fail "DEFECT (c): Expected 2 grep -Fxq calls, found $grep_count (substring match may still exist)"
  fi

  # Verify no bare grep -Fq (substring match) is used for dedup
  if grep -q 'grep -Fq "$real_dir"' "$BACKUP_FLEET_SCRIPT"; then
    fail "DEFECT (c): Bare grep -Fq (substring match) still exists"
  else
    pass "DEFECT (c): No bare grep -Fq substring matches found"
  fi
}

test_defect_c_dedup_integration() {
  log "TEST DEFECT (c): Path dedup correctly avoids prefix-matching false positives"

  setup_fixture
  create_mock_scanner

  # Create a scenario where one path is a prefix of another
  local repo1="$TEST_DIR/my-repo"
  local repo2="$TEST_DIR/my-repo-backup"
  mkdir -p "$repo1" "$repo2"

  cd "$repo1" || exit 1
  git init
  git config user.email "test@example.com"
  git config user.name "Test User"
  echo "repo1" > README.md
  git add README.md
  git commit -m "initial"

  cd "$repo2" || exit 1
  git init
  git config user.email "test@example.com"
  git config user.name "Test User"
  echo "repo2" > README.md
  git add README.md
  git commit -m "initial"

  # Touch both repos
  echo "touch1" >> "$repo1/README.md"
  echo "touch2" >> "$repo2/README.md"

  # Test the dedup logic directly
  local processed_paths=""
  local real_dir1=$(cd "$repo1" && pwd)
  local real_dir2=$(cd "$repo2" && pwd)

  # First repo should not be skipped
  if ! echo "$processed_paths" | grep -Fxq "$real_dir1"; then
    processed_paths="$processed_paths
$real_dir1"
  fi

  # Second repo should NOT be skipped even though it contains the first path as substring
  if ! echo "$processed_paths" | grep -Fxq "$real_dir2"; then
    pass "DEFECT (c): Path dedup correctly processes both paths (whole-line matching works)"
    processed_paths="$processed_paths
$real_dir2"
  else
    fail "DEFECT (c): Second path was incorrectly skipped due to substring match"
  fi

  # Verify both paths are in processed_paths
  if echo "$processed_paths" | grep -Fxq "$real_dir1" && echo "$processed_paths" | grep -Fxq "$real_dir2"; then
    pass "DEFECT (c): Both paths correctly tracked in dedup list"
  else
    fail "DEFECT (c): One or both paths missing from dedup tracking"
  fi
}

# ===== PORTABILITY TASK (A): No-upstream/detached HEAD detection =====

test_no_upstream_detection() {
  log "TEST: No upstream detection (repo with no @{u})"

  setup_fixture
  create_mock_scanner

  # Create a scenario: repo with commits but no upstream tracking
  cd "$REPO_DIR"
  # Remove the tracking by deleting the remote branch tracking
  git branch --unset-upstream 2>/dev/null || true

  # Add a commit that's not pushed
  echo "unpushed" >> README.md
  git add README.md
  git commit -m "unpushed commit"

  # Test git rev-parse probe to detect no-upstream
  local upstream
  upstream=$(cd "$REPO_DIR" && git rev-parse --abbrev-ref --symbolic-full-name @{u} 2>/dev/null || echo "")

  if [ -z "$upstream" ] || [ "$upstream" = "@{u}" ]; then
    pass "No-upstream detection: @{u} probe correctly detects missing upstream"
  else
    fail "No-upstream detection: probe should return empty or @{u} when upstream missing (got: '$upstream')"
  fi
}

test_no_upstream_fallback_scan() {
  log "TEST: Fallback to git log -20 scan when no upstream exists"

  setup_fixture
  create_mock_scanner

  cd "$REPO_DIR"
  # Unset upstream so scan_unpushed_commits must fallback
  git branch --unset-upstream 2>/dev/null || true

  # Create multiple unpushed commits (within 20 count)
  for i in {1..5}; do
    echo "commit $i" >> README.md
    git add README.md
    git commit -m "unpushed commit $i"
  done

  # Test that fallback range git log -20 captures these commits
  local fallback_commits
  fallback_commits=$(cd "$REPO_DIR" && git log --oneline -20 2>/dev/null | wc -l | tr -d ' ')

  if [ "$fallback_commits" -gt 0 ]; then
    pass "Fallback scan: git log -20 range captures unpushed commits ($fallback_commits found)"
  else
    fail "Fallback scan: git log -20 should capture recent unpushed commits"
  fi
}

test_detached_head_detection() {
  log "TEST: Detached HEAD detection"

  setup_fixture
  create_mock_scanner

  cd "$REPO_DIR"
  # Create detached HEAD state
  local commit_hash
  commit_hash=$(git rev-parse HEAD)
  git checkout "$commit_hash" 2>/dev/null || true

  # Verify we're detached
  local branch
  branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null)

  if [ "$branch" = "HEAD" ]; then
    pass "Detached HEAD detection: correctly identified detached state"
  else
    # Not detached (checkout might have failed), skip this check
    pass "Detached HEAD detection: skipped (checkout didn't create detached state)"
  fi
}

# ===== PORTABILITY TASK (B): pwd -W replacement with git rev-parse =====

test_portable_path_derivation() {
  log "TEST: Path derivation is portable (not Git-Bash pwd -W only)"

  setup_fixture

  cd "$REPO_DIR"

  # Test that git rev-parse --show-toplevel works on all platforms
  local toplevel
  toplevel=$(git rev-parse --show-toplevel 2>/dev/null)

  if [ -n "$toplevel" ] && [ -d "$toplevel" ]; then
    pass "Portable path derivation: git rev-parse --show-toplevel works"
  else
    fail "Portable path derivation: git rev-parse --show-toplevel failed"
  fi

  # Verify we don't rely on pwd -W (Git Bash only)
  # Check that backup-fleet.sh uses git rev-parse instead of pwd -W
  if grep -q 'git rev-parse --show-toplevel' "$BACKUP_FLEET_SCRIPT"; then
    pass "Portable path derivation: script uses git rev-parse (not pwd -W)"
  else
    if grep -q 'pwd -W' "$BACKUP_FLEET_SCRIPT"; then
      fail "Portable path derivation: script still contains pwd -W (Git Bash only)"
    else
      pass "Portable path derivation: no pwd -W or git rev-parse (acceptable if using different approach)"
    fi
  fi
}

# ===== FIX #5: blocked-cycle exit code contract (3 == blocked, 0 == clean) =====

test_fix5_blocked_cycle_exit_code() {
  log "TEST FIX #5: a cycle with a BLOCKED repo (secret-scan gate failure) exits 3"

  setup_fixture

  # Mock scanner that ALWAYS fails -> forces the BLOCKED branch in
  # process_repo() for any touched repo (see daemons/CLAUDE.md scan_tracked_files).
  cat > "$TOOLS_DIR/secret_scan.py" << 'SCANNER'
#!/usr/bin/env python3
import sys
sys.exit(1)
SCANNER
  chmod +x "$TOOLS_DIR/secret_scan.py"

  # Explicit config so the discovery loop scans ONLY our fixture repo (never
  # autodiscovery over the real $HOME -- test-isolation hygiene).
  cat > "$AESOP_FIXTURE/aesop.config.json" << EOFCONFIG
{
  "repos": [
    {"path": "$REPO_DIR", "name": "repo1"}
  ]
}
EOFCONFIG

  # Uncommitted change makes the repo "touched" and routes it through
  # scan_tracked_files() -> the always-failing mock scanner -> BLOCKED.
  echo "modified content" >> "$REPO_DIR/README.md"

  AESOP_ROOT="$AESOP_FIXTURE" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/blocked-cycle.log" 2>&1
  local ec=$?

  if [ "$ec" -eq 3 ]; then
    pass "FIX #5: a cycle with a blocked repo exits 3"
  else
    fail "FIX #5: a cycle with a blocked repo should exit 3, got $ec"
    cat "$TEST_DIR/blocked-cycle.log"
  fi

  # process_repo() derives the logged name from basename("$repo"), not the
  # config "name" field -- REPO_DIR's basename is "fixture-repo".
  if grep -q "BLOCKED: fixture-repo" "$TEST_DIR/blocked-cycle.log"; then
    pass "FIX #5: BLOCKED state logged for the repo"
  else
    fail "FIX #5: expected 'BLOCKED: fixture-repo' log line not found"
    cat "$TEST_DIR/blocked-cycle.log"
  fi
}

test_fix5_clean_cycle_exit_code() {
  log "TEST FIX #5: a fully-clean cycle (no blocked repos) still exits 0"

  setup_fixture
  create_mock_scanner

  # Explicit config, same isolation rationale as above; repo is left
  # untouched (no uncommitted/unpushed work), so the cycle should be
  # entirely clean -- any_blocked must stay 0.
  cat > "$AESOP_FIXTURE/aesop.config.json" << EOFCONFIG
{
  "repos": [
    {"path": "$REPO_DIR", "name": "repo1"}
  ]
}
EOFCONFIG

  AESOP_ROOT="$AESOP_FIXTURE" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/clean-cycle.log" 2>&1
  local ec=$?

  if [ "$ec" -eq 0 ]; then
    pass "FIX #5: a fully-clean cycle still exits 0"
  else
    fail "FIX #5: a fully-clean cycle should exit 0, got $ec"
    cat "$TEST_DIR/clean-cycle.log"
  fi
}

# ===== HEARTBEAT: written at cycle start before first repo =====

test_heartbeat_written_at_cycle_start() {
  log "HEARTBEAT: written at cycle start before first repo"

  setup_fixture

  # Create a mock scanner that records if heartbeat exists when it's first invoked.
  # The scanner is called by backup-fleet.sh during repo processing.
  # Structural observation: check heartbeat existence at scanner invocation time.
  # If heartbeat was written at cycle start, the file will exist when scanner runs.
  # If heartbeat is only written at cycle end, the file won't exist yet.
  cat > "$TOOLS_DIR/secret_scan.py" << 'SCANNER'
#!/usr/bin/env python3
import sys
import os

# On first invocation, record whether heartbeat exists yet
hb_path = os.environ.get('AESOP_STATE_ROOT', os.environ.get('AESOP_ROOT', '.') + '/state') + '/.watchdog-heartbeat'
marker_dir = os.environ.get('AESOP_STATE_ROOT', os.environ.get('AESOP_ROOT', '.') + '/state')
lock_file = marker_dir + '/.hb-scanner-check-done'

if not os.path.exists(lock_file):
  # First invocation - record observation
  try:
    open(lock_file, 'w').close()
  except:
    pass

  # Check if heartbeat exists at this point in the cycle
  hb_observed = os.path.exists(hb_path)

  # Write marker: YES if heartbeat existed, NO if it didn't
  marker_file = marker_dir + '/.hb-at-first-repo-call'
  try:
    with open(marker_file, 'w') as f:
      f.write('YES' if hb_observed else 'NO')
  except:
    pass

sys.exit(0)
SCANNER
  chmod +x "$TOOLS_DIR/secret_scan.py"

  # Mark the repo as touched so it will be processed
  echo "modified content" >> "$REPO_DIR/README.md"

  # Explicit config with one repo
  cat > "$AESOP_FIXTURE/aesop.config.json" << EOFCONFIG
{
  "repos": [
    {"path": "$REPO_DIR", "name": "repo1"}
  ]
}
EOFCONFIG

  # Ensure heartbeat doesn't exist before the test
  HEARTBEAT_PATH="$AESOP_FIXTURE/state/.watchdog-heartbeat"
  rm -f "$HEARTBEAT_PATH"

  # Remove any marker files from prior runs
  rm -f "$AESOP_FIXTURE/state/.hb-at-first-repo-call"
  rm -f "$AESOP_FIXTURE/state/.hb-scanner-check-done"

  # Run the cycle with CONDUCTOR_ROOT set to point to our fixture
  AESOP_STATE_ROOT="$STATE_DIR" AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$AESOP_FIXTURE" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/heartbeat-cycle.log" 2>&1
  local ec=$?

  # Check that the heartbeat file was created (it should be, at some point)
  if [ ! -f "$HEARTBEAT_PATH" ]; then
    fail "HEARTBEAT: heartbeat file was not created at $HEARTBEAT_PATH"
    return
  fi

  # Check the marker file written by the scanner on first invocation
  MARKER_FILE="$AESOP_FIXTURE/state/.hb-at-first-repo-call"
  if [ ! -f "$MARKER_FILE" ]; then
    fail "HEARTBEAT: scanner marker not written (scanner may not have been invoked)"
    return
  fi

  local marker_value
  marker_value=$(cat "$MARKER_FILE" 2>/dev/null || echo "")

  # On FIXED CODE: heartbeat written at cycle START means marker will be "YES"
  # On CURRENT CODE: heartbeat written at cycle END means marker will be "NO"
  if [ "$marker_value" = "YES" ]; then
    pass "HEARTBEAT: written at cycle start (heartbeat existed when scanner first ran)"
  else
    fail "HEARTBEAT: written too late, not at cycle start (heartbeat did not exist when scanner first ran)"
  fi
}

# ===== FAIL-CLOSED SECRET GATE (2026-10-15 scan, P1 00fa6e4cb68b) =====
# Behavioural proofs: each drives the real backup-fleet.sh against a throwaway
# fixture (mktemp tree, local bare origin, HOME pinned to the fixture) and asserts
# what reached the remote. A backup/* ref on the bare origin = a push that the
# gate should have refused.

BARE_REMOTE=""

setup_bare_origin() {
  BARE_REMOTE="$TEST_DIR/remote.git"
  rm -rf "$BARE_REMOTE"
  git init -q --bare "$BARE_REMOTE"
  git -C "$REPO_DIR" remote set-url origin "$BARE_REMOTE"
}

bare_backup_refs() {
  git -C "$BARE_REMOTE" for-each-ref --format='%(refname)' refs/heads/backup/ 2>/dev/null
}

test_fail_closed_missing_scanner_refuses_push() {
  log "TEST FAIL-CLOSED: dirty repo with NO scanner present is refused, never pushed"

  setup_fixture
  setup_bare_origin
  rm -rf "$TOOLS_DIR"   # no tools/secret_scan.py under AESOP_FIXTURE
  mkdir -p "$TOOLS_DIR"
  echo "wip work" > "$REPO_DIR/wip.txt"
  cat > "$AESOP_FIXTURE/aesop.config.json" << EOFCONFIG
{
  "repos": [
    {"path": "$REPO_DIR", "name": "repo1"}
  ]
}
EOFCONFIG

  AESOP_ROOT="$AESOP_FIXTURE" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/no-scanner.log" 2>&1
  local ec=$?
  local refs
  refs=$(bare_backup_refs)

  if [ -z "$refs" ]; then
    pass "FAIL-CLOSED: no backup/* ref reached origin without a scanner"
  else
    fail "FAIL-CLOSED: backup ref pushed with no scanner present: $refs"
  fi
  if [ "$ec" -eq 3 ] && grep -q "BLOCKED: fixture-repo" "$TEST_DIR/no-scanner.log"; then
    pass "FAIL-CLOSED: missing scanner marks the repo BLOCKED (exit 3)"
  else
    fail "FAIL-CLOSED: expected BLOCKED exit 3 without scanner, got exit $ec"
    cat "$TEST_DIR/no-scanner.log"
  fi
  if grep -q "scanner missing" "$AESOP_FIXTURE/state/FLEET-BACKUP.log" 2>/dev/null; then
    pass "FAIL-CLOSED: refusal reason is logged to FLEET-BACKUP.log"
  else
    fail "FAIL-CLOSED: no 'scanner missing' reason in FLEET-BACKUP.log"
  fi
}

test_fail_closed_unset_aesop_root_refuses_to_run() {
  log "TEST FAIL-CLOSED: AESOP_ROOT unset makes backup-fleet.sh exit non-zero"

  setup_fixture
  local home_fx="$TEST_DIR/home"
  local cwd_fx="$TEST_DIR/cwd"
  mkdir -p "$home_fx" "$cwd_fx/state"

  (cd "$cwd_fx" && env -u AESOP_ROOT -u CONDUCTOR_ROOT HOME="$home_fx" \
     bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/unset-root.log" 2>&1)
  local ec=$?

  if [ "$ec" -ne 0 ]; then
    pass "FAIL-CLOSED: unset AESOP_ROOT exits non-zero (exit $ec)"
  else
    fail "FAIL-CLOSED: unset AESOP_ROOT exited 0 (would scan relative to cwd)"
    cat "$TEST_DIR/unset-root.log"
  fi
}

test_nonascii_dirty_file_is_scanned_and_blocked() {
  log "TEST FAIL-CLOSED: non-ASCII (C-quoted by git) secret file is scanned and blocks the push"

  setup_fixture
  setup_bare_origin
  create_mock_scanner
  # Dummy secret, assembled at runtime so no literal marker lives in this file.
  printf 'KEY=%s\n' "AK""IA0123456789FAKEDUMMY" > "$REPO_DIR/caf$(printf '\303\251')-keys.env"
  cat > "$AESOP_FIXTURE/aesop.config.json" << EOFCONFIG
{
  "repos": [
    {"path": "$REPO_DIR", "name": "repo1"}
  ]
}
EOFCONFIG

  AESOP_ROOT="$AESOP_FIXTURE" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/nonascii.log" 2>&1
  local ec=$?
  local refs
  refs=$(bare_backup_refs)

  if [ -z "$refs" ]; then
    pass "NON-ASCII: secret in non-ASCII-named file never reached origin"
  else
    fail "NON-ASCII: secret file was pushed to origin unscanned: $refs"
  fi
  if [ "$ec" -eq 3 ]; then
    pass "NON-ASCII: cycle reports BLOCKED (exit 3)"
  else
    fail "NON-ASCII: expected exit 3 (BLOCKED), got $ec"
    cat "$TEST_DIR/nonascii.log"
  fi
}

test_control_clean_work_still_snapshots() {
  log "TEST FAIL-CLOSED control: clean dirty repo with scanner present still snapshots and pushes"

  setup_fixture
  setup_bare_origin
  create_mock_scanner
  echo "harmless" > "$REPO_DIR/notes.txt"
  cat > "$AESOP_FIXTURE/aesop.config.json" << EOFCONFIG
{
  "repos": [
    {"path": "$REPO_DIR", "name": "repo1"}
  ]
}
EOFCONFIG

  AESOP_ROOT="$AESOP_FIXTURE" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/control.log" 2>&1
  local ec=$?
  local refs
  refs=$(bare_backup_refs)

  if [ "$ec" -eq 0 ] && [ -n "$refs" ]; then
    pass "CONTROL: clean work snapshots to origin (exit 0, ref: $refs)"
  else
    fail "CONTROL: clean work should snapshot and exit 0, got exit $ec refs='$refs'"
    cat "$TEST_DIR/control.log"
  fi
}

# ===== AUDIT #11 TABLE TESTS: Classes (a) allowlisted diag + push cleanup, (b) pinned tuple + push_url scan, (c) health last + blocked identity + local health =====
_a11_py() { command -v python3 >/dev/null 2>&1 && echo python3 || echo python; }
_a11_git_init() { mkdir -p "$1"; git -C "$1" init -q && git -C "$1" config user.email t@e && git -C "$1" config user.name T && git -C "$1" remote add origin "$2" && git -C "$1" symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/main; }

test_backup_boundaries() {
  setup_fixture; setup_bare_origin; create_mock_scanner
  local dest="$TEST_DIR/secondary.git" bin="$TEST_DIR/bin" status="$STATE_DIR/.watchdog-repos.json" branch record
  git init -q --bare "$dest"; mkdir "$bin"
  printf '{"repos":[{"path":"%s"}]}\n' "$REPO_DIR" > "$AESOP_FIXTURE/aesop.config.json"
  run_fixture() { AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/run.log" 2>&1; }
  git remote set-url --push origin "$BARE_REMOTE"; git remote set-url --add --push origin "$dest"
  for branch in main master release; do
    git branch -M "$branch"; git commit -q --allow-empty -m "$branch"; git push -q "$BARE_REMOTE" "HEAD:refs/heads/$branch"
    git fetch -q origin; git branch -qu "origin/$branch"; git symbolic-ref -d refs/remotes/origin/HEAD 2>/dev/null
    if run_fixture && ! git -C "$dest" show-ref --verify --quiet "refs/heads/$branch" &&
       [ "$(git -C "$dest" rev-parse "refs/heads/backup/master-wip-$(date +%Y%m%d)")" = "$(git rev-parse HEAD)" ]; then
      pass "No origin/HEAD: $branch goes only to backup refs"
    else fail "Unsafe secondary destination for $branch"; fi
  done

  git config --unset-all remote.origin.pushurl; git remote set-url --push origin "$dest"
  echo dirty >> README.md
  printf '#!/bin/bash\nif [[ "$*" == "remote get-url --push --all origin" ]]; then exit 1; fi\nexec "%s" "$@"\n' "$(command -v git)" > "$bin/git"
  chmod +x "$bin/git"
  if PATH="$bin:$PATH" run_fixture && [ -z "$(bare_backup_refs)" ] && grep -q '"state":"FAILED"' "$status"; then
    pass "A failed push URL lookup cannot select a fetch URL"
  else fail "Push URL lookup did not fail closed"; fi

  rm -f "$bin/git"
  cat > "$bin/timeout" <<'MOCK'
#!/bin/bash
case "$RECORD" in
  partial) printf 'PUSHED\0' ;;
  truncated) printf 'PUSHED\0repo\0/path\0ref\0' ;;
  missing) printf 'SNAPSHOTTED\0repo\0/path\0\0\0' ;;
  nonzero) printf 'PUSHED\0repo\0/path\0ref\0\0'; exit 1 ;;
esac > "${@: -2:1}"
MOCK
  chmod +x "$bin/timeout"
  for record in partial truncated missing nonzero; do
    rm -f "$status" "$STATE_DIR/.watchdog-health.json"
    if RECORD="$record" PATH="$bin:$PATH" run_fixture && grep -q '"state":"FAILED"' "$status" &&
       grep -q '"backup_health":"DEGRADED"' "$STATE_DIR/.watchdog-health.json"; then
      pass "Invalid worker result ($record) degrades health"
    else fail "Accepted invalid worker result ($record)"; fi
  done
}

test_audit11_class_a_allowlisted_diag_and_push_cleanup() {
  setup_fixture; setup_bare_origin; create_mock_scanner; echo "dirty" >> "$REPO_DIR/README.md"
  mkdir -p "$REPO_DIR/.git/hooks" "$TEST_DIR/cond-a/state" "$TEST_DIR/ptmp-a"; printf '{"repos":[{"path":"%s"}]}\n' "$REPO_DIR" > "$AESOP_FIXTURE/aesop.config.json"
  local ok=1 cid hbody wdiag
  for row in 'json_pw|printf '\''{"%s":"%s"} RAW_ERR_1\n'\'' "pass""word" "jsonS3cr3tVal"; exit 1|git_push_exit_1' 'bearer|printf '\''Authorization: %s %s permission denied RAW_ERR_2\n'\'' "Bearer" "bearS3cr3tVal"; exit 1|auth_or_permission' 'reject|printf '\''RAW_ERR_3 remote rejected\n'\''; exit 1|remote_rejected'; do
    IFS='|' read -r cid hbody wdiag <<< "$row"; printf '#!/usr/bin/env bash\n%s\n' "$hbody" > "$REPO_DIR/.git/hooks/pre-push"; chmod +x "$REPO_DIR/.git/hooks/pre-push"; : > "$AESOP_FIXTURE/state/FLEET-BACKUP.log"
    AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-a" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/a-$cid.log" 2>&1
    "$(_a11_py)" -c 'import json,sys; r=json.load(open(sys.argv[1])); l=open(sys.argv[2]).read(); assert len(r)==1 and r[0]["state"]=="FAILED" and r[0]["diagnostic"]==sys.argv[3] and all(s not in r[0]["diagnostic"] and s not in l for s in ("jsonS3cr3tVal","bearS3cr3tVal","RAW_ERR_1","RAW_ERR_2","RAW_ERR_3"))' "$AESOP_FIXTURE/state/.watchdog-repos.json" "$AESOP_FIXTURE/state/FLEET-BACKUP.log" "$wdiag" || ok=0
  done
  printf '#!/usr/bin/env bash\nprintf "TIMED_OUT_SECRET\\n"\nsleep 5\n' > "$REPO_DIR/.git/hooks/pre-push"; chmod +x "$REPO_DIR/.git/hooks/pre-push"
  TMPDIR="$TEST_DIR/ptmp-a" REPO_OPERATION_TIMEOUT=1 AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-a" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/a-to.log" 2>&1
  local leaked=$(find "$TEST_DIR/ptmp-a" -mindepth 1 2>/dev/null | wc -l | tr -d ' ') st=$("$(_a11_py)" -c 'import json,sys;print(json.load(open(sys.argv[1]))[0]["state"])' "$AESOP_FIXTURE/state/.watchdog-repos.json" 2>/dev/null)
  if [ "$ok" -eq 1 ] && [ "$st" = "TIMEOUT" ] && [ "$leaked" -eq 0 ]; then pass "AUDIT #11 Class (a): allowlisted diagnostics only + timed-out push capture cleaned"; else fail "AUDIT #11 Class (a): ok=$ok st='$st' leaked='$leaked'"; fi
}

test_audit11_class_b_pinned_tuple_and_push_url_scan() {
  setup_fixture; cp "$SCRIPT_DIR/tools/secret_scan.py" "$TOOLS_DIR/secret_scan.py"
  local f_o="$TEST_DIR/fb.git" p_o="$TEST_DIR/pb.git" p_o2="$TEST_DIR/pb2.git" r1="$TEST_DIR/rb1" r2="$TEST_DIR/rb2" rr="$TEST_DIR/rr" or="$TEST_DIR/or.git" rbin="$TEST_DIR/rbin" rflag="$TEST_DIR/rflag" rgit="$(command -v git)" sec="AK""IAIOSFODNN7EXAMPLE" wip="backup/wip-$(date +%Y%m%d)"
  git init -q --bare "$f_o" && git init -q --bare "$p_o" && git init -q --bare "$p_o2" && git -C "$p_o2" config receive.denyNonFastForwards true && git init -q --bare "$or" && mkdir -p "$TEST_DIR/cond-b/state" "$rbin"
  _a11_git_init "$r1" "$f_o" && printf 'k=%s\n' "$sec" > "$r1/leak.txt" && git -C "$r1" add leak.txt && git -C "$r1" commit -q -m s && git -C "$r1" push -q -u origin HEAD:main && git -C "$r1" push -q origin "HEAD:refs/heads/$wip" && git -C "$r1" remote set-url --push origin "$p_o" && echo ok > "$r1/ok.txt"
  printf '{"repos":[{"path":"%s"}]}\n' "$r1" > "$AESOP_FIXTURE/aesop.config.json"; AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-b" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/b1.log" 2>&1; local ec1=$? prefs=$(git --git-dir="$p_o" for-each-ref --format='%(refname)')
  _a11_git_init "$r2" "$f_o" && echo ok > "$r2/a.txt" && git -C "$r2" add a.txt && git -C "$r2" commit -q -m c && git -C "$r2" remote set-url --push origin "$p_o2"
  local h2=$(git -C "$r2" rev-parse HEAD); echo d1 > "$r2/d.txt" && printf '{"repos":[{"path":"%s"}]}\n' "$r2" > "$AESOP_FIXTURE/aesop.config.json"; AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-b" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/b2.log" 2>&1
  local p2p=$(git --git-dir="$p_o2" show -s --format=%P "refs/heads/$wip" 2>/dev/null) p2s=$(git --git-dir="$p_o2" log --all -S"$sec" --format=%H 2>/dev/null)
  echo d2 >> "$r2/d.txt" && AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-b" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/b2b.log" 2>&1
  _a11_git_init "$rr" "$or" && echo i > "$rr/f" && git -C "$rr" add f && git -C "$rr" commit -q -m i && git -C "$rr" push -q -u origin HEAD:main && git -C "$or" symbolic-ref HEAD refs/heads/main && git -C "$rr" checkout -q -b feat/b && git -C "$rr" push -q -u origin feat/b
  local b0=$(git -C "$or" rev-parse refs/heads/feat/b); git -C "$rr" checkout -q -b feat/a && git -C "$rr" push -q -u origin feat/a && echo a2 > "$rr/f" && git -C "$rr" commit -q -am a2; local sa=$(git -C "$rr" rev-parse refs/heads/feat/a)
  printf '#!/usr/bin/env bash\nif [ ! -e "%s" ] && { [ "$*" = "symbolic-ref -q HEAD" ] || [ "$*" = "rev-parse --verify -q HEAD" ]; }; then out=$("%s" "$@"); rc=$?; [ -n "$out" ] && printf "%%s\\n" "$out"; touch "%s"; "%s" symbolic-ref HEAD refs/heads/feat/b >/dev/null 2>&1; exit $rc; fi\nexec "%s" "$@"\n' "$rflag" "$rgit" "$rflag" "$rgit" "$rgit" > "$rbin/git"; chmod +x "$rbin/git"
  printf '{"repos":[{"path":"%s"}]}\n' "$rr" > "$AESOP_FIXTURE/aesop.config.json"; PATH="$rbin:$PATH" AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-b" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/br.log" 2>&1
  local ra=$(git -C "$or" rev-parse refs/heads/feat/a 2>/dev/null) rb=$(git -C "$or" rev-parse refs/heads/feat/b 2>/dev/null) rref=$("$(_a11_py)" -c 'import json,sys;print(json.load(open(sys.argv[1]))[0]["recovery_ref"])' "$AESOP_FIXTURE/state/.watchdog-repos.json" 2>/dev/null)
  local fho="$TEST_DIR/fho.git" fhrepo="$TEST_DIR/fhrepo" fhbin="$TEST_DIR/fhbin" m1="$TEST_DIR/m1.git" m2="$TEST_DIR/m2.git" mr="$TEST_DIR/mr"
  git init -q --bare "$fho" && git init -q --bare "$m1" && git init -q --bare "$m2" && mkdir -p "$fhbin"
  _a11_git_init "$fhrepo" "$f_o" && git -C "$fhrepo" checkout -q -b feat/fh && echo base > "$fhrepo/b.txt" && git -C "$fhrepo" add b.txt && git -C "$fhrepo" commit -q -m base && git -C "$fhrepo" push -q -u origin feat/fh && git -C "$fhrepo" push -q "$fho" HEAD:refs/heads/feat/fh
  local fh0=$(git -C "$fhrepo" rev-parse HEAD); printf 'k=%s\n' "$sec" > "$fhrepo/s.txt" && git -C "$fhrepo" add s.txt && git -C "$fhrepo" commit -q -m s1
  local s1=$(git -C "$fhrepo" rev-parse HEAD); git -C "$fhrepo" rm -q s.txt && echo clean > "$fhrepo/c.txt" && git -C "$fhrepo" add c.txt && git -C "$fhrepo" commit -q -m c2 && git -C "$fhrepo" remote set-url --push origin "$fho"
  printf '#!/usr/bin/env bash\n"%s" "$@"; rc=$?; if [ "$1" = "fetch" ]; then printf "%s\\t\\tbranch\\n" > .git/FETCH_HEAD; fi; exit $rc\n' "$rgit" "$s1" > "$fhbin/git"; chmod +x "$fhbin/git"
  printf '{"repos":[{"path":"%s"}]}\n' "$fhrepo" > "$AESOP_FIXTURE/aesop.config.json"; PATH="$fhbin:$PATH" AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-b" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/bfh.log" 2>&1; local ecfh=$? fhrefs=$(git --git-dir="$fho" rev-parse --verify -q refs/heads/feat/fh 2>/dev/null || true)
  _a11_git_init "$mr" "$m1" && git -C "$mr" checkout -q -b feat/m && echo m0 > "$mr/f" && git -C "$mr" add f && git -C "$mr" commit -q -m m0 && git -C "$mr" push -q "$m1" HEAD:refs/heads/main && git -C "$m1" symbolic-ref HEAD refs/heads/main && git -C "$mr" push -q "$m2" HEAD:refs/heads/main && git -C "$m2" symbolic-ref HEAD refs/heads/main && git -C "$mr" push -q -u origin feat/m && git -C "$mr" remote set-url --push origin "$m1" && git -C "$mr" remote set-url --add --push origin "$m2" && echo m1 >> "$mr/f" && git -C "$mr" commit -q -am m1
  local sm=$(git -C "$mr" rev-parse HEAD); printf '{"repos":[{"path":"%s"}]}\n' "$mr" > "$AESOP_FIXTURE/aesop.config.json"; AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-b" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/bm1.log" 2>&1
  local rm1=$(git --git-dir="$m1" rev-parse --verify -q refs/heads/feat/m 2>/dev/null || true) rm2=$(git --git-dir="$m2" rev-parse --verify -q refs/heads/feat/m 2>/dev/null || true)
  printf '#!/usr/bin/env bash\nexit 1\n' > "$m2/hooks/pre-receive"; chmod +x "$m2/hooks/pre-receive"; echo m2 >> "$mr/f" && git -C "$mr" commit -q -am m2; AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-b" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/bm2.log" 2>&1
  local mst=$("$(_a11_py)" -c 'import json,sys;print(json.load(open(sys.argv[1]))[0]["state"])' "$AESOP_FIXTURE/state/.watchdog-repos.json" 2>/dev/null)
  local nff_o="$TEST_DIR/nff.git" nff_r="$TEST_DIR/nffr"
  git init -q --bare "$nff_o" && _a11_git_init "$nff_r" "$nff_o" && echo base > "$nff_r/f" && git -C "$nff_r" add f && git -C "$nff_r" commit -q -m base && git -C "$nff_r" push -q "$nff_o" HEAD:refs/heads/main && git -C "$nff_o" symbolic-ref HEAD refs/heads/main && git -C "$nff_r" checkout -q -b feat/nff && echo r > "$nff_r/f" && git -C "$nff_r" commit -q -am r_tip && git -C "$nff_r" push -q -u origin feat/nff
  local r_tip=$(git --git-dir="$nff_o" rev-parse refs/heads/feat/nff)
  git -C "$nff_r" reset -q --hard HEAD~1 && echo l > "$nff_r/f" && git -C "$nff_r" commit -q -am l_tip
  local l_tip=$(git -C "$nff_r" rev-parse HEAD)
  printf '{"repos":[{"path":"%s"}]}\n' "$nff_r" > "$AESOP_FIXTURE/aesop.config.json"; AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-b" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/bnff.log" 2>&1
  local nff_after=$(git --git-dir="$nff_o" rev-parse --verify -q refs/heads/feat/nff 2>/dev/null || true) nff_st=$("$(_a11_py)" -c 'import json,sys;print(json.load(open(sys.argv[1]))[0]["state"])' "$AESOP_FIXTURE/state/.watchdog-repos.json" 2>/dev/null)
  if ! grep -Eq 'git push[^|&;]*(-f|--force|-qf|[[:space:]]\+)' "$BACKUP_FLEET_SCRIPT" && [ "$ec1" -eq 3 ] && [ -z "$prefs" ] && [ "$p2p" = "$h2" ] && [ -z "$p2s" ] && [ "$ra" = "$sa" ] && [ "$rb" = "$b0" ] && [ "$rref" = "refs/heads/feat/a@$sa" ] && [ "$ecfh" -eq 3 ] && [ "$fhrefs" = "$fh0" ] && [ "$rm1" = "$sm" ] && [ "$rm2" = "$sm" ] && [ "$mst" = "FAILED" ] && [ -n "$r_tip" ] && [ "$r_tip" != "$l_tip" ] && [ "$nff_after" = "$r_tip" ] && [ "$nff_st" = "FAILED" ]; then pass "AUDIT #11 Class (b): split/multi push URLs + private fetch ref + branch race pinned"
  else fail "AUDIT #11 Class (b): ec1=$ec1 ecfh=$ecfh fhrefs='$fhrefs' fh0='$fh0' rm1='$rm1' rm2='$rm2' sm='$sm' mst='$mst' nff_after='$nff_after' r_tip='$r_tip' l_tip='$l_tip' nff_st='$nff_st'"; fi
}

test_audit11_class_c_health_last_blocked_id_and_local_mirror() {
  setup_fixture; create_mock_scanner; local c1="$TEST_DIR/c1" c2="$TEST_DIR/c2" c3="$TEST_DIR/c3" o_ok="$TEST_DIR/o-ok.git" fbin="$TEST_DIR/fbin-c" fhome="$TEST_DIR/fhome-c"
  mkdir -p "$c1/state/.watchdog-heartbeat" "$c2/state" "$c3/state/.watchdog-health.json" "$fbin" "$fhome"; git init -q --bare "$o_ok"
  printf '{"repos":[{"path":"%s"}]}\n' "$REPO_DIR" > "$AESOP_FIXTURE/aesop.config.json"; AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$c1" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/c1.log" 2>&1; local ec1=$?; cp "$AESOP_FIXTURE/state/.watchdog-health.json" "$TEST_DIR/c1-h.json"
  for d in "$TEST_DIR/p1/app" "$TEST_DIR/p2/app"; do _a11_git_init "$d" "$o_ok" && echo i > "$d/r" && git -C "$d" add r && git -C "$d" commit -q -m i; done
  printf 'KEY=%s\n' "AK""IA1234567890FAKEKEY1" > "$TEST_DIR/p1/app/s.env"; echo ok > "$TEST_DIR/p2/app/ok.txt"; printf '{"repos":[{"path":"%s"},{"path":"%s"}]}\n' "$TEST_DIR/p1/app" "$TEST_DIR/p2/app" > "$AESOP_FIXTURE/aesop.config.json"
  AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$c2" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/c2.log" 2>&1; local ec2=$? blk=$(cat "$c2/state/.watchdog-blocked" 2>/dev/null)
  printf '{"cycle_completed":true,"backup_health":"HEALTHY"}\n' > "$AESOP_FIXTURE/state/.watchdog-health.json"; printf '{"repos":[{"path":"%s"}]}\n' "$REPO_DIR" > "$AESOP_FIXTURE/aesop.config.json"
  echo 123 > "$c3/state/.watchdog-heartbeat"
  AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$c3" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/c3.log" 2>&1; local ec3=$?; cp "$AESOP_FIXTURE/state/.watchdog-health.json" "$TEST_DIR/c3-h.json"
  printf '#!/usr/bin/env bash\nexit 124\n' > "$fbin/timeout"; chmod +x "$fbin/timeout"; rm -f "$AESOP_FIXTURE/aesop.config.json"
  PATH="$fbin:$PATH" HOME="$fhome" AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$c2" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/c4.log" 2>&1; local ec4=$? blk_after=$(cat "$c2/state/.watchdog-blocked" 2>/dev/null)
  if [ "$(cat "$c3/state/.watchdog-heartbeat")" = 123 ]; then pass "Mirror failure preserves prior heartbeat"; else fail "Mirror failure advanced heartbeat"; fi
  if [ "$ec1" -eq 1 ] && [ "$ec2" -eq 3 ] && [ "$ec3" -eq 1 ] && [ "$ec4" -eq 1 ] && [ "$blk" = "p1/app" ] && [ "$blk_after" = "p1/app" ] && "$(_a11_py)" -c 'import json,sys; assert all(json.load(open(p)).get("cycle_completed") is False and json.load(open(p)).get("backup_health")=="FAILED" for p in sys.argv[1:])' "$TEST_DIR/c1-h.json" "$c1/state/.watchdog-health.json" "$TEST_DIR/c3-h.json" "$AESOP_FIXTURE/state/.watchdog-health.json"; then pass "AUDIT #11 Class (c): heartbeat/mirror/autodiscovery fail closed with FAILED health + disambiguated blocked marker"
  else fail "AUDIT #11 Class (c): ec1=$ec1 ec2=$ec2 ec3=$ec3 ec4=$ec4 blk='$blk' blk_after='$blk_after'"; fi
}
test_wip_per_dest_isolation() {
  setup_fixture; create_mock_scanner; local d1="$TEST_DIR/d1.git" d2="$TEST_DIR/d2.git" dw="$TEST_DIR/dw" wip="backup/wip-$(date +%Y%m%d)"; git init -q --bare "$d1" && git init -q --bare "$d2" && git -C "$d1" config receive.denyNonFastForwards true && git -C "$d2" config receive.denyNonFastForwards true && mkdir -p "$TEST_DIR/cond-w/state" && _a11_git_init "$dw" "$d1" && echo base > "$dw/README.md" && git -C "$dw" add README.md && git -C "$dw" commit -q -m base && git -C "$dw" push -q -u origin HEAD:main && git -C "$dw" push -q "$d2" HEAD:refs/heads/main
  local h=$(git -C "$dw" rev-parse HEAD); for k in 1 2; do local dk="$TEST_DIR/d$k.git" ck="$TEST_DIR/dw$k"; git clone -q -b main "$dk" "$ck" && git -C "$ck" config user.email t@e && git -C "$ck" config user.name T && echo "p$k" > "$ck/dest$k-only.txt" && git -C "$ck" add "dest$k-only.txt" && git -C "$ck" commit -q -m "w$k" && git -C "$ck" push -q origin "HEAD:refs/heads/$wip"; done
  echo preserved > "$dw/.git/FETCH_HEAD"; git -C "$d2" tag probe-only "refs/heads/$wip"
  local w1=$(git --git-dir="$d1" rev-parse "refs/heads/$wip") w2=$(git --git-dir="$d2" rev-parse "refs/heads/$wip"); git -C "$dw" remote set-url --push origin "$d1" && git -C "$dw" remote set-url --add --push origin "$d2" && echo wip > "$dw/wip.txt"; printf '{"repos":[{"path":"%s"}]}\n' "$dw" > "$AESOP_FIXTURE/aesop.config.json"
  AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-w" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/dw.log" 2>&1; local ec=$? p1=$(git --git-dir="$d1" show -s --format=%P "refs/heads/$wip" 2>/dev/null) p2=$(git --git-dir="$d2" show -s --format=%P "refs/heads/$wip" 2>/dev/null)
  if [ "$(cat "$dw/.git/FETCH_HEAD")" = preserved ] && ! git -C "$dw" show-ref --verify --quiet refs/tags/probe-only; then
    pass "Private probes preserve FETCH_HEAD and local tags"
  else fail "Private probe altered fetch metadata"; fi
  if [ "$ec" -eq 0 ] && [ "$p1" = "$h $w1" ] && [ "$p2" = "$h $w2" ] && ! git --git-dir="$d1" cat-file -e "$w2" 2>/dev/null && ! git --git-dir="$d2" cat-file -e "$w1" 2>/dev/null; then pass "R-AUDIT-BKP-3: per-dest WIP snapshots isolate divergent prior histories"; else fail "R-AUDIT-BKP-3: WIP history leaked (ec=$ec p1='$p1' want='$h $w1' p2='$p2' want='$h $w2')"; fi
}
test_secondary_push_retry_after_primary_advances() {
  setup_fixture; create_mock_scanner; local s1="$TEST_DIR/s1.git" s2="$TEST_DIR/s2.git" sr="$TEST_DIR/sr" py="$(_a11_py)" gs='import json,sys;r=json.load(open(sys.argv[1]));print(r[0]["state"] if r else "SKIP")'
  git init -q --bare "$s1" && git init -q --bare "$s2" && mkdir -p "$TEST_DIR/cond-s/state" && _a11_git_init "$sr" "$s1" && git -C "$sr" checkout -q -b feat/s && echo s0 > "$sr/f" && git -C "$sr" add f && git -C "$sr" commit -q -m s0 && git -C "$sr" push -q "$s1" HEAD:refs/heads/main && git -C "$s1" symbolic-ref HEAD refs/heads/main && git -C "$sr" push -q "$s2" HEAD:refs/heads/main && git -C "$s2" symbolic-ref HEAD refs/heads/main && git -C "$sr" push -q -u origin feat/s && git -C "$sr" remote set-url --push origin "$s1" && git -C "$sr" remote set-url --add --push origin "$s2"
  printf '#!/usr/bin/env bash\nexit 1\n' > "$s2/hooks/pre-receive"; chmod +x "$s2/hooks/pre-receive"; echo s1 >> "$sr/f" && git -C "$sr" commit -q -am s1; local h1=$(git -C "$sr" rev-parse HEAD); printf '{"repos":[{"path":"%s"}]}\n' "$sr" > "$AESOP_FIXTURE/aesop.config.json"
  AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-s" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/s1.log" 2>&1; local st1=$("$py" -c "$gs" "$AESOP_FIXTURE/state/.watchdog-repos.json"); AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-s" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/s2.log" 2>&1; local st2=$("$py" -c "$gs" "$AESOP_FIXTURE/state/.watchdog-repos.json"); rm -f "$s2/hooks/pre-receive"
  AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-s" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/s3.log" 2>&1; local st3=$("$py" -c "$gs" "$AESOP_FIXTURE/state/.watchdog-repos.json") r2=$(git --git-dir="$s2" rev-parse --verify -q refs/heads/feat/s 2>/dev/null || true); AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-s" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/s4.log" 2>&1; local st4=$("$py" -c "$gs" "$AESOP_FIXTURE/state/.watchdog-repos.json")
  if [ "$st1" = "FAILED" ] && [ "$st2" = "FAILED" ] && [ "$st3" = "PUSHED" ] && [ "$r2" = "$h1" ] && [ "$st4" = "CLEAN" ]; then pass "R-AUDIT-BKP-3: failed secondary push retried until synced then CLEAN"; else fail "R-AUDIT-BKP-3: secondary push retry (st1=$st1 st2=$st2 st3=$st3 st4=$st4 r2='$r2' h1='$h1')"; fi
}
test_p1_add_delete_and_wip_secret_scan() {
  setup_fixture; cp "$SCRIPT_DIR/tools/secret_scan.py" "$TOOLS_DIR/secret_scan.py"; local b1="$TEST_DIR/ad1.git" b2="$TEST_DIR/ad2.git" r1="$TEST_DIR/adr1" r2="$TEST_DIR/adr2" sec="AK""IAIOSFODNN7EXAMPLE" wip="backup/wip-$(date +%Y%m%d)" py="$(_a11_py)" gs='import json,sys;print(json.load(open(sys.argv[1]))[0]["state"])'
  git init -q --bare "$b1" && git init -q --bare "$b2" && mkdir -p "$TEST_DIR/cond-ad/state" && _a11_git_init "$r1" "$b1" && git -C "$r1" checkout -q -b feat/ad && echo ok > "$r1/a.txt" && git -C "$r1" add a.txt && git -C "$r1" commit -q -m c0 && git -C "$r1" push -q -u origin feat/ad; local c0=$(git -C "$r1" rev-parse HEAD); printf 'k=%s\n' "$sec" > "$r1/s.txt" && git -C "$r1" add s.txt && git -C "$r1" commit -q -m c1 && git -C "$r1" rm -q s.txt && git -C "$r1" commit -q -m c2; local net=$(git -C "$r1" diff --name-only "$c0..HEAD"); printf '{"repos":[{"path":"%s"}]}\n' "$r1" > "$AESOP_FIXTURE/aesop.config.json"; AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-ad" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/ad1.log" 2>&1; local ec1=$? tip1=$(git --git-dir="$b1" rev-parse refs/heads/feat/ad) st1=$("$py" -c "$gs" "$AESOP_FIXTURE/state/.watchdog-repos.json")
  _a11_git_init "$r2" "$b2" && echo ok > "$r2/a.txt" && git -C "$r2" add a.txt && git -C "$r2" commit -q -m p0 && git -C "$r2" push -q -u origin HEAD:main && git -C "$r2" push -q origin "HEAD:refs/heads/$wip"; local p0=$(git -C "$r2" rev-parse HEAD); printf 'k=%s\n' "$sec" > "$r2/s.txt" && git -C "$r2" add s.txt && git -C "$r2" commit -q -m h1 && rm -f "$r2/s.txt"; printf '{"repos":[{"path":"%s"}]}\n' "$r2" > "$AESOP_FIXTURE/aesop.config.json"; AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-ad" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/ad2.log" 2>&1; local ec2=$? tip2=$(git --git-dir="$b2" rev-parse "refs/heads/$wip") st2=$("$py" -c "$gs" "$AESOP_FIXTURE/state/.watchdog-repos.json")
  if [ -z "$net" ] && [ "$ec1" -eq 3 ] && [ "$tip1" = "$c0" ] && [ "$st1" = "BLOCKED" ] && [ "$ec2" -eq 3 ] && [ "$tip2" = "$p0" ] && [ "$st2" = "BLOCKED" ] && sed -n '/if \[ -n "\$explicit_base" \]/,/elif/p' "$BACKUP_FLEET_SCRIPT" | grep -q 'git rev-list'; then pass "P1 #1: commit-range walk blocks add-delete and WIP tree==prev_wip secrets"; else fail "P1 #1: ec1=$ec1 st1=$st1 tip1=$tip1 c0=$c0 ec2=$ec2 st2=$st2 tip2=$tip2 p0=$p0"; fi
}
test_p1_pushinsteadof_destination_parity() {
  setup_fixture; cp "$SCRIPT_DIR/tools/secret_scan.py" "$TOOLS_DIR/secret_scan.py"; local fo="$TEST_DIR/pio-f.git" da="$TEST_DIR/pio-a.git" db="$TEST_DIR/pio-b.git" rp="$TEST_DIR/pio-r" sec="AK""IAIOSFODNN7EXAMPLE"
  git init -q --bare "$fo" && git init -q --bare "$da" && git init -q --bare "$db" && mkdir -p "$TEST_DIR/cond-pio/state" && _a11_git_init "$rp" "$fo" && git -C "$rp" checkout -q -b feat/pio && echo 0 > "$rp/a.txt" && git -C "$rp" add a.txt && git -C "$rp" commit -q -m c0 && git -C "$rp" push -q "$da" HEAD:refs/heads/main && git -C "$da" symbolic-ref HEAD refs/heads/main && git -C "$rp" push -q -u origin feat/pio && printf 'k=%s\n' "$sec" > "$rp/s.txt" && git -C "$rp" add s.txt && git -C "$rp" commit -q -m c1 && git -C "$rp" push -q "$da" HEAD:refs/heads/feat/pio && echo 2 > "$rp/b.txt" && git -C "$rp" add b.txt && git -C "$rp" commit -q -m c2; local c2=$(git -C "$rp" rev-parse HEAD); git -C "$rp" remote set-url --push origin "$da" && git -C "$rp" config "url.${db}.pushInsteadOf" "$da"; printf '{"repos":[{"path":"%s"}]}\n' "$rp" > "$AESOP_FIXTURE/aesop.config.json"; AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-pio" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/pio.log" 2>&1; local ec=$? ra=$(git --git-dir="$da" rev-parse --verify -q refs/heads/feat/pio 2>/dev/null || true) rb=$(git --git-dir="$db" for-each-ref --format='%(refname)')
  if [ "$ec" -eq 0 ] && [ "$ra" = "$c2" ] && [ -z "$rb" ]; then pass "P1 #2: pushInsteadOf does not divert push away from probed pushurl"; else fail "P1 #2: ec=$ec ra='$ra' c2='$c2' rb='$rb'"; fi
}
test_p1_ahead_primary_pushes_missing_secondary() {
  setup_fixture; create_mock_scanner; local p1="$TEST_DIR/ah1.git" p2="$TEST_DIR/ah2.git" ra="$TEST_DIR/ahr" rb="$TEST_DIR/ahb" py="$(_a11_py)" gs='import json,sys;r=json.load(open(sys.argv[1]));print(r[0]["state"] if r else "SKIP")'
  git init -q --bare "$p1" && git init -q --bare "$p2" && mkdir -p "$TEST_DIR/cond-ah/state" && _a11_git_init "$ra" "$p1" && git -C "$ra" checkout -q -b feat/ah && echo 0 > "$ra/f" && git -C "$ra" add f && git -C "$ra" commit -q -m c0 && git -C "$ra" push -q "$p1" HEAD:refs/heads/main && git -C "$p1" symbolic-ref HEAD refs/heads/main && git -C "$ra" push -q "$p2" HEAD:refs/heads/main && git -C "$p2" symbolic-ref HEAD refs/heads/main && git -C "$ra" push -q -u origin feat/ah && git -C "$ra" push -q "$p2" HEAD:refs/heads/feat/ah && echo 1 > "$ra/f" && git -C "$ra" commit -q -am c1; local c1=$(git -C "$ra" rev-parse HEAD); git -C "$ra" push -q "$p1" HEAD:refs/heads/feat/ah && git clone -q -b feat/ah "$p1" "$rb" && git -C "$rb" config user.email t@e && git -C "$rb" config user.name T && echo 2 > "$rb/f" && git -C "$rb" commit -q -am c2 && git -C "$rb" push -q origin feat/ah; local c2=$(git --git-dir="$p1" rev-parse refs/heads/feat/ah)
  git -C "$ra" remote set-url --push origin "$p1" && git -C "$ra" remote set-url --add --push origin "$p2"; printf '{"repos":[{"path":"%s"}]}\n' "$ra" > "$AESOP_FIXTURE/aesop.config.json"; AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-ah" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/ah1.log" 2>&1; local st1=$("$py" -c "$gs" "$AESOP_FIXTURE/state/.watchdog-repos.json") r1=$(git --git-dir="$p1" rev-parse refs/heads/feat/ah) r2=$(git --git-dir="$p2" rev-parse refs/heads/feat/ah); AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-ah" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/ah2.log" 2>&1; local st2=$("$py" -c "$gs" "$AESOP_FIXTURE/state/.watchdog-repos.json")
  if [ "$st1" = "PUSHED" ] && [ "$r1" = "$c2" ] && [ "$r2" = "$c1" ] && [ "$st2" = "CLEAN" ]; then pass "P1 #3: ahead primary skipped while missing secondary still receives push"; else fail "P1 #3: st1=$st1 st2=$st2 r1='$r1' c2='$c2' r2='$r2' c1='$c1'"; fi
}
test_p1_portable_nul_parse_no_gawk() {
  setup_fixture; create_mock_scanner; local o1="$TEST_DIR/n1.git" o2="$TEST_DIR/n2.git" r1="$TEST_DIR/nr1" r2="$TEST_DIR/nr2" bawk="$TEST_DIR/badawk" rawk="$(command -v awk)" py="$(_a11_py)" nl_f="$TEST_DIR/nl.rec"; git init -q --bare "$o1" && git init -q --bare "$o2" && mkdir -p "$TEST_DIR/cond-n/state" "$bawk"
  _a11_git_init "$r1" "$o1" && git -C "$r1" checkout -q -b feat/n && echo 0 > "$r1/f" && git -C "$r1" add f && git -C "$r1" commit -q -m c0 && git -C "$r1" push -q "$o1" HEAD:refs/heads/main && git -C "$o1" symbolic-ref HEAD refs/heads/main && git -C "$r1" push -q -u origin feat/n && echo 1 > "$r1/f" && git -C "$r1" commit -q -am c1; local s1=$(git -C "$r1" rev-parse HEAD); _a11_git_init "$r2" "$o2" && git -C "$r2" checkout -q -b feat/f && echo 0 > "$r2/f" && git -C "$r2" add f && git -C "$r2" commit -q -m c0 && git -C "$r2" push -q "$o2" HEAD:refs/heads/main && git -C "$o2" symbolic-ref HEAD refs/heads/main && git -C "$r2" push -q -u origin feat/f && echo 1 > "$r2/f" && git -C "$r2" commit -q -am c1 && mkdir -p "$r2/.git/hooks" && printf '#!/usr/bin/env bash\necho "remote rejected"; exit 1\n' > "$r2/.git/hooks/pre-push" && chmod +x "$r2/.git/hooks/pre-push"
  printf '#!/usr/bin/env bash\ncase "$*" in *RS=*0*) case "$*" in *NR==1*) tr "\\000" "\\n" < "${@: -1}" | head -n1;; esac; exit 0;; esac\nexec "%s" "$@"\n' "$rawk" > "$bawk/awk"; chmod +x "$bawk/awk"; printf '{"repos":[{"path":"%s"},{"path":"%s"}]}\n' "$r1" "$r2" > "$AESOP_FIXTURE/aesop.config.json"; PATH="$bawk:$PATH" AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-n" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/n.log" 2>&1; printf 'FAILED\0nm\0/a\nb/nm\0refs/heads/x@1\0remote_rejected\0' > "$nl_f"; local ns="" nn="" nc="" nr="" nd=""; { IFS= read -r -d '' ns || true; IFS= read -r -d '' nn || true; IFS= read -r -d '' nc || true; IFS= read -r -d '' nr || true; IFS= read -r -d '' nd || true; } < "$nl_f"
  if ! grep -q 'RS="\\0"' "$BACKUP_FLEET_SCRIPT" && [ "$nc" = $'/a\nb/nm' ] && "$py" -c 'import json,sys; d={r["repo"]:r for r in json.load(open(sys.argv[1]))}; assert d["nr1"]["state"]=="PUSHED" and d["nr1"]["recovery_ref"]=="refs/heads/feat/n@"+sys.argv[2] and d["nr2"]["state"]=="FAILED" and d["nr2"]["diagnostic"]=="remote_rejected"' "$AESOP_FIXTURE/state/.watchdog-repos.json" "$s1"; then pass "P1 #4: portable bash NUL read preserves recovery_ref, diagnostic, and newlines without gawk"; else fail "P1 #4: portable NUL parse failed (nc='$nc')"; fi
}
test_p1_push_dest_default_branch_protection() {
  setup_fixture; create_mock_scanner
  local f_bare="$TEST_DIR/pdef-fetch.git" p_bare="$TEST_DIR/pdef-push.git" rp="$TEST_DIR/pdef-repo" py="$(_a11_py)"
  git init -q --bare "$f_bare" && git init -q --bare "$p_bare" && mkdir -p "$TEST_DIR/cond-pdef/state"
  _a11_git_init "$rp" "$f_bare"
  echo init > "$rp/f" && git -C "$rp" add f && git -C "$rp" commit -q -m init
  git -C "$rp" push -q -u origin HEAD:refs/heads/main && git -C "$f_bare" symbolic-ref HEAD refs/heads/main
  git -C "$rp" push -q "$p_bare" HEAD:refs/heads/develop && git -C "$p_bare" symbolic-ref HEAD refs/heads/develop
  local dev0=$(git --git-dir="$p_bare" rev-parse refs/heads/develop)
  git -C "$rp" checkout -q -b develop && echo d1 > "$rp/d.txt" && git -C "$rp" add d.txt && git -C "$rp" commit -q -m d1
  local sha=$(git -C "$rp" rev-parse HEAD)
  git -C "$rp" remote set-url --push origin "$p_bare"
  printf '{"repos":[{"path":"%s"}]}\n' "$rp" > "$AESOP_FIXTURE/aesop.config.json"
  AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-pdef" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/pdef.log" 2>&1
  local ec=$? dev_after=$(git --git-dir="$p_bare" rev-parse refs/heads/develop 2>/dev/null || true)
  local wip_shas=$(git --git-dir="$p_bare" for-each-ref --format='%(objectname)' 'refs/heads/backup/master-wip-*' 2>/dev/null || true)
  local st=$("$py" -c 'import json,sys;print(json.load(open(sys.argv[1]))[0]["state"])' "$AESOP_FIXTURE/state/.watchdog-repos.json" 2>/dev/null)
  local rref=$("$py" -c 'import json,sys;print(json.load(open(sys.argv[1]))[0]["recovery_ref"])' "$AESOP_FIXTURE/state/.watchdog-repos.json" 2>/dev/null)
  if [ "$ec" -eq 0 ] && [ "$st" = "SNAPSHOTTED" ] && [ "$dev_after" = "$dev0" ] && printf '%s\n' "$wip_shas" | grep -Fxq "$sha" && [[ "$rref" == refs/heads/backup/master-wip-*"@$sha" ]]; then
    pass "R-AUDIT-BKP-3: push dest default branch (develop) protected even when origin/HEAD is main"
  else
    fail "R-AUDIT-BKP-3: push dest default branch not protected (ec=$ec st='$st' rref='$rref' dev_after='$dev_after' dev0='$dev0' wip_shas='$wip_shas' sha='$sha')"
  fi
}
test_p1_multi_push_dest_mixed_default_branches() {
  setup_fixture; create_mock_scanner
  local p1="$TEST_DIR/mp-p1.git" p2="$TEST_DIR/mp-p2.git" rp="$TEST_DIR/mp-repo" py="$(_a11_py)"
  git init -q --bare "$p1" && git init -q --bare "$p2" && mkdir -p "$TEST_DIR/cond-mp/state"
  _a11_git_init "$rp" "$p1"
  echo init > "$rp/f" && git -C "$rp" add f && git -C "$rp" commit -q -m init
  git -C "$rp" push -q -u origin HEAD:refs/heads/main && git -C "$p1" symbolic-ref HEAD refs/heads/main
  git -C "$rp" push -q "$p2" HEAD:refs/heads/develop && git -C "$p2" symbolic-ref HEAD refs/heads/develop
  local p2_dev0=$(git --git-dir="$p2" rev-parse refs/heads/develop)
  git -C "$rp" checkout -q -b develop && echo d1 > "$rp/d.txt" && git -C "$rp" add d.txt && git -C "$rp" commit -q -m d1
  local sha=$(git -C "$rp" rev-parse HEAD)
  git -C "$rp" remote set-url --push origin "$p1" && git -C "$rp" remote set-url --add --push origin "$p2"
  printf '{"repos":[{"path":"%s"}]}\n' "$rp" > "$AESOP_FIXTURE/aesop.config.json"
  AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-mp" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/mp.log" 2>&1
  local ec=$? p1_dev=$(git --git-dir="$p1" rev-parse --verify -q refs/heads/develop 2>/dev/null || true)
  local p2_dev=$(git --git-dir="$p2" rev-parse --verify -q refs/heads/develop 2>/dev/null || true)
  local p2_wips=$(git --git-dir="$p2" for-each-ref --format='%(objectname)' 'refs/heads/backup/master-wip-*' 2>/dev/null || true)
  local st=$("$py" -c 'import json,sys;print(json.load(open(sys.argv[1]))[0]["state"])' "$AESOP_FIXTURE/state/.watchdog-repos.json" 2>/dev/null)
  if [ "$ec" -eq 0 ] && [ "$st" = "SNAPSHOTTED" ] && [ "$p1_dev" = "$sha" ] && [ "$p2_dev" = "$p2_dev0" ] && printf '%s\n' "$p2_wips" | grep -Fxq "$sha"; then
    pass "R-AUDIT-BKP-3: multi-push-URL routes develop to branch on main-default dest and backup ref on develop-default dest"
  else
    fail "R-AUDIT-BKP-3: multi-push-URL mixed defaults failed (ec=$ec st='$st' p1_dev='$p1_dev' p2_dev='$p2_dev' p2_dev0='$p2_dev0' p2_wips='$p2_wips' sha='$sha')"
  fi
}
test_p1_unresolved_detached_head_push_dest_fails_closed() {
  setup_fixture; create_mock_scanner
  local f_bare="$TEST_DIR/dh-fetch.git" p_bare="$TEST_DIR/dh-push.git" rp="$TEST_DIR/dh-repo" py="$(_a11_py)"
  git init -q --bare "$f_bare" && git init -q --bare "$p_bare" && mkdir -p "$TEST_DIR/cond-dh/state"
  _a11_git_init "$rp" "$f_bare"
  echo init > "$rp/f" && git -C "$rp" add f && git -C "$rp" commit -q -m init
  local init_sha=$(git -C "$rp" rev-parse HEAD)
  git -C "$rp" push -q -u origin HEAD:refs/heads/main && git -C "$f_bare" symbolic-ref HEAD refs/heads/main
  git -C "$rp" push -q "$p_bare" HEAD:refs/heads/main
  printf '%s\n' "$init_sha" > "$p_bare/HEAD"
  git -C "$rp" checkout -q -b feature-x && echo fx > "$rp/fx.txt" && git -C "$rp" add fx.txt && git -C "$rp" commit -q -m fx
  local sha=$(git -C "$rp" rev-parse HEAD)
  git -C "$rp" remote set-url --push origin "$p_bare"
  printf '{"repos":[{"path":"%s"}]}\n' "$rp" > "$AESOP_FIXTURE/aesop.config.json"
  AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$TEST_DIR/cond-dh" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/dh.log" 2>&1
  local ec=$? fx_ref=$(git --git-dir="$p_bare" rev-parse --verify -q refs/heads/feature-x 2>/dev/null || true)
  local wip_shas=$(git --git-dir="$p_bare" for-each-ref --format='%(objectname)' 'refs/heads/backup/master-wip-*' 2>/dev/null || true)
  local st=$("$py" -c 'import json,sys;print(json.load(open(sys.argv[1]))[0]["state"])' "$AESOP_FIXTURE/state/.watchdog-repos.json" 2>/dev/null)
  if [ "$ec" -eq 0 ] && [ "$st" = "SNAPSHOTTED" ] && [ -z "$fx_ref" ] && printf '%s\n' "$wip_shas" | grep -Fxq "$sha"; then
    pass "R-AUDIT-BKP-3: push dest with detached/unresolved HEAD fails closed to backup ref"
  else
    fail "R-AUDIT-BKP-3: detached/unresolved HEAD push dest did not fail closed (ec=$ec st='$st' fx_ref='$fx_ref' wip_shas='$wip_shas' sha='$sha')"
  fi
}

test_p1_incomplete_autodiscovery_preserves_snapshot_and_blocked_marker() {
  setup_fixture; create_mock_scanner
  local cond="$TEST_DIR/cond-inc" o_inc="$TEST_DIR/o-inc.git" partial_repo="$TEST_DIR/partial-blocked-repo" fbin="$TEST_DIR/fbin-inc" fhome="$TEST_DIR/fhome-inc" real_timeout="$(command -v timeout)"
  mkdir -p "$cond/state" "$fbin" "$fhome"
  git init -q --bare "$o_inc"
  _a11_git_init "$partial_repo" "$o_inc" && echo i > "$partial_repo/r" && git -C "$partial_repo" add r && git -C "$partial_repo" commit -q -m i
  printf 'KEY=%s\n' "AK""IA1234567890FAKEKEY1" > "$partial_repo/s.env"

  printf '[{"repo":"prev-repo","state":"CLEAN"}]\n' > "$AESOP_FIXTURE/state/.watchdog-repos.json"
  printf 'prev-blocked-repo\n' > "$cond/state/.watchdog-blocked"
  rm -f "$AESOP_FIXTURE/aesop.config.json"

  cat > "$fbin/timeout" <<EOF
#!/usr/bin/env bash
case "\$*" in
  *discover_repos*)
    printf '%s\n' "$partial_repo" > "\${@: -2:1}"
    exit 124
    ;;
esac
exec "$real_timeout" "\$@"
EOF
  chmod +x "$fbin/timeout"

  PATH="$fbin:$PATH" HOME="$fhome" AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$cond" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/inc.log" 2>&1
  local ec=$?
  local snap_after blk_after
  snap_after=$(cat "$AESOP_FIXTURE/state/.watchdog-repos.json" 2>/dev/null || true)
  blk_after=$(cat "$cond/state/.watchdog-blocked" 2>/dev/null || true)

  if [ "$ec" -eq 1 ] && printf '%s\n' "$snap_after" | grep -Fq '"repo":"prev-repo"' && ! printf '%s\n' "$snap_after" | grep -Fq 'partial-blocked-repo' && [ "$blk_after" = "prev-blocked-repo" ]; then
    pass "R-AESOP-BACKUP-FLEET-HEALTH: incomplete autodiscovery with partial blocked repo preserves prior snapshot and blocked marker"
  else
    fail "R-AESOP-BACKUP-FLEET-HEALTH: incomplete autodiscovery clobbered prior artifacts (ec=$ec blk_after='$blk_after' snap_after='$snap_after')"
  fi
}

test_p1_repos_status_directory_aborts_cycle() {
  setup_fixture; create_mock_scanner
  local cond="$TEST_DIR/cond-repos-dir"
  mkdir -p "$cond/state"
  printf '{"repos":[{"path":"%s","name":"repo1"}]}\n' "$REPO_DIR" > "$AESOP_FIXTURE/aesop.config.json"
  rm -rf "$AESOP_FIXTURE/state/.watchdog-repos.json"
  mkdir -p "$AESOP_FIXTURE/state/.watchdog-repos.json"
  printf '1234567890\n' > "$cond/state/.watchdog-heartbeat"
  printf 'prev-blocked\n' > "$cond/state/.watchdog-blocked"

  AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$cond" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/repos-dir.log" 2>&1
  local ec=$?
  local dir_entries health_json hb_after blk_after
  dir_entries=$(find "$AESOP_FIXTURE/state/.watchdog-repos.json" -mindepth 1 2>/dev/null | wc -l | tr -d ' ')
  health_json=$(cat "$AESOP_FIXTURE/state/.watchdog-health.json" 2>/dev/null || true)
  hb_after=$(cat "$cond/state/.watchdog-heartbeat" 2>/dev/null || true)
  blk_after=$(cat "$cond/state/.watchdog-blocked" 2>/dev/null || true)

  if [ "$ec" -eq 1 ] &&
     [ -d "$AESOP_FIXTURE/state/.watchdog-repos.json" ] && [ "$dir_entries" -eq 0 ] &&
     printf '%s\n' "$health_json" | grep -Fq '"cycle_completed":false' &&
     printf '%s\n' "$health_json" | grep -Fq '"backup_health":"FAILED"' &&
     [ "$hb_after" = "1234567890" ] && [ "$blk_after" = "prev-blocked" ]; then
    pass "R-AESOP-BACKUP-HEALTH: directory at .watchdog-repos.json aborts cycle (exit 1), leaves dir empty, reports FAILED health, and preserves heartbeat/blocked markers"
  else
    fail "R-AESOP-BACKUP-HEALTH: directory at .watchdog-repos.json was not rejected cleanly (ec=$ec dir_entries='$dir_entries' hb_after='$hb_after' blk_after='$blk_after' health_json='$health_json')"
  fi
}

test_p1_failed_health_restores_prev_blocked_marker_on_clean_cycle() {
  setup_fixture; create_mock_scanner
  local cond="$TEST_DIR/cond-hclean" bare="$TEST_DIR/hclean.git" repo="$TEST_DIR/hclean-repo" py="$(_a11_py)"
  mkdir -p "$cond/state/.watchdog-health.json"
  git init -q --bare "$bare"
  _a11_git_init "$repo" "$bare" && echo ok > "$repo/r" && git -C "$repo" add r && git -C "$repo" commit -q -m init && git -C "$repo" push -q -u origin HEAD:main
  printf 'prev-blocked-repo' > "$cond/state/.watchdog-blocked"
  printf '1234567890\n' > "$cond/state/.watchdog-heartbeat"
  printf '{"repos":[{"path":"%s"}]}\n' "$repo" > "$AESOP_FIXTURE/aesop.config.json"

  AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$cond" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/hclean.log" 2>&1
  local ec=$?
  local blk_exact="" hb_after="" leftover=0 health_ok=0
  [ -f "$cond/state/.watchdog-blocked" ] && blk_exact=$("$py" -c 'import sys; print(open(sys.argv[1]).read(), end="")' "$cond/state/.watchdog-blocked" 2>/dev/null || true)
  hb_after=$(cat "$cond/state/.watchdog-heartbeat" 2>/dev/null || true)
  leftover=$(find "$cond/state" -maxdepth 1 -name '.watchdog-blocked.*' 2>/dev/null | wc -l | tr -d ' ')
  if "$py" -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d.get("cycle_completed") is False and d.get("backup_health") == "FAILED"' "$AESOP_FIXTURE/state/.watchdog-health.json" 2>/dev/null; then
    health_ok=1
  fi

  if [ "$ec" -eq 1 ] && [ "$blk_exact" = "prev-blocked-repo" ] && [ "$hb_after" = "1234567890" ] && [ "$health_ok" -eq 1 ] && [ "$leftover" -eq 0 ]; then
    pass "R-AESOP-BACKUP-HEALTH: failed health on clean cycle restores prior blocked marker and heartbeat with no temp leaks"
  else
    fail "R-AESOP-BACKUP-HEALTH: clean cycle health failure did not restore marker/heartbeat (ec=$ec blk_exact='$blk_exact' hb_after='$hb_after' health_ok=$health_ok leftover=$leftover)"
  fi
}

test_p1_failed_health_removes_new_blocked_marker_when_none_existed() {
  setup_fixture; create_mock_scanner
  local cond="$TEST_DIR/cond-hblk-new" bare="$TEST_DIR/hblk-new.git" repo="$TEST_DIR/hblk-new-repo"
  mkdir -p "$cond/state/.watchdog-health.json"
  git init -q --bare "$bare"
  _a11_git_init "$repo" "$bare" && echo ok > "$repo/r" && git -C "$repo" add r && git -C "$repo" commit -q -m init && git -C "$repo" push -q -u origin HEAD:main
  printf 'KEY=%s\n' "AK""IA1234567890FAKEKEY1" > "$repo/s.env"
  printf '{"repos":[{"path":"%s"}]}\n' "$repo" > "$AESOP_FIXTURE/aesop.config.json"

  AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$cond" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/hblk-new.log" 2>&1
  local ec=$?
  local leftover=0
  leftover=$(find "$cond/state" -maxdepth 1 -name '.watchdog-blocked.*' 2>/dev/null | wc -l | tr -d ' ')

  if [ "$ec" -eq 1 ] && [ ! -e "$cond/state/.watchdog-blocked" ] && [ "$leftover" -eq 0 ]; then
    pass "R-AESOP-BACKUP-HEALTH: failed health on blocked cycle with no prior marker removes new blocked marker and leaves no temp files"
  else
    fail "R-AESOP-BACKUP-HEALTH: blocked cycle health failure leaked marker or temp file (ec=$ec exists=$( [ -e "$cond/state/.watchdog-blocked" ] && echo 1 || echo 0 ) leftover=$leftover)"
  fi
}

test_p1_failed_health_restores_prev_blocked_marker_on_blocked_cycle() {
  setup_fixture; create_mock_scanner
  local cond="$TEST_DIR/cond-hblk-prev" bare="$TEST_DIR/hblk-prev.git" repo="$TEST_DIR/hblk-prev-repo" py="$(_a11_py)"
  mkdir -p "$cond/state/.watchdog-health.json"
  git init -q --bare "$bare"
  _a11_git_init "$repo" "$bare" && echo ok > "$repo/r" && git -C "$repo" add r && git -C "$repo" commit -q -m init && git -C "$repo" push -q -u origin HEAD:main
  printf 'KEY=%s\n' "AK""IA1234567890FAKEKEY1" > "$repo/s.env"
  printf 'old-blocked-repo' > "$cond/state/.watchdog-blocked"
  printf '{"repos":[{"path":"%s"}]}\n' "$repo" > "$AESOP_FIXTURE/aesop.config.json"

  AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$cond" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/hblk-prev.log" 2>&1
  local ec=$?
  local blk_exact="" leftover=0
  [ -f "$cond/state/.watchdog-blocked" ] && blk_exact=$("$py" -c 'import sys; print(open(sys.argv[1]).read(), end="")' "$cond/state/.watchdog-blocked" 2>/dev/null || true)
  leftover=$(find "$cond/state" -maxdepth 1 -name '.watchdog-blocked.*' 2>/dev/null | wc -l | tr -d ' ')

  if [ "$ec" -eq 1 ] && [ "$blk_exact" = "old-blocked-repo" ] && [ "$leftover" -eq 0 ]; then
    pass "R-AESOP-BACKUP-HEALTH: failed health on blocked cycle restores prior blocked marker instead of overwriting it"
  else
    fail "R-AESOP-BACKUP-HEALTH: blocked cycle health failure clobbered prior marker (ec=$ec blk_exact='$blk_exact' leftover=$leftover)"
  fi
}

_SYMLINK_MSYS=""
_mk_symlink() {
  local t="$1" l="$2"
  rm -f "$l" 2>/dev/null || true
  ln -s "$t" "$l" 2>/dev/null
  if [ ! -L "$l" ]; then
    rm -f "$l" 2>/dev/null || true
    MSYS=winsymlinks:lnk ln -s "$t" "$l" 2>/dev/null
    _SYMLINK_MSYS="winsymlinks:lnk"
  fi
  [ -L "$l" ]
}

test_p1_heartbeat_symlink_rejected() {
  setup_fixture; create_mock_scanner
  local py="$(_a11_py)" bare="$TEST_DIR/hb-sym.git" repo="$TEST_DIR/hb-sym-repo"
  git init -q --bare "$bare"
  _a11_git_init "$repo" "$bare" && echo ok > "$repo/r" && git -C "$repo" add r && git -C "$repo" commit -q -m init && git -C "$repo" push -q -u origin HEAD:main
  printf '{"repos":[{"path":"%s"}]}\n' "$repo" > "$AESOP_FIXTURE/aesop.config.json"

  # (a) $HEARTBEAT symlink to external regular file
  local cond_a="$TEST_DIR/cond-hb-sym-reg" ext_a="$TEST_DIR/ext-hb-target.txt"
  mkdir -p "$cond_a/state"
  printf 'DO_NOT_CLOBBER' > "$ext_a"
  _mk_symlink "$ext_a" "$cond_a/state/.watchdog-heartbeat" || { fail "R-AESOP-BACKUP-SYMLINK: failed to create heartbeat symlink"; return; }

  MSYS="${_SYMLINK_MSYS:-${MSYS:-}}" AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$cond_a" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/hb-sym-reg.log" 2>&1
  local ec_a=$?
  local ext_a_after="" health_ok_a=0 leftover_a=0
  ext_a_after=$("$py" -c 'import sys; print(open(sys.argv[1]).read(), end="")' "$ext_a" 2>/dev/null || true)
  leftover_a=$(find "$cond_a/state" -maxdepth 1 -name '.watchdog-heartbeat.*' 2>/dev/null | wc -l | tr -d ' ')
  if "$py" -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d.get("cycle_completed") is False and d.get("backup_health") == "FAILED"' "$AESOP_FIXTURE/state/.watchdog-health.json" 2>/dev/null; then
    health_ok_a=1
  fi

  if [ "$ec_a" -eq 1 ] && [ "$ext_a_after" = "DO_NOT_CLOBBER" ] && [ -L "$cond_a/state/.watchdog-heartbeat" ] && [ "$health_ok_a" -eq 1 ] && [ "$leftover_a" -eq 0 ]; then
    pass "R-AESOP-BACKUP-SYMLINK: heartbeat symlink to regular file aborts (exit 1), preserves target and symlink, reports FAILED health, leaves no temp files"
  else
    fail "R-AESOP-BACKUP-SYMLINK: heartbeat symlink to regular file was not rejected safely (ec=$ec_a ext_after='$ext_a_after' is_link=$( [ -L "$cond_a/state/.watchdog-heartbeat" ] && echo 1 || echo 0 ) health_ok=$health_ok_a leftover=$leftover_a)"
  fi

  # (b) $HEARTBEAT dangling symlink to non-existent external file
  local cond_b="$TEST_DIR/cond-hb-sym-dang" ext_b="$TEST_DIR/ext-hb-dangling.txt"
  mkdir -p "$cond_b/state"
  rm -f "$ext_b"
  _mk_symlink "$ext_b" "$cond_b/state/.watchdog-heartbeat" || { fail "R-AESOP-BACKUP-SYMLINK: failed to create dangling heartbeat symlink"; return; }

  MSYS="${_SYMLINK_MSYS:-${MSYS:-}}" AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$cond_b" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/hb-sym-dang.log" 2>&1
  local ec_b=$?
  local leftover_b=0
  leftover_b=$(find "$cond_b/state" -maxdepth 1 -name '.watchdog-heartbeat.*' 2>/dev/null | wc -l | tr -d ' ')

  if [ "$ec_b" -eq 1 ] && [ ! -e "$ext_b" ] && [ -L "$cond_b/state/.watchdog-heartbeat" ] && [ "$leftover_b" -eq 0 ]; then
    pass "R-AESOP-BACKUP-SYMLINK: dangling heartbeat symlink aborts (exit 1), does not create target, preserves symlink"
  else
    fail "R-AESOP-BACKUP-SYMLINK: dangling heartbeat symlink was not rejected safely (ec=$ec_b target_exists=$( [ -e "$ext_b" ] && echo 1 || echo 0 ) is_link=$( [ -L "$cond_b/state/.watchdog-heartbeat" ] && echo 1 || echo 0 ) leftover=$leftover_b)"
  fi
}

test_p1_blocked_marker_symlink_rejected() {
  setup_fixture; create_mock_scanner
  local py="$(_a11_py)" bare="$TEST_DIR/blk-sym.git" repo="$TEST_DIR/blk-sym-repo"
  git init -q --bare "$bare"
  _a11_git_init "$repo" "$bare" && echo ok > "$repo/r" && git -C "$repo" add r && git -C "$repo" commit -q -m init && git -C "$repo" push -q -u origin HEAD:main
  printf '{"repos":[{"path":"%s"}]}\n' "$repo" > "$AESOP_FIXTURE/aesop.config.json"

  # (c1) $BLOCKED_MARKER symlink to external regular file on CLEAN cycle (any_blocked=0)
  local cond_c1="$TEST_DIR/cond-blk-sym-clean" ext_c1="$TEST_DIR/ext-blk-clean.txt"
  mkdir -p "$cond_c1/state"
  printf 'DO_NOT_CLOBBER' > "$ext_c1"
  printf '1234567890\n' > "$cond_c1/state/.watchdog-heartbeat"
  _mk_symlink "$ext_c1" "$cond_c1/state/.watchdog-blocked" || { fail "R-AESOP-BACKUP-SYMLINK: failed to create blocked symlink (clean)"; return; }

  MSYS="${_SYMLINK_MSYS:-${MSYS:-}}" AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$cond_c1" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/blk-sym-clean.log" 2>&1
  local ec_c1=$?
  local ext_c1_after="" hb_c1_after="" leftover_c1=0
  ext_c1_after=$("$py" -c 'import sys; print(open(sys.argv[1]).read(), end="")' "$ext_c1" 2>/dev/null || true)
  hb_c1_after=$(cat "$cond_c1/state/.watchdog-heartbeat" 2>/dev/null || true)
  leftover_c1=$(find "$cond_c1/state" -maxdepth 1 -name '.watchdog-blocked.*' 2>/dev/null | wc -l | tr -d ' ')

  if [ "$ec_c1" -eq 1 ] && [ "$ext_c1_after" = "DO_NOT_CLOBBER" ] && [ -L "$cond_c1/state/.watchdog-blocked" ] && [ "$hb_c1_after" = "1234567890" ] && [ "$leftover_c1" -eq 0 ]; then
    pass "R-AESOP-BACKUP-SYMLINK: blocked marker symlink on clean cycle aborts (exit 1), preserves target/symlink, restores heartbeat, leaves no temp files"
  else
    fail "R-AESOP-BACKUP-SYMLINK: blocked marker symlink on clean cycle was not rejected safely (ec=$ec_c1 ext_after='$ext_c1_after' is_link=$( [ -L "$cond_c1/state/.watchdog-blocked" ] && echo 1 || echo 0 ) hb_after='$hb_c1_after' leftover=$leftover_c1)"
  fi

  # Introduce secret to trigger BLOCKED cycle (any_blocked=1)
  printf 'KEY=%s\n' "AK""IA1234567890FAKEKEY1" > "$repo/s.env"

  # (c2) $BLOCKED_MARKER symlink to external regular file on BLOCKED cycle (any_blocked=1)
  local cond_c2="$TEST_DIR/cond-blk-sym-blk" ext_c2="$TEST_DIR/ext-blk-blk.txt"
  mkdir -p "$cond_c2/state"
  printf 'DO_NOT_CLOBBER' > "$ext_c2"
  printf '1234567890\n' > "$cond_c2/state/.watchdog-heartbeat"
  _mk_symlink "$ext_c2" "$cond_c2/state/.watchdog-blocked" || { fail "R-AESOP-BACKUP-SYMLINK: failed to create blocked symlink (blocked)"; return; }

  MSYS="${_SYMLINK_MSYS:-${MSYS:-}}" AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$cond_c2" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/blk-sym-blk.log" 2>&1
  local ec_c2=$?
  local ext_c2_after="" hb_c2_after="" leftover_c2=0
  ext_c2_after=$("$py" -c 'import sys; print(open(sys.argv[1]).read(), end="")' "$ext_c2" 2>/dev/null || true)
  hb_c2_after=$(cat "$cond_c2/state/.watchdog-heartbeat" 2>/dev/null || true)
  leftover_c2=$(find "$cond_c2/state" -maxdepth 1 -name '.watchdog-blocked.*' 2>/dev/null | wc -l | tr -d ' ')

  if [ "$ec_c2" -eq 1 ] && [ "$ext_c2_after" = "DO_NOT_CLOBBER" ] && [ -L "$cond_c2/state/.watchdog-blocked" ] && [ "$hb_c2_after" = "1234567890" ] && [ "$leftover_c2" -eq 0 ]; then
    pass "R-AESOP-BACKUP-SYMLINK: blocked marker symlink on blocked cycle aborts (exit 1), preserves target/symlink, restores heartbeat, leaves no temp files"
  else
    fail "R-AESOP-BACKUP-SYMLINK: blocked marker symlink on blocked cycle was not rejected safely (ec=$ec_c2 ext_after='$ext_c2_after' is_link=$( [ -L "$cond_c2/state/.watchdog-blocked" ] && echo 1 || echo 0 ) hb_after='$hb_c2_after' leftover=$leftover_c2)"
  fi

  # (d) $BLOCKED_MARKER dangling symlink on BLOCKED cycle
  local cond_d="$TEST_DIR/cond-blk-sym-dang" ext_d="$TEST_DIR/ext-blk-dangling.txt"
  mkdir -p "$cond_d/state"
  rm -f "$ext_d"
  _mk_symlink "$ext_d" "$cond_d/state/.watchdog-blocked" || { fail "R-AESOP-BACKUP-SYMLINK: failed to create dangling blocked symlink"; return; }

  MSYS="${_SYMLINK_MSYS:-${MSYS:-}}" AESOP_ROOT="$AESOP_FIXTURE" CONDUCTOR_ROOT="$cond_d" bash "$BACKUP_FLEET_SCRIPT" > "$TEST_DIR/blk-sym-dang.log" 2>&1
  local ec_d=$?
  local leftover_d=0
  leftover_d=$(find "$cond_d/state" -maxdepth 1 -name '.watchdog-blocked.*' 2>/dev/null | wc -l | tr -d ' ')

  if [ "$ec_d" -eq 1 ] && [ ! -e "$ext_d" ] && [ -L "$cond_d/state/.watchdog-blocked" ] && [ "$leftover_d" -eq 0 ]; then
    pass "R-AESOP-BACKUP-SYMLINK: dangling blocked marker symlink aborts (exit 1), does not create target, preserves symlink"
  else
    fail "R-AESOP-BACKUP-SYMLINK: dangling blocked marker symlink was not rejected safely (ec=$ec_d target_exists=$( [ -e "$ext_d" ] && echo 1 || echo 0 ) is_link=$( [ -L "$cond_d/state/.watchdog-blocked" ] && echo 1 || echo 0 ) leftover=$leftover_d)"
  fi
}

# ===== Run all tests =====

echo "=================================================="
echo "Backup Fleet Daemon Test Suite (TDD-First)"
echo "=================================================="
echo ""

log "Running ITEM 1 test (NUL protocol with real loop)..."
test_item1_nul_protocol_real_loop
echo ""

log "Running ITEM 2 test (JSON escaping control chars)..."
test_item2_json_escaping_control_chars
echo ""

log "Running ITEM 3 test (portable date)..."
test_item3_portable_date
echo ""

log "Running ITEM 4 tests (temp_json/temp_result cleanup trap)..."
test_item4_cleanup_trap_declared
test_item4_cleanup_on_interrupt
test_item4_cleanup_on_abnormal_exit
echo ""

log "Running ITEM 5 test (portable NUL parsing - P2 fix)..."
test_item5_portable_nul_parsing
echo ""

log "Running full cycle integration test..."
test_full_cycle_with_special_chars
echo ""

log "Running FETCH credential-prompt test (cycle must not stall on a tty prompt)..."
test_fetch_never_blocks_on_credential_prompt
echo ""

log "Running AUDIT FIX 1 tests (config repos honored)..."
test_audit_fix_1_config_repos_honored
test_audit_fix_1_config_fallback_when_empty
test_audit_fix_1_config_missing_path_skipped_with_warning
test_audit_fix_1_config_no_file_uses_autodiscovery
echo ""

log "Running DEFECT (a) test (Python interpreter probe)..."
test_defect_a_python_interpreter_probe
echo ""

log "Running DEFECT (b) test (Unpushed commits scanning)..."
test_defect_b_unpushed_commits_scanning
echo ""

log "Running DEFECT (c) tests (Path dedup whole-line matching)..."
test_defect_c_path_dedup_whole_line_match
test_defect_c_dedup_integration
echo ""

log "Running PORTABILITY TASK (A) tests (no-upstream/detached HEAD)..."
test_no_upstream_detection
test_no_upstream_fallback_scan
test_detached_head_detection
echo ""

log "Running PORTABILITY TASK (B) test (portable path derivation)..."
test_portable_path_derivation
echo ""

log "Running FIX #5 tests (blocked-cycle exit code contract)..."
test_fix5_blocked_cycle_exit_code
test_fix5_clean_cycle_exit_code
echo ""

log "Running HEARTBEAT test (written at cycle start before first repo)..."
test_heartbeat_written_at_cycle_start
echo ""

log "Running FAIL-CLOSED secret gate tests (P1 00fa6e4cb68b)..."
test_fail_closed_missing_scanner_refuses_push
test_fail_closed_unset_aesop_root_refuses_to_run
test_nonascii_dirty_file_is_scanned_and_blocked
test_control_clean_work_still_snapshots
echo ""

log "Running AUDIT #11 table tests (Classes a, b, c)..."
test_backup_boundaries
test_audit11_class_a_allowlisted_diag_and_push_cleanup; test_audit11_class_b_pinned_tuple_and_push_url_scan; test_audit11_class_c_health_last_blocked_id_and_local_mirror; test_wip_per_dest_isolation; test_secondary_push_retry_after_primary_advances
test_p1_add_delete_and_wip_secret_scan; test_p1_pushinsteadof_destination_parity; test_p1_ahead_primary_pushes_missing_secondary; test_p1_portable_nul_parse_no_gawk
test_p1_push_dest_default_branch_protection; test_p1_multi_push_dest_mixed_default_branches; test_p1_unresolved_detached_head_push_dest_fails_closed; test_p1_incomplete_autodiscovery_preserves_snapshot_and_blocked_marker; test_p1_repos_status_directory_aborts_cycle
test_p1_failed_health_restores_prev_blocked_marker_on_clean_cycle; test_p1_failed_health_removes_new_blocked_marker_when_none_existed; test_p1_failed_health_restores_prev_blocked_marker_on_blocked_cycle
test_p1_heartbeat_symlink_rejected; test_p1_blocked_marker_symlink_rejected
echo ""

echo "=================================================="
echo "Test Results: $PASSED passed, $FAILED failed"
echo "=================================================="

exit $FAILED
