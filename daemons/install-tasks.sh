#!/bin/sh
# Linux scheduler installer for the aesop daemons: systemd user units, or crontab lines with --cron.
#
# Linux counterpart of daemons/install-tasks.ps1. `install` writes systemd USER units
# (<unit>.service + <unit>.timer) under ${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user.
# `install --cron` prints equivalent crontab lines to stdout for machines without a
# systemd user session; it never edits a crontab.
#
# Tasks (names, intervals, commands and logs mirror install-tasks.ps1):
#   watchdog    DEFAULT, every 5 min  bash daemons/run-watchdog.sh --once
#                                     -> state/cron-watchdog.log
#   mergequeue  OPT-IN, every 5 min   bash daemons/run-merge-queue.sh --once
#                                     -> state/cron-merge-queue.log
# Opt-in tasks are installed only when named. The monitor task has no default command
# here (the Windows installer needs -MonitorCommand), so it is refused.
# Single-instance, lock and halt behaviour live in the entry points; this script only
# schedules them and never reimplements them.
#
# Usage:
#   sh daemons/install-tasks.sh [--dry-run] install [--cron] [TASK...]
#   sh daemons/install-tasks.sh [--dry-run] uninstall
#   sh daemons/install-tasks.sh status
#   sh daemons/install-tasks.sh -h
#
# Environment:
#   CONDUCTOR_ROOT    explicit value wins; otherwise resolved by daemons/conductor-root.sh.
#                     Install refuses when nothing resolves (fail closed).
#   AESOP_STATE_ROOT  written into the units / cron lines when set.
#   PATH              the installing shell's PATH is written into the units and cron lines
#                     (services and cron start with a minimal PATH). Refused if unsafe.
#   XDG_CONFIG_HOME, HOME  choose the unit directory.
#   AESOP_ROOT is never read: it is the checkout that contains this script.
#
# Exit codes: 0 ok; 1 failure (includes systemctl absent without --cron); 2 usage error.
# POSIX sh, no root, no bash-isms. systemctl is never run under --dry-run or --cron.
# Limitation: systemd units use StandardOutput=append:, which needs systemd >= 240.

set -eu

# Marker line written into every unit this script creates. uninstall and install only
# touch files that carry it, so foreign units are never modified or removed.
MARKER='# aesop-daemons-install-tasks: managed unit written by daemons/install-tasks.sh'
UNIT_PREFIX='aesop-daemon-'
MANAGED_TASKS='watchdog mergequeue'
NL='
'

# ---------------------------------------------------------------------------
# Output and failure helpers
# ---------------------------------------------------------------------------

# fail MESSAGE: print to stderr and exit 1.
fail() {
  printf 'install-tasks.sh: %s\n' "$1" >&2
  exit 1
}

# usage_error MESSAGE: print to stderr and exit 2.
usage_error() {
  printf 'install-tasks.sh: %s\n' "$1" >&2
  exit 2
}

# fail_written MESSAGE: a systemctl step failed after the unit files were written. Say so
# and name the removal path: nothing is rolled back automatically.
fail_written() {
  printf 'install-tasks.sh: %s; the unit files were written to %s and are still in place. To remove them run: sh %s/install-tasks.sh uninstall\n' \
    "$1" "$unit_dir" "$script_dir" >&2
  exit 1
}

usage() {
  cat <<'USAGE'
usage: sh daemons/install-tasks.sh [--dry-run] install [--cron] [TASK...]
       sh daemons/install-tasks.sh [--dry-run] uninstall
       sh daemons/install-tasks.sh status

  install            write systemd user units for the default task (watchdog)
  install TASK...    write units for the named tasks only (mergequeue is opt-in)
  install --cron     print crontab lines for the selected tasks; touch nothing
  uninstall          remove the units this script wrote (disable timers first)
  status             list the managed units and whether they are installed
  --dry-run          print what would be written; write nothing, run no systemctl

Tasks: watchdog (default, every 5 min), mergequeue (opt-in, every 5 min).
Exit: 0 ok, 1 failure, 2 usage error.
USAGE
}

# ---------------------------------------------------------------------------
# Task table (mirrors daemons/install-tasks.ps1)
# ---------------------------------------------------------------------------

# task_spec NAME FIELD: one field of a managed task. Unknown name or field returns 1.
task_spec() {
  case $1:$2 in
    watchdog:script) printf 'daemons/run-watchdog.sh' ;;
    watchdog:log) printf 'state/cron-watchdog.log' ;;
    watchdog:desc) printf 'watchdog backup cycle' ;;
    watchdog:interval) printf '5' ;;
    watchdog:default) printf 'yes' ;;
    mergequeue:script) printf 'daemons/run-merge-queue.sh' ;;
    mergequeue:log) printf 'state/cron-merge-queue.log' ;;
    mergequeue:desc) printf 'merge-queue advancer pass' ;;
    mergequeue:interval) printf '5' ;;
    mergequeue:default) printf 'no' ;;
    *) return 1 ;;
  esac
}

