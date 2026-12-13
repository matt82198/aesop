#!/usr/bin/env bash
set -uo pipefail
# Backup fleet repos: stash uncommitted work, push unpushed commits to backup branches.
# Runs every 150s from run-watchdog.sh. Abort on secret-scan failures.
# Improvements: dot-directory discovery, path dedup, tracked-files-only secret scanning.
# P2 FIX: JSON escaping for repo names and NUL-delimited internal protocol.

# No default (tracker 00fa6e4cb68b): with AESOP_ROOT unset this used to fall back to '.',
# so the secret scanner was looked up relative to whatever cwd the caller had. main()
# refuses to run instead. run-watchdog.sh exports AESOP_ROOT before calling this script.
export AESOP_ROOT="${AESOP_ROOT:-}"

# Heartbeat-pollution guard (incident 2026-10-06/07): CONDUCTOR_ROOT used to
# default unconditionally to "$(dirname "$AESOP_ROOT")/conductor3". Every
# worktree (aesop-wt-*) and every test fixture lives as a direct child of the
# same $HOME as the real fleet-state root's parent, so that derivation
# silently resolved to the REAL fleet-state root for ANY AESOP_ROOT, not just the canonical
# ~/aesop tree -- letting test/lane runs overwrite the live watchdog
# heartbeat. Only auto-derive the sibling when AESOP_ROOT's basename is
# exactly "aesop" (the canonical tree's name); any other shape (a worktree,
# a test fixture) must pass CONDUCTOR_ROOT explicitly, or the heartbeat
# write below is skipped entirely -- same fail-closed contract as the
# existing "failure paths skip the write so staleness is detectable" rule.
if [ -n "${CONDUCTOR_ROOT:-}" ]; then
  : # explicit override always wins
elif [ "$(basename "$AESOP_ROOT")" = "aesop" ]; then
  CONDUCTOR_ROOT="$(dirname "$AESOP_ROOT")/conductor3"  # default sibling (canonical tree only)
else
  CONDUCTOR_ROOT=""  # non-canonical AESOP_ROOT: no silent derivation
fi
HEARTBEAT="${CONDUCTOR_ROOT:+$CONDUCTOR_ROOT/state/.watchdog-heartbeat}"
# Blocked-cycle marker (same CONDUCTOR_ROOT guard as HEARTBEAT): present while the
# last completed cycle had >=1 BLOCKED repo, holding the blocked repo names one per
# line. Lets consumers tell healthy from healthy-with-blocked. Removed by a clean cycle.
BLOCKED_MARKER="${CONDUCTOR_ROOT:+$CONDUCTOR_ROOT/state/.watchdog-blocked}"
export LOG="$AESOP_ROOT/state/FLEET-BACKUP.log"
REPOS_STATUS="$AESOP_ROOT/state/.watchdog-repos.json"
HEALTH_STATUS="$AESOP_ROOT/state/.watchdog-health.json"
CONDUCTOR_HEALTH="${CONDUCTOR_ROOT:+$CONDUCTOR_ROOT/state/.watchdog-health.json}"
# Git's well-known empty tree: the base of a root-inclusive range (SEM-4).
export EMPTY_TREE_SHA="4b825dc642cb6eb9a060e54bf8d69288fbee4904"

# Timeout bounds (fix 20261029: prevent autodiscovery hang)
# Per-repo operations (git fetch, etc) timeout after this many seconds
REPO_OPERATION_TIMEOUT="${REPO_OPERATION_TIMEOUT:-60}"
# Unattended daemon: git must never prompt for credentials. On a box with a
# controlling tty, a credential prompt reads /dev/tty, git is stopped by SIGTTIN,
# and the `timeout` wrapper above cannot reap a stopped child, so the whole cycle
# hangs (measured 2026-11-23 under WSL: rc=124 after the 400s cap). With the prompt
# disabled git fails closed in ~0.3s and the cycle moves on to the next repo.
export GIT_TERMINAL_PROMPT=0
# Entire autodiscovery loop timeout (so cycle fits in 5-min schedule)
AUTODISCOVERY_TIMEOUT="${AUTODISCOVERY_TIMEOUT:-240}"

# P2 FIX: script-global temp file handles (cycle-status JSON build + per-repo
# NUL-protocol scratch file), cleaned up unconditionally via trap below so an
# interrupted cycle (INT/TERM) or unexpected error never leaks mktemp files
# over the daemon's long-running lifecycle. Initialized empty so `rm -f`
# under `set -u` is always safe even if the trap fires before mktemp runs.
temp_json=""
temp_result=""
temp_diag=""
temp_health=""
cleanup_temp_files() {
  rm -f "$temp_json" "$temp_result" "$temp_diag" "$temp_health"
}
trap cleanup_temp_files EXIT INT TERM