# select_task NAME: add a task name to TASKS (space separated, no duplicates).
select_task() {
  case $1 in
    watchdog | mergequeue)
      case " $TASKS " in
        *" $1 "*) ;;
        *) TASKS="${TASKS:+$TASKS }$1" ;;
      esac
      ;;
    monitor)
      usage_error "monitor has no default command here; the Windows installer needs -MonitorCommand"
      ;;
    *)
      usage_error "unknown task '$1' (known: watchdog, mergequeue)"
      ;;
  esac
}

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

# parse_args ARGS...: sets dry_run, cron, verb, TASKS. Exits 2 on usage errors.
parse_args() {
  dry_run=0
  cron=0
  verb=""
  TASKS=""
  while [ $# -gt 0 ]; do
    case $1 in
      --dry-run) dry_run=1 ;;
      --cron) cron=1 ;;
      -h | --help) usage; exit 0 ;;
      -*) usage_error "unknown option '$1'" ;;
      install | uninstall | status)
        [ -z "$verb" ] || usage_error "only one verb is allowed"
        verb=$1
        ;;
      *)
        [ "$verb" = install ] || usage_error "unexpected argument '$1' (task names go after install)"
        select_task "$1"
        ;;
    esac
    shift
  done
  [ -n "$verb" ] || { usage >&2; exit 2; }
  [ "$cron" -eq 0 ] || [ "$verb" = install ] || usage_error "--cron applies only to install"
  if [ "$verb" = install ] && [ -z "$TASKS" ]; then
    TASKS=watchdog
  fi
}

# ---------------------------------------------------------------------------
# Environment resolution and validation
# ---------------------------------------------------------------------------

# safe_path VALUE NAME: refuse characters that the unit file or crontab syntax cannot
# carry safely (quotes, backslash, dollar, percent, backtick, newline).
safe_path() {
  case $1 in
    '') fail "$2 is empty" ;;
    *\'* | *\"* | *\\* | *\$* | *%* | *\`*)
      fail "$2 contains a character the unit or crontab syntax cannot carry: $1"
      ;;
  esac
  case $1 in
    *"$NL"*) fail "$2 contains a newline" ;;
  esac
}

# resolve_paths: script_dir, aesop_root (the checkout holding this script), unit_dir.
resolve_paths() {
  script_dir=$(cd "$(dirname "$0")" && pwd) || fail "cannot resolve the script directory"
  aesop_root=$(cd "$script_dir/.." && pwd) || fail "cannot resolve the checkout root"
  if [ -z "${HOME:-}" ] && [ -z "${XDG_CONFIG_HOME:-}" ]; then
    fail "HOME and XDG_CONFIG_HOME are both unset; cannot choose a unit directory"
  fi
  unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
}

# resolve_roots: CONDUCTOR_ROOT via the shared resolver, then validate every path that is
# written into a unit or crontab line. Fails closed when CONDUCTOR_ROOT does not resolve.
resolve_roots() {
  # shellcheck source=/dev/null
  . "$script_dir/conductor-root.sh"
  conductor_root=$(resolve_conductor_root "$aesop_root")
  if [ -z "$conductor_root" ]; then
    fail "CONDUCTOR_ROOT does not resolve; set it explicitly (run-watchdog.sh refuses to start without it)"
  fi
  safe_path "$aesop_root" AESOP_ROOT
  safe_path "$conductor_root" CONDUCTOR_ROOT
  if [ -n "${AESOP_STATE_ROOT:-}" ]; then
    safe_path "$AESOP_STATE_ROOT" AESOP_STATE_ROOT
  fi
  # The installing user's PATH is baked into the unit and the cron line: services and cron
  # start with a minimal PATH that lacks ~/.local/bin, where flock/python3/gh may live.
  safe_path "$PATH" PATH
  install_path=$PATH
}