ts() { date '+%Y-%m-%d %H:%M:%S'; }
log() { echo "[$(ts)] $*" | tee -a "$LOG"; }
# Diagnostics from inside process_repo: its stdout is the NUL verdict record, so
# these go to the log file and stderr only (SEM-6).
log_err() { echo "[$(ts)] $*" | tee -a "$LOG" >&2; }

# Heartbeat = attestation that a cycle COMPLETED (exit 0 or the WARN exit 3).
# Hard failure paths (exit 1/2) never call this, so their staleness stays visible.
write_heartbeat() {
  [ -z "$HEARTBEAT" ] && return 0
  mkdir -p "$(dirname "$HEARTBEAT")" 2>/dev/null && [ ! -d "$HEARTBEAT" ] && date +%s > "$HEARTBEAT" 2>/dev/null
}

write_blocked_marker() {
  [ -z "$BLOCKED_MARKER" ] && return 0
  mkdir -p "$(dirname "$BLOCKED_MARKER")" 2>/dev/null && [ ! -d "$BLOCKED_MARKER" ] && printf '%s' "$1" > "$BLOCKED_MARKER" 2>/dev/null
}

clear_blocked_marker() {
  if [ -n "$BLOCKED_MARKER" ]; then
    rm -f "$BLOCKED_MARKER" 2>/dev/null
  fi
}


# P2 FIX: JSON escape function for safe string interpolation in JSON
# Escapes backslash, quote, and control characters (newline, tab, carriage return, etc.)
json_escape() {
  local s="$1"
  # Escape backslash first (must be first to avoid double-escaping)
  s="${s//\\/\\\\}"
  # Escape double quote
  s="${s//\"/\\\"}"
  # Escape newline
  s="${s//$'\n'/\\n}"
  # Escape carriage return
  s="${s//$'\r'/\\r}"
  # Escape tab
  s="${s//$'\t'/\\t}"
  # Escape backspace, form feed, and other C0 controls
  s="${s//$'\b'/\\b}"
  s="${s//$'\f'/\\f}"
  printf '%s' "$s"
}

is_touched() {
  local repo="$1"
  [ ! -d "$repo/.git" ] && return 1
  (
    cd "$repo" || return 1
    [ -n "$(git status --porcelain 2>/dev/null)" ] && return 0
    [ -n "$(git log @{u}.. --oneline 2>/dev/null)" ] && return 0
    return 1
  )
}

# Fail-closed scanner resolution (tracker 00fa6e4cb68b). Prints the interpreter that runs
# tools/secret_scan.py. If the scanner file or every interpreter is missing, the reason
# is logged to FLEET-BACKUP.log and the function returns 1, so the caller refuses the
# push (repo -> BLOCKED). It used to return 0 here: an unscanned push.
resolve_scanner() {
  local label="$1"
  if [ ! -f "$AESOP_ROOT/tools/secret_scan.py" ]; then
    echo "[$(ts)] SECRET-SCAN $label: scanner missing ($AESOP_ROOT/tools/secret_scan.py); push refused (fail-closed)" >> "$LOG"
    return 1
  fi
  local py=""
  if command -v python3 >/dev/null 2>&1; then py=python3
  elif command -v python >/dev/null 2>&1; then py=python; fi
  if [ -z "$py" ]; then
    echo "[$(ts)] SECRET-SCAN $label: no python interpreter; push refused (fail-closed)" >> "$LOG"
    return 1
  fi
  printf '%s' "$py"
}

# NUL-delimited with core.quotepath off (tracker 00fa6e4cb68b): without -z git C-quotes
# non-ASCII names ("caf\303\251-keys.env"), the -f test then fails and the file is never
# scanned. NUL output is read with read -d '' in the callers.
# G (R-AUDIT-BKP-3): a failed listing makes the subshell exit non-zero (pipefail plus an
# explicit check on each git call), so the caller can refuse instead of scanning nothing.
get_tracked_modifications() {
  local repo="$1"
  (
    set -o pipefail
    cd "$repo" || exit 1
    { git -c core.quotepath=off diff -z --name-only HEAD 2>/dev/null || exit 1
      git -c core.quotepath=off ls-files -z -m 2>/dev/null || exit 1
    } | sort -zu
  )
}

get_untracked_files() {
  local repo="$1"
  (
    set -o pipefail
    cd "$repo" || exit 1
    git -c core.quotepath=off ls-files -z --others --exclude-standard 2>/dev/null | sort -zu
  )
}

scan_unpushed_commits() {
  local repo="$1" tip="${2:-HEAD}"
  local unpushed_files
  local range_expr

  # Detect if upstream exists (no-upstream or detached HEAD scenario)
  local upstream list_rc
  upstream=$(cd "$repo" 2>/dev/null && git rev-parse --abbrev-ref --symbolic-full-name @{u} 2>/dev/null || echo "")

  if [ -z "$upstream" ] || [ "$upstream" = "@{u}" ]; then
    # No upstream or detached HEAD: the push below sends HEAD's WHOLE history, root
    # included, so the scan base is the empty tree (SEM-4). The old bounded base
    # (HEAD~19..HEAD, from rev-list | tail -1) never scanned the root commit.
    log_err "WARN: Repository has no upstream or detached HEAD; scanning full history from the empty tree for $repo"
    range_expr="$EMPTY_TREE_SHA..$tip"
    unpushed_files=$(cd "$repo" && git diff --name-only "$range_expr" 2>/dev/null); list_rc=$?
  else
    # Normal case: scan commits not yet pushed to upstream
    range_expr="@{u}..$tip"
    unpushed_files=$(cd "$repo" && git diff --name-only "$range_expr" 2>/dev/null); list_rc=$?
  fi

  # Fail closed: a failed listing is a scanner error, never "nothing to scan".
  if [ "$list_rc" -ne 0 ]; then
    echo "[$(ts)] SECRET-SCAN $(basename "$repo"): cannot list range $range_expr (fail-closed)" >> "$LOG"
    return 1
  fi

  # F (R-AUDIT-BKP-3): an empty listing is NOT a pass. An add-then-remove secret leaves no
  # trace in the tip tree, so the scanner always runs over the range. It walks every blob
  # each commit introduced and reports CLEAN itself only when there is nothing to scan.

  # P2 wave-25 fix: scan the COMMITTED BLOB content of the unpushed range
  # (via secret_scan.py --range, which reads each changed path's git object
  # at the range's tip commit), NOT the current working-tree copy of these
  # files. A secret committed and then cleaned up in a LATER commit -- but
  # still present in the unpushed range being force-pushed to the backup
  # ref -- was previously invisible here, because the old code read
  # "$repo/$file" straight off disk (which no longer had the secret) instead
  # of the actual blob(s) the backup push carries. --range is also robust to
  # deleted files (git diff --diff-filter=d inside secret_scan.py already
  # excludes them from the file list it scans).
  # Scanner output goes to a file (process_repo's stdout is the NUL protocol);
  # its HIGH/FOUND/FATAL lines are appended to FLEET-BACKUP.log so the BLOCKED
  # repo is named with file:line + rule. secret_scan.py masks matched values.
  # A missing scanner or interpreter returns 1 (refused), never 0 (tracker 00fa6e4cb68b).
  local py scan_out scan_rc
  py=$(resolve_scanner "$(basename "$repo")") || return 1
  scan_out=$(mktemp) || { echo "[$(ts)] SECRET-SCAN $(basename "$repo"): cannot capture scanner output (fail-closed)" >> "$LOG"; return 1; }
  "$py" "$AESOP_ROOT/tools/secret_scan.py" --range "$range_expr" --repo "$repo" > "$scan_out" 2>&1
  scan_rc=$?
  grep -E '^(HIGH |FOUND: |FATAL)' "$scan_out" 2>/dev/null | while IFS= read -r line; do
    echo "[$(ts)] SECRET-SCAN $(basename "$repo"): $line" >> "$LOG"
  done
  rm -f "$scan_out"
  return $scan_rc
}