# resolve_bash: absolute bash for ExecStart (systemd requires an absolute executable).
resolve_bash() {
  bash_bin=$(command -v bash 2>/dev/null) || bash_bin=""
  case $bash_bin in
    /*) ;;
    *) bash_bin=/bin/bash ;;
  esac
}

# need_systemctl: systemd user sessions are required for a unit install.
need_systemctl() {
  if ! command -v systemctl >/dev/null 2>&1; then
    fail "systemctl not found: no systemd user session here; use 'install --cron' for crontab lines"
  fi
}

# need_user_bus: the systemd user manager must answer before any unit file is written.
# A systemctl binary alone is not enough (WSL without systemd, SSH without a user session).
need_user_bus() {
  if ! systemctl --user show-environment >/dev/null 2>&1; then
    fail "systemd user manager is not reachable (systemctl --user show-environment failed); nothing was written. Use 'install --cron' for crontab lines instead"
  fi
}

# ---------------------------------------------------------------------------
# Unit and cron renderers (each writes one file's content to stdout)
# ---------------------------------------------------------------------------

# render_service NAME
render_service() {
  rs_name=$1
  printf '%s\n' "$MARKER"
  printf '%s\n' '[Unit]'
  printf 'Description=Aesop %s\n' "$(task_spec "$rs_name" desc)"
  printf '%s\n' '[Service]'
  printf '%s\n' 'Type=oneshot'
  printf 'Environment="AESOP_ROOT=%s"\n' "$aesop_root"
  printf 'Environment="CONDUCTOR_ROOT=%s"\n' "$conductor_root"
  printf 'Environment="PATH=%s"\n' "$install_path"
  if [ -n "${AESOP_STATE_ROOT:-}" ]; then
    printf 'Environment="AESOP_STATE_ROOT=%s"\n' "$AESOP_STATE_ROOT"
  fi
  printf 'ExecStart="%s" "%s/%s" --once\n' "$bash_bin" "$aesop_root" "$(task_spec "$rs_name" script)"
  printf 'StandardOutput=append:%s/%s\n' "$aesop_root" "$(task_spec "$rs_name" log)"
  printf 'StandardError=append:%s/%s\n' "$aesop_root" "$(task_spec "$rs_name" log)"
  printf '%s\n' 'TimeoutStartSec=1h'
}

# render_timer NAME
render_timer() {
  rt_name=$1
  printf '%s\n' "$MARKER"
  printf '%s\n' '[Unit]'
  printf 'Description=Aesop %s timer\n' "$(task_spec "$rt_name" desc)"
  printf '%s\n' '[Timer]'
  printf '%s\n' 'OnBootSec=1min'
  printf 'OnUnitActiveSec=%smin\n' "$(task_spec "$rt_name" interval)"
  printf '%s\n' 'Persistent=true'
  printf '%s%s.service\n' "Unit=$UNIT_PREFIX" "$rt_name"
  printf '%s\n' '[Install]'
  printf '%s\n' 'WantedBy=timers.target'
}

# cron_env: the environment prefix for a crontab line (single-quoted values).
cron_env() {
  ce_out="PATH='$install_path' CONDUCTOR_ROOT='$conductor_root'"
  if [ -n "${AESOP_STATE_ROOT:-}" ]; then
    ce_out="AESOP_STATE_ROOT='$AESOP_STATE_ROOT' $ce_out"
  fi
  printf '%s' "$ce_out"
}

# render_cron NAME: one crontab line, same command and log as the systemd unit.
render_cron() {
  rc_q="'"
  printf '*/%s * * * * { %s bash %s%s%s --once; } >> %s%s%s 2>&1\n' \
    "$(task_spec "$1" interval)" "$(cron_env)" \
    "$rc_q" "$aesop_root/$(task_spec "$1" script)" "$rc_q" \
    "$rc_q" "$aesop_root/$(task_spec "$1" log)" "$rc_q"
}

# ---------------------------------------------------------------------------
# File handling for units
# ---------------------------------------------------------------------------

# owned PATH: true when PATH is a regular file carrying this script's marker.
owned() {
  [ -f "$1" ] && grep -qF "$MARKER" "$1"
}

# check_foreign PATH: refuse to overwrite an existing file this script did not write.
check_foreign() {
  if [ -e "$1" ] && ! owned "$1"; then
    fail "refusing to overwrite foreign unit $1 (no install-tasks.sh marker); move it aside first"
  fi
}

# write_unit PATH RENDERER NAME: render into a temp file, then move it into place.
# The temp file is removed on EXIT, INT and TERM. INT and TERM exit explicitly so the
# shell does not resume after the handler; the traps are cleared once the move succeeds.
write_unit() {
  wu_tmp="$1.tmp.$$"
  trap 'rm -f "$wu_tmp"' EXIT
  trap 'rm -f "$wu_tmp"; exit 130' INT
  trap 'rm -f "$wu_tmp"; exit 143' TERM
  if ! "$2" "$3" > "$wu_tmp"; then
    rm -f "$wu_tmp"
    fail "cannot render $1"
  fi
  if ! mv -f "$wu_tmp" "$1"; then
    rm -f "$wu_tmp"
    fail "cannot move unit into place: $1"
  fi
  trap - EXIT INT TERM
}

# show_unit PATH RENDERER NAME: dry-run output for one file.
show_unit() {
  printf '# would write %s\n' "$1"
  "$2" "$3"
  printf '\n'
}