scan_tracked_files() {
  local repo="$1"
  local -a file_paths=()
  local repo_win file

  # Portable path derivation (not Git-Bash pwd -W only)
  repo_win=$(cd "$repo" 2>/dev/null && git rev-parse --show-toplevel 2>/dev/null || echo "$repo")

  # Tracked modifications, then untracked files (ITEM 1 fix). NUL-delimited so no
  # name is C-quoted or split (tracker 00fa6e4cb68b: a non-ASCII name was dropped here).
  # G (R-AUDIT-BKP-3): capture both listings to a file and check their status. A process
  # substitution would hide a failed listing, and the scan would then pass on zero files.
  local list_file list_rc
  list_file=$(mktemp) || { echo "[$(ts)] SECRET-SCAN $(basename "$repo"): cannot capture file listing (fail-closed)" >> "$LOG"; return 1; }
  { get_tracked_modifications "$repo" && get_untracked_files "$repo"; } > "$list_file"
  list_rc=$?
  if [ "$list_rc" -ne 0 ]; then
    rm -f "$list_file"
    echo "[$(ts)] SECRET-SCAN $(basename "$repo"): file listing failed (fail-closed)" >> "$LOG"
    return 1
  fi
  while IFS= read -r -d '' file; do
    if [ -n "$file" ] && [ -f "$repo/$file" ]; then
      file_paths+=("$repo_win/$file")
    fi
  done < "$list_file"
  rm -f "$list_file"

  if [ ${#file_paths[@]} -eq 0 ]; then
    return 0
  fi

  # ITEM 2 fix: use "${file_paths[@]}" to properly quote array elements.
  # Fail closed: no scanner or no interpreter means refused, not passed (00fa6e4cb68b).
  local py scan_out scan_rc
  py=$(resolve_scanner "$(basename "$repo")") || return 1
  # Same capture as scan_unpushed_commits: HIGH/FOUND/FATAL lines -> FLEET-BACKUP.log.
  scan_out=$(mktemp) || { echo "[$(ts)] SECRET-SCAN $(basename "$repo"): cannot capture scanner output (fail-closed)" >> "$LOG"; return 1; }
  "$py" "$AESOP_ROOT/tools/secret_scan.py" "${file_paths[@]}" > "$scan_out" 2>&1
  scan_rc=$?
  grep -E '^(HIGH |FOUND: |FATAL)' "$scan_out" 2>/dev/null | while IFS= read -r line; do
    echo "[$(ts)] SECRET-SCAN $(basename "$repo"): $line" >> "$LOG"
  done
  rm -f "$scan_out"
  return $scan_rc
}

get_default_branch() {
  local repo="$1"
  (cd "$repo" && git symbolic-ref refs/remotes/origin/HEAD 2>/dev/null | sed 's/refs\/remotes\/origin\///' || echo "master")
}

discover_repos() {
  local processed_paths="$1"
  local discovery_file="$2"
  : > "$discovery_file"
  for dir in ~/.* ~/* ~/dev/*; do
    base=$(basename "$dir")
    [ "$base" = "." ] || [ "$base" = ".." ] && continue
    [ ! -d "$dir/.git" ] && continue
    real_dir=$(cd "$dir" && pwd 2>/dev/null)
    if [ -z "$real_dir" ]; then continue; fi
    if echo "$processed_paths" | grep -Fxq "$real_dir"; then
      continue
    fi
    if is_touched "$dir"; then
      printf '%s\n' "$dir"
    fi
  done >> "$discovery_file"
}

is_valid_repo_state() { case "$1" in CLEAN|PUSHED|SNAPSHOTTED|BLOCKED|FAILED|TIMEOUT) return 0 ;; *) return 1 ;; esac; }
redact_diag() { printf '%s' "$1" | tr '\r\n\t' '   ' | sed -E 's#([:][/][/][^/@[:space:]]+:)[^@[:space:]]+@#\1[REDACTED]@#g; s/(gh[pousr]_|github_pat_|sk-|xox[baprs]-|AKIA)[A-Za-z0-9_-]+/[REDACTED]/g; s/([Bb]earer[[:space:]]+)("[^"]*"|'\''[^'\'']*'\''|[^[:space:]"'\'',;&]+)/\1[REDACTED]/g; s/(([Tt][Oo][Kk]([Ee][Nn])?|[Ss][Ee][Cc][Rr][Ee][Tt]|[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd]|[Pp][Aa][Ss][Ss][Ww][Dd]|[Aa][Pp][Ii]_?[Kk][Ee][Yy]|[Aa][Uu][Tt][Hh])[[:space:]]*[:=][[:space:]]*)("[^"]*"|'\''[^'\'']*'\''|[^[:space:]"'\'',;&]+)/\1[REDACTED]/g' | sed 's/  */ /g; s/^ //; s/ $//' | cut -c1-240; }
trim_diag() { redact_diag "$1"; }

process_repo() {
  local repo="$1" result_file="${2:-}"
  local name=$(basename "$repo")
  local real_dir=$(cd "$repo" 2>/dev/null && pwd || echo "$repo")
  local default=$(get_default_branch "$repo")
  _emit() {
    if [ -n "$result_file" ]; then printf '%s\0%s\0%s\0%s\0%s\0' "$1" "$name" "$real_dir" "$2" "$3" > "$result_file"
    else printf '%s\0%s\n' "$1" "$name"; fi
  }
  _push_ref() {
    local ok_state="$1" ref_id="$2" refspec="$3" push_out
    push_out=$(mktemp) || { _emit "FAILED" "" "mktemp failed"; return 0; }
    if git push -q origin "$refspec" >"$push_out" 2>&1
    then rm -f "$push_out"; _emit "$ok_state" "$ref_id" ""
    else local dg=$(redact_diag "$(cat "$push_out" 2>/dev/null)"); rm -f "$push_out"; [ -n "$dg" ] && log_err "PUSH FAILED ($real_dir): $dg"; _emit "FAILED" "" "${dg:-push failed}"; fi
  }

  (
    cd "$repo" || exit 0
    git fetch -q origin >/dev/null 2>&1
    local uncommitted=$(git status --porcelain 2>/dev/null | wc -l | tr -d ' ')

    if [ "$uncommitted" -gt 0 ]; then
      LOCAL=$(git rev-parse --verify -q HEAD 2>/dev/null)
      if [ -z "$LOCAL" ]; then _emit "FAILED" "" "cannot resolve HEAD"; exit 0; fi
      TMPIDX=$(mktemp)
      GIT_INDEX_FILE="$TMPIDX" git read-tree "$LOCAL" >/dev/null 2>&1
      GIT_INDEX_FILE="$TMPIDX" git add -A >/dev/null 2>&1
      TREE=$(GIT_INDEX_FILE="$TMPIDX" git write-tree 2>/dev/null)
      rm -f "$TMPIDX"
      HEADTREE=$(git rev-parse "${LOCAL}^{tree}" 2>/dev/null)
      # H (R-AUDIT-BKP-3): uncommitted work exists but its tree could not be built. Falling
      # through would report CLEAN with the work unsnapshotted, so this is FAILED.
      if [ -z "$TREE" ]; then
        log_err "ERROR: write-tree failed for $name with uncommitted changes; not reporting CLEAN"
        _emit "FAILED" "" "write-tree failed with uncommitted changes"
        exit 0
      fi
      if [ "$TREE" != "$HEADTREE" ]; then
        # SEM-3: the WIP commit's parent is local HEAD, so the push carries every
        # unpushed commit as well as the working tree. Scan BOTH before anything is
        # committed or pushed; either BLOCKED refuses the snapshot.
        if ! scan_unpushed_commits "$repo" "$LOCAL" || ! scan_tracked_files "$repo"; then
          _emit "BLOCKED" "" "blocked by secret-scan gate"
          exit 0
        fi
        WIPREF="backup/wip-$(date +%Y%m%d)"
        local parents=(-p "$LOCAL") prev_wip=""
        if git fetch -q origin "refs/heads/$WIPREF" >/dev/null 2>&1; then prev_wip=$(git rev-parse --verify -q FETCH_HEAD 2>/dev/null || true); fi
        [ -n "$prev_wip" ] && [ "$prev_wip" != "$LOCAL" ] && parents+=(-p "$prev_wip")
        COMMIT=$(git commit-tree "$TREE" "${parents[@]}" -m "wip $(ts) — $uncommitted files" 2>/dev/null)
        # SEM-7: refuse empty COMMIT so push never sends a delete refspec.
        if [ -z "$COMMIT" ]; then
          log_err "ERROR: commit-tree produced no commit for $name; WIP snapshot not pushed"
          _emit "FAILED" "" "commit-tree failed for WIP snapshot"
          exit 0
        fi
        _push_ref "SNAPSHOTTED" "refs/heads/$WIPREF@$COMMIT" "$COMMIT:refs/heads/$WIPREF"
        exit 0
      fi
    fi

    # Detect if upstream exists before trying to count unpushed commits
    local upstream
    upstream=$(git rev-parse --abbrev-ref --symbolic-full-name @{u} 2>/dev/null || echo "")

    local unpushed
    if [ -z "$upstream" ] || [ "$upstream" = "@{u}" ]; then
      # No upstream or detached HEAD: count recent commits instead (last 20)
      log_err "WARN: Repository has no upstream or detached HEAD; falling back to recent commits count for $name"
      unpushed=$(git log --oneline -20 2>/dev/null | wc -l | tr -d ' ')
    else
      # Normal case: count commits not yet pushed to upstream
      unpushed=$(git log @{u}.. --oneline 2>/dev/null | wc -l | tr -d ' ')
    fi

    if [ "$unpushed" -gt 0 ]; then
      local head_sha=$(git rev-parse --verify -q HEAD 2>/dev/null)
      if [ -z "$head_sha" ]; then _emit "FAILED" "" "cannot resolve HEAD"; exit 0; fi
      local branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null)
      [ "$branch" = "HEAD" ] && branch="$default"

      # Any push failure is FAILED, never CLEAN or SNAPSHOTTED/PUSHED (SEM-7).
      if [ "$branch" = "$default" ]; then
        WIPREF="backup/master-wip-$(date +%Y%m%d)"
        local prev_mw=""
        if git fetch -q origin "refs/heads/$WIPREF" >/dev/null 2>&1; then prev_mw=$(git rev-parse --verify -q FETCH_HEAD 2>/dev/null || true); fi
        [ -n "$prev_mw" ] && ! git merge-base --is-ancestor "$prev_mw" "$head_sha" 2>/dev/null && WIPREF="$WIPREF-${head_sha:0:8}"
        if ! scan_unpushed_commits "$repo" "$head_sha"; then _emit "BLOCKED" "" "blocked by secret-scan gate"; exit 0; fi
        _push_ref "SNAPSHOTTED" "refs/heads/$WIPREF@$head_sha" "$head_sha:refs/heads/$WIPREF"
        exit 0
      else
        if ! scan_unpushed_commits "$repo" "$head_sha"; then _emit "BLOCKED" "" "blocked by secret-scan gate"; exit 0; fi
        _push_ref "PUSHED" "refs/heads/$branch@$head_sha" "$head_sha:refs/heads/$branch"
        exit 0
      fi
    fi

    _emit "CLEAN" "" ""
  )
}

main() {
  # Fail closed (tracker 00fa6e4cb68b): no AESOP_ROOT means no secret scanner can be
  # located and no state log can be written. Refuse, with no heartbeat, before any work.
  if [ -z "$AESOP_ROOT" ]; then
    echo "backup-fleet: AESOP_ROOT is not set; refusing to run (fail-closed: the secret scanner cannot be located)" >&2
    exit 1
  fi
  log "=== cycle start ==="
  temp_json=$(mktemp) || {
    # Hard failure: the cycle cannot stage its status file. Exit 1 WITHOUT a
    # heartbeat so the failed cycle reads as stale.
    log "ERROR: cannot create cycle scratch file; cycle aborted (exit 1, no heartbeat)"
    exit 1
  }
  echo "[" > "$temp_json"
  # Write heartbeat after pre-flight validation succeeds (mktemp) and before
  # first repo is processed. This ensures: (a) failed cycles (exit 1) read as stale
  # (no heartbeat written); (b) the heartbeat exists when the first repo's scanner
  # is invoked, satisfying the "written at cycle start" test invariant.
  write_heartbeat
  blocked_names=""
  first=1
  processed_paths=""
  # FIX #5: track whether ANY repo was BLOCKED (secret-scan gate failure)
  # this cycle, across BOTH discovery loops below (config-repos + autodiscovery).
  # Exit code contract (mirrored in daemons/run-watchdog.sh, which consumes
  # this script's exit code):
  #   0 = clean cycle, no repo blocked
  #   3 = "blocked cycle" -- at least one repo was BLOCKED by the secret-scan
  #       gate; distinct from other non-zero (crash) exit codes so a
  #       supervisor keying on $? can WARN + keep the daemon alive instead
  #       of treating it as a hard failure. Does NOT change what "blocked"
  #       means or the block-decision logic -- BLOCKED still just means
  #       process_repo's scan_tracked_files/scan_unpushed_commits gate failed.
  any_blocked=0
  autodiscovery_failed=0
  autodiscovery_exit=0
  local -a row_states=() row_names=() row_checkouts=() row_refs=() row_diags=() row_ages=()
  local cnt_clean=0 cnt_pushed=0 cnt_snapshotted=0 cnt_blocked=0 cnt_failed=0 cnt_timeout=0

  run_and_collect_repo() {
    local dir="$1" real_dir="$2"
    temp_result=$(mktemp) && temp_diag=$(mktemp) || { log "ERROR: cannot create per-repo scratch file; cycle aborted (exit 1, no end heartbeat)"; write_health_status "false" "FAILED" || true; exit 1; }
    timeout "$REPO_OPERATION_TIMEOUT" bash -c "$(declare -f process_repo redact_diag get_default_branch is_touched scan_unpushed_commits scan_tracked_files ts log_err resolve_scanner get_tracked_modifications get_untracked_files); process_repo \"\$1\" \"\$2\"" _ "$dir" "$temp_result" >"$temp_diag" 2>&1
    local proc_exit=$? state="" name="" checkout="$real_dir" ref="" diag=""
    if [ "$proc_exit" -eq 124 ]; then
      log_err "TIMEOUT: $(basename "$dir") exceeded ${REPO_OPERATION_TIMEOUT}s timeout"
      state="TIMEOUT"; name=$(basename "$dir"); diag="exceeded ${REPO_OPERATION_TIMEOUT}s timeout"
    else
      state=$(awk 'BEGIN{RS="\0"} NR==1 {print}' "$temp_result"); name=$(awk 'BEGIN{RS="\0"} NR==2 {print}' "$temp_result" | tr -d '\n')
      checkout=$(awk 'BEGIN{RS="\0"} NR==3 {print}' "$temp_result" | tr -d '\n'); ref=$(awk 'BEGIN{RS="\0"} NR==4 {print}' "$temp_result" | tr -d '\n')
      diag=$(awk 'BEGIN{RS="\0"} NR==5 {print}' "$temp_result" | tr -d '\n')
      [ -z "$name" ] && name=$(basename "$dir"); [ -z "$checkout" ] && checkout="$real_dir"
      if ! is_valid_repo_state "$state"; then
        local extra=$(trim_diag "$(cat "$temp_diag" 2>/dev/null)")
        log_err "ERROR: invalid state from $real_dir (exit $proc_exit); coercing to FAILED"; diag="${extra:-invalid machine state}"; state="FAILED"; ref=""
      fi
    fi
    rm -f "$temp_result" "$temp_diag"; temp_result=""; temp_diag=""
    case "$state" in
      CLEAN) cnt_clean=$((cnt_clean + 1)) ;; PUSHED) cnt_pushed=$((cnt_pushed + 1)) ;; SNAPSHOTTED) cnt_snapshotted=$((cnt_snapshotted + 1)) ;;
      BLOCKED) cnt_blocked=$((cnt_blocked + 1)); any_blocked=1; blocked_names="$blocked_names$name"$'\n' ;;
      FAILED) cnt_failed=$((cnt_failed + 1)) ;; TIMEOUT) cnt_timeout=$((cnt_timeout + 1)) ;;
    esac
    row_states+=("$state"); row_names+=("$name"); row_checkouts+=("$checkout")
    row_refs+=("$ref"); row_diags+=("$diag"); row_ages+=("$(date -u +%Y-%m-%dT%H:%M:%SZ)")
    log "$state: $name ($checkout)"
  }

  write_health_status() {
    local completed_json="$1" health_enum="$2"
    local now_iso=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    local unhealthy="" ufirst=1 idx
    for ((idx=0; idx<${#row_states[@]}; idx++)); do
      case "${row_states[$idx]}" in BLOCKED|FAILED|TIMEOUT) [ "$ufirst" = 1 ] && ufirst=0 || unhealthy="$unhealthy,"; unhealthy="$unhealthy\"$(json_escape "${row_checkouts[$idx]}")\"" ;; esac
    done
    local hdir="$(dirname "$HEALTH_STATUS")"
    mkdir -p "$hdir" 2>/dev/null && [ ! -d "$HEALTH_STATUS" ] && temp_health=$(mktemp "$hdir/.watchdog-health.XXXXXX" 2>/dev/null) || return 1
    printf '{"cycle_completed":%s,"backup_health":"%s","total":%d,"clean":%d,"pushed":%d,"snapshotted":%d,"blocked":%d,"failed":%d,"timeout":%d,"unhealthy_checkouts":[%s],"completed_at":"%s"}\n' \
      "$completed_json" "$health_enum" "${#row_states[@]}" "$cnt_clean" "$cnt_pushed" "$cnt_snapshotted" "$cnt_blocked" "$cnt_failed" "$cnt_timeout" "$unhealthy" "$now_iso" > "$temp_health" || { rm -f "$temp_health"; temp_health=""; return 1; }
    if [ -n "$CONDUCTOR_HEALTH" ]; then
      local cdir="$(dirname "$CONDUCTOR_HEALTH")" ctmp=""
      mkdir -p "$cdir" 2>/dev/null && [ ! -d "$CONDUCTOR_HEALTH" ] && ctmp=$(mktemp "$cdir/.watchdog-health.XXXXXX" 2>/dev/null) && cp "$temp_health" "$ctmp" && mv -f "$ctmp" "$CONDUCTOR_HEALTH" || { rm -f "$ctmp" "$temp_health"; temp_health=""; return 1; }
    fi
    mv -f "$temp_health" "$HEALTH_STATUS" || { rm -f "$temp_health"; temp_health=""; return 1; }
    temp_health=""
  }

  # AUDIT FIX 1: Check if aesop.config.json exists and has repos array
  repos_to_scan=""
  config_file="$AESOP_ROOT/aesop.config.json"
  if [ -f "$config_file" ]; then
    # Find Python interpreter (portable: prefer python3, fallback to python)
    python_exe=""
    if command -v python3 >/dev/null 2>&1; then
      python_exe="python3"
    elif command -v python >/dev/null 2>&1; then
      python_exe="python"
    fi

    if [ -n "$python_exe" ]; then
      # Parse repos array from config using Python (not grep)
      # Pass file as positional argument to Python script
      repos_to_scan=$("$python_exe" -c 'import json, sys
try:
    with open(sys.argv[1], "r") as f:
        config = json.load(f)
        repos = config.get("repos", [])
        if isinstance(repos, list) and len(repos) > 0:
            for repo in repos:
                if isinstance(repo, dict) and "path" in repo:
                    print(repo["path"])
except Exception:
    pass' "$config_file" 2>/dev/null | tr -d '\r')
    fi
  fi

  if [ -n "$repos_to_scan" ]; then
    # AUDIT FIX 1: Use explicit repos from config
    log "Loading repos from config file"
    while IFS= read -r dir; do
      [ -z "$dir" ] && continue
      # Validate repo path exists
      if [ ! -d "$dir/.git" ]; then
        log "WARN: configured repo not found or not a git repo (skipping): $dir"
        continue
      fi
      # Normalize path to detect duplicates
      real_dir=$(cd "$dir" && pwd 2>/dev/null)
      if [ -z "$real_dir" ]; then continue; fi
      if echo "$processed_paths" | grep -Fxq "$real_dir"; then
        continue
      fi
      processed_paths="$processed_paths
$real_dir"

      if is_touched "$dir"; then
        run_and_collect_repo "$dir" "$real_dir"
      fi
    done <<< "$repos_to_scan"
  else
    # AUDIT FIX 1: Fall back to autodiscovery only when no repos configured
    log "No repos configured, using autodiscovery"
    local discovery_file
    discovery_file=$(mktemp) || {
      log "ERROR: cannot create autodiscovery scratch file; failing closed"
      echo "]" >> "$temp_json"
      mv "$temp_json" "$REPOS_STATUS" || rm -f "$temp_json"
      write_health_status "false" "FAILED" || true
      exit 1
    }
    local timeout_cmd=(timeout "$AUTODISCOVERY_TIMEOUT")
    if timeout -k 1 1 true >/dev/null 2>&1; then
      timeout_cmd=(timeout -k 5 "$AUTODISCOVERY_TIMEOUT")
    fi
    "${timeout_cmd[@]}" bash -c "$(declare -f discover_repos is_touched); discover_repos \"\$1\" \"\$2\"" _ "$processed_paths" "$discovery_file" 2>&1 || {
      local disc_exit=$?
      autodiscovery_failed=1
      autodiscovery_exit=$disc_exit
      if [ "$disc_exit" -eq 124 ]; then
        log "WARN: autodiscovery timed out after ${AUTODISCOVERY_TIMEOUT}s; processing discovered repos"
      else
        log "WARN: autodiscovery failed (exit $disc_exit)"
      fi
    }
    while IFS= read -r dir; do
      [ -z "$dir" ] && continue
      real_dir=$(cd "$dir" && pwd 2>/dev/null)
      if [ -z "$real_dir" ]; then continue; fi
      processed_paths="$processed_paths
$real_dir"
      run_and_collect_repo "$dir" "$real_dir"
    done < "$discovery_file"
    rm -f "$discovery_file"
  fi

  local i j dup cand disp
  for ((i=0; i<${#row_names[@]}; i++)); do
    dup=0; for ((j=0; j<${#row_names[@]}; j++)); do [ "$i" -ne "$j" ] && [ "${row_names[$i]}" = "${row_names[$j]}" ] && { dup=1; break; }; done
    if [ "$dup" -eq 0 ]; then disp="${row_names[$i]}"
    else
      cand="$(basename "$(dirname "${row_checkouts[$i]}")")/${row_names[$i]}"; disp="$cand"
      for ((j=0; j<${#row_names[@]}; j++)); do [ "$i" -ne "$j" ] && [ "$(basename "$(dirname "${row_checkouts[$j]}")")/${row_names[$j]}" = "$cand" ] && { disp="${row_checkouts[$i]}"; break; }; done
    fi
    [ "$first" = 1 ] && first=0 || echo "," >> "$temp_json"
    printf '{"repo":"%s","checkout":"%s","state":"%s","recovery_ref":"%s","diagnostic":"%s","age":"%s"}' "$(json_escape "$disp")" "$(json_escape "${row_checkouts[$i]}")" "$(json_escape "${row_states[$i]}")" "$(json_escape "${row_refs[$i]}")" "$(json_escape "${row_diags[$i]}")" "${row_ages[$i]}" >> "$temp_json"
  done

  echo "" >> "$temp_json"
  echo "]" >> "$temp_json"
  if ! mv "$temp_json" "$REPOS_STATUS"; then
    log "ERROR: cannot persist $REPOS_STATUS; cycle aborted (exit 1, no heartbeat)"
    exit 1
  fi

  if [ "$autodiscovery_failed" -eq 1 ]; then
    write_health_status "false" "FAILED" || true
    log "=== cycle end (FAILED: autodiscovery exit $autodiscovery_exit; no end heartbeat) ==="
    exit 1
  fi

  local cycle_health="HEALTHY"
  if [ "$cnt_failed" -gt 0 ] || [ "$cnt_timeout" -gt 0 ]; then cycle_health="DEGRADED"; elif [ "$cnt_blocked" -gt 0 ]; then cycle_health="BLOCKED"; fi
  if ! write_health_status "true" "$cycle_health"; then log "ERROR: cannot persist $HEALTH_STATUS; cycle aborted (exit 1, no end heartbeat)"; exit 1; fi

  if [ "$any_blocked" -eq 1 ]; then
    log "=== cycle end (BLOCKED: >=1 repo blocked by secret-scan gate; exit 3) ==="
    if ! write_blocked_marker "$blocked_names" || ! write_heartbeat; then log "ERROR: cannot persist conductor blocked/heartbeat"; exit 1; fi
    exit 3
  fi

  clear_blocked_marker
  log "=== cycle end (backup_health=$cycle_health) ==="
  if ! write_heartbeat; then log "ERROR: cannot persist conductor heartbeat"; exit 1; fi
  exit 0
}

if [ "${BASH_SOURCE[0]}" = "${0}" ]; then
  main "$@"
fi