# ---------------------------------------------------------------------------
# Verbs
# ---------------------------------------------------------------------------

# cron_lines: print one crontab line per selected task. Writes and runs nothing.
cron_lines() {
  for name in $TASKS; do
    render_cron "$name"
  done
}

# do_install: write the selected units and enable their timers.
do_install() {
  for name in $TASKS; do
    check_foreign "$unit_dir/$UNIT_PREFIX$name.service"
    check_foreign "$unit_dir/$UNIT_PREFIX$name.timer"
  done
  if [ "$dry_run" -eq 1 ]; then
    for name in $TASKS; do
      show_unit "$unit_dir/$UNIT_PREFIX$name.service" render_service "$name"
      show_unit "$unit_dir/$UNIT_PREFIX$name.timer" render_timer "$name"
    done
    printf '# would run: systemctl --user daemon-reload\n'
    for name in $TASKS; do
      printf '# would run: systemctl --user enable --now %s%s.timer\n' "$UNIT_PREFIX" "$name"
    done
    return 0
  fi
  need_systemctl
  need_user_bus
  mkdir -p "$unit_dir" || fail "cannot create $unit_dir"
  for name in $TASKS; do
    write_unit "$unit_dir/$UNIT_PREFIX$name.service" render_service "$name"
    write_unit "$unit_dir/$UNIT_PREFIX$name.timer" render_timer "$name"
    printf 'wrote %s%s.service and .timer in %s\n' "$UNIT_PREFIX" "$name" "$unit_dir"
  done
  systemctl --user daemon-reload || fail_written "systemctl --user daemon-reload failed"
  for name in $TASKS; do
    systemctl --user enable --now "$UNIT_PREFIX$name.timer" \
      || fail_written "systemctl --user enable --now $UNIT_PREFIX$name.timer failed"
  done
}

# remove_owned PATH: remove PATH only when this script wrote it (dry-run prints only).
remove_owned() {
  if owned "$1"; then
    if [ "$dry_run" -eq 1 ]; then
      printf '# would remove %s\n' "$1"
    else
      rm -f "$1" || fail "cannot remove $1"
      printf 'removed %s\n' "$1"
    fi
  fi
}

# any_managed_installed: true when at least one managed unit this script wrote is present.
any_managed_installed() {
  for name in $MANAGED_TASKS; do
    if owned "$unit_dir/$UNIT_PREFIX$name.service" || owned "$unit_dir/$UNIT_PREFIX$name.timer"; then
      return 0
    fi
  done
  return 1
}

# do_uninstall: disable and remove every managed unit this script wrote. With nothing
# installed (a cron-only host, say) it exits 0 without needing systemctl.
do_uninstall() {
  if ! any_managed_installed; then
    printf 'nothing is installed; nothing to uninstall\n'
    return 0
  fi
  if [ "$dry_run" -eq 0 ]; then
    need_systemctl
  fi
  for name in $MANAGED_TASKS; do
    timer="$unit_dir/$UNIT_PREFIX$name.timer"
    if owned "$timer"; then
      if [ "$dry_run" -eq 1 ]; then
        printf '# would run: systemctl --user disable --now %s%s.timer\n' "$UNIT_PREFIX" "$name"
      else
        systemctl --user disable --now "$UNIT_PREFIX$name.timer" \
          || fail "systemctl --user disable --now $UNIT_PREFIX$name.timer failed; units left in place"
      fi
    fi
    remove_owned "$timer"
    remove_owned "$unit_dir/$UNIT_PREFIX$name.service"
  done
  if [ "$dry_run" -eq 1 ]; then
    printf '# would run: systemctl --user daemon-reload\n'
  else
    systemctl --user daemon-reload || fail "systemctl --user daemon-reload failed"
  fi
}

# do_status: report each managed task. Runs no systemctl.
do_status() {
  for name in $MANAGED_TASKS; do
    svc="$unit_dir/$UNIT_PREFIX$name.service"
    timer="$unit_dir/$UNIT_PREFIX$name.timer"
    if owned "$svc" && owned "$timer"; then
      printf '%s: installed (%s%s.service, %s%s.timer)\n' "$name" "$UNIT_PREFIX" "$name" "$UNIT_PREFIX" "$name"
    elif owned "$svc" || owned "$timer"; then
      printf '%s: partial (one of the pair is missing; run uninstall, then install)\n' "$name"
    else
      printf '%s: not installed\n' "$name"
    fi
  done
}

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

main() {
  parse_args "$@"
  resolve_paths
  case $verb in
    install)
      resolve_roots
      resolve_bash
      if [ "$cron" -eq 1 ]; then
        cron_lines
      else
        do_install
      fi
      ;;
    uninstall) do_uninstall ;;
    status) do_status ;;
  esac
}

main "$@"
