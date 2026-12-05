#!/bin/sh
# TDD tests for daemons/install-tasks.sh -- the Linux installer for the aesop daemons.
#
# Verifies:
#   - install --dry-run writes nothing and runs no systemctl
#   - install writes exactly the default watchdog .service + .timer, with the
#     Windows-equivalent ExecStart, OnUnitActiveSec=5min and the root Environment= lines
#   - opt-in tasks (mergequeue) are written only when named
#   - uninstall removes only the units the script wrote and leaves foreign files alone
#   - install refuses to overwrite a foreign unit file (nothing is written)
#   - --cron prints one crontab line per default task and touches no file or systemctl
#   - without systemctl, install/uninstall say so and exit non-zero; --cron still works
#   - unknown or non-installable task names are usage errors (exit 2)
#
# HERMETIC: HOME and XDG_CONFIG_HOME are mktemp dirs and systemctl is a recording stub
# on PATH, so the real user manager and real crontab are never touched.
# Run: sh tests/test-daemons-install-tasks-linux.sh

set -eu

REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
SCRIPT="$REPO_ROOT/daemons/install-tasks.sh"
SH_BIN=$(command -v sh)
TMP_DIR=$(mktemp -d) || { echo "FAIL: mktemp -d" >&2; exit 1; }
trap 'rm -rf "$TMP_DIR"' EXIT INT TERM

# Isolation guard: the fixture must never land inside the checkout.
case "$TMP_DIR" in
  "$REPO_ROOT"|"$REPO_ROOT"/*)
    echo "FAIL: isolation guard: TMP_DIR '$TMP_DIR' is inside the checkout" >&2
    exit 1
    ;;
esac

HOME="$TMP_DIR/home"
export HOME
XDG_CONFIG_HOME="$TMP_DIR/xdg"
export XDG_CONFIG_HOME
CONDUCTOR_ROOT="$TMP_DIR/conductor3"
export CONDUCTOR_ROOT
SYSTEMCTL_LOG="$TMP_DIR/systemctl.log"
export SYSTEMCTL_LOG

# systemctl stub: records its argv, never touches a real user manager. SYSTEMCTL_FAIL_ON=PATTERN
# makes every call whose argv contains PATTERN exit 1 (used to fail a chosen subcommand).
STUB_DIR="$TMP_DIR/stubs"
mkdir -p "$STUB_DIR"
cat > "$STUB_DIR/systemctl" <<'EOF'
#!/bin/sh
printf '%s\n' "$*" >> "$SYSTEMCTL_LOG"
if [ -n "${SYSTEMCTL_FAIL_ON:-}" ]; then
  case "$*" in
    *"$SYSTEMCTL_FAIL_ON"*) exit 1 ;;
  esac
fi
exit 0
EOF
chmod +x "$STUB_DIR/systemctl"
PATH="$STUB_DIR:$PATH"
export PATH

# Restricted PATH with no systemctl: one wrapper per utilities the script needs. Each
# wrapper execs the absolute tool path. Symlinks are avoided on purpose: an MSYS symlink to
# an MSYS binary cannot load its DLLs, which breaks the fixture on Windows checkouts.
NOSYS_DIR="$TMP_DIR/nosys-bin"
mkdir -p "$NOSYS_DIR"
for tool in dirname basename mkdir cat rm grep sed tr mv cp printf wc ls; do
  tool_path=$(command -v "$tool" 2>/dev/null) || tool_path=""
  case $tool_path in
    /*)
      printf '#!/bin/sh\nexec "%s" "$@"\n' "$tool_path" > "$NOSYS_DIR/$tool"
      chmod +x "$NOSYS_DIR/$tool"
      ;;
  esac
done

# mv stub: signals the installer while it is writing a unit (MV_SIGNAL=INT or TERM) and
# leaves the temp file behind, which is what an interrupt during write_unit looks like.
# The sleep keeps the stub alive so the signal lands while the installer waits on it; on
# some hosts (MSYS) delivery is asynchronous and would otherwise race the installer's exit.
MV_STUB_DIR="$TMP_DIR/mv-stub"
mkdir -p "$MV_STUB_DIR"
cat > "$MV_STUB_DIR/mv" <<'EOF'
#!/bin/sh
kill -"$MV_SIGNAL" "$PPID"
sleep 1
exit 0
EOF
chmod +x "$MV_STUB_DIR/mv"

UNIT_DIR="$XDG_CONFIG_HOME/systemd/user"
WD_SVC="$UNIT_DIR/aesop-daemon-watchdog.service"
WD_TMR="$UNIT_DIR/aesop-daemon-watchdog.timer"
MQ_SVC="$UNIT_DIR/aesop-daemon-mergequeue.service"
MQ_TMR="$UNIT_DIR/aesop-daemon-mergequeue.timer"
OUT="$TMP_DIR/out"
ERR="$TMP_DIR/err"

test_count=0
pass_count=0
fail_count=0
rc=0

# check DESCRIPTION COMMAND...: pass when COMMAND exits 0.
check() {
  desc=$1
  shift
  test_count=$((test_count + 1))
  if "$@"; then
    pass_count=$((pass_count + 1))
    printf 'ok %d: %s\n' "$test_count" "$desc"
  else
    fail_count=$((fail_count + 1))
    printf 'FAIL %d: %s\n' "$test_count" "$desc" >&2
  fi
}

# run_installer ARGS...: run the script with the hermetic env, capture rc/out/err.
run_installer() {
  rc=0
  sh "$SCRIPT" "$@" >"$OUT" 2>"$ERR" || rc=$?
}

# run_installer_nosys ARGS...: same, but PATH has no systemctl at all.
run_installer_nosys() {
  rc=0
  (
    PATH="$NOSYS_DIR"
    export PATH
    exec "$SH_BIN" "$SCRIPT" "$@"
  ) >"$OUT" 2>"$ERR" || rc=$?
}

# run_installer_failing SUBCMD ARGS...: systemctl stub fails every call matching SUBCMD.
run_installer_failing() {
  rc=0
  (
    SYSTEMCTL_FAIL_ON=$1
    export SYSTEMCTL_FAIL_ON
    shift
    exec "$SH_BIN" "$SCRIPT" "$@"
  ) >"$OUT" 2>"$ERR" || rc=$?
}

# run_installer_no_conductor ARGS...: CONDUCTOR_ROOT unset, so nothing can resolve it.
run_installer_no_conductor() {
  rc=0
  (
    unset CONDUCTOR_ROOT
    exec "$SH_BIN" "$SCRIPT" "$@"
  ) >"$OUT" 2>"$ERR" || rc=$?
}

reset_fixture() {
  rm -rf "$HOME" "$XDG_CONFIG_HOME" "$SYSTEMCTL_LOG"
  mkdir -p "$HOME"
}

# ---------------------------------------------------------------------------
# Section 1: install --dry-run is read-only
# ---------------------------------------------------------------------------
reset_fixture
run_installer --dry-run install
check "install --dry-run exits 0" [ "$rc" -eq 0 ]
check "install --dry-run creates no unit directory" [ ! -e "$UNIT_DIR" ]
check "install --dry-run runs no systemctl" [ ! -e "$SYSTEMCTL_LOG" ]
check "install --dry-run names the watchdog service it would write" \
  grep -qF 'aesop-daemon-watchdog.service' "$OUT"

# ---------------------------------------------------------------------------
# Section 2: install writes exactly the default watchdog pair
# ---------------------------------------------------------------------------
reset_fixture
run_installer install
check "install exits 0" [ "$rc" -eq 0 ]
files=$(ls -1A "$UNIT_DIR" 2>/dev/null) || files=""
check "install writes exactly the watchdog .service and .timer" \
  [ "$files" = "$(printf 'aesop-daemon-watchdog.service\naesop-daemon-watchdog.timer')" ]
check "install writes no mergequeue unit (opt-in)" \
  sh -c '[ ! -e "$1" ] && [ ! -e "$2" ]' _ "$MQ_SVC" "$MQ_TMR"
check "service ExecStart runs run-watchdog.sh --once" \
  grep -qF "\"$REPO_ROOT/daemons/run-watchdog.sh\" --once" "$WD_SVC"
check "service has exactly one ExecStart line" \
  [ "$(grep -c '^ExecStart=' "$WD_SVC")" -eq 1 ]
check "service is a oneshot (IgnoreNew equivalent)" grep -qFx 'Type=oneshot' "$WD_SVC"
check "service sets AESOP_ROOT Environment line" \
  grep -qFx "Environment=\"AESOP_ROOT=$REPO_ROOT\"" "$WD_SVC"
check "service sets CONDUCTOR_ROOT Environment line" \
  grep -qFx "Environment=\"CONDUCTOR_ROOT=$CONDUCTOR_ROOT\"" "$WD_SVC"
check "service appends stdout to state/cron-watchdog.log" \
  grep -qFx "StandardOutput=append:$REPO_ROOT/state/cron-watchdog.log" "$WD_SVC"
check "service appends stderr to state/cron-watchdog.log" \
  grep -qFx "StandardError=append:$REPO_ROOT/state/cron-watchdog.log" "$WD_SVC"
check "timer repeats every 5 minutes (OnUnitActiveSec=5min)" \
  grep -qFx 'OnUnitActiveSec=5min' "$WD_TMR"
check "timer starts one minute after boot, like the Windows trigger" \
  grep -qFx 'OnBootSec=1min' "$WD_TMR"
check "timer catches up missed runs (StartWhenAvailable equivalent)" \
  grep -qFx 'Persistent=true' "$WD_TMR"
check "timer activates the watchdog service" \
  grep -qFx 'Unit=aesop-daemon-watchdog.service' "$WD_TMR"
check "timer is wanted by timers.target" grep -qFx 'WantedBy=timers.target' "$WD_TMR"
check "install reloads the user manager" \
  grep -qFx -- '--user daemon-reload' "$SYSTEMCTL_LOG"
check "install enables and starts the watchdog timer" \
  grep -qFx -- '--user enable --now aesop-daemon-watchdog.timer' "$SYSTEMCTL_LOG"

# ---------------------------------------------------------------------------
# Section 3: opt-in task is written only when named
# ---------------------------------------------------------------------------
reset_fixture
run_installer install mergequeue
check "install mergequeue exits 0" [ "$rc" -eq 0 ]
check "install mergequeue writes only the mergequeue pair" \
  sh -c '[ "$(ls -1A "$1" | wc -l)" -eq 2 ] && [ -e "$2" ] && [ -e "$3" ]' _ "$UNIT_DIR" "$MQ_SVC" "$MQ_TMR"
check "mergequeue service runs run-merge-queue.sh --once" \
  grep -qF "\"$REPO_ROOT/daemons/run-merge-queue.sh\" --once" "$MQ_SVC"
check "mergequeue service logs to state/cron-merge-queue.log" \
  grep -qFx "StandardOutput=append:$REPO_ROOT/state/cron-merge-queue.log" "$MQ_SVC"
check "mergequeue timer repeats every 5 minutes" grep -qFx 'OnUnitActiveSec=5min' "$MQ_TMR"
check "install mergequeue does not write the watchdog units" [ ! -e "$WD_SVC" ]

# ---------------------------------------------------------------------------
# Section 4: status lists what is installed (no systemctl)
# ---------------------------------------------------------------------------
reset_fixture
run_installer install
rm -f "$SYSTEMCTL_LOG"
run_installer status
check "status exits 0" [ "$rc" -eq 0 ]
check "status reports the installed watchdog unit" \
  grep -qF 'aesop-daemon-watchdog' "$OUT"
check "status reports mergequeue as not installed" \
  grep -qF 'mergequeue: not installed' "$OUT"
check "status runs no systemctl" [ ! -e "$SYSTEMCTL_LOG" ]

# ---------------------------------------------------------------------------
# Section 5: uninstall removes only what it wrote
# ---------------------------------------------------------------------------
reset_fixture
run_installer install
mkdir -p "$UNIT_DIR"
printf '[Service]\nExecStart=/bin/true\n' > "$UNIT_DIR/other-app.service"
printf '[Service]\nExecStart=/bin/false\n' > "$UNIT_DIR/aesop-daemon-hand.service"
rm -f "$SYSTEMCTL_LOG"
run_installer uninstall
check "uninstall exits 0" [ "$rc" -eq 0 ]
check "uninstall removes the watchdog service" [ ! -e "$WD_SVC" ]
check "uninstall removes the watchdog timer" [ ! -e "$WD_TMR" ]
check "uninstall leaves a foreign unit file alone" [ -e "$UNIT_DIR/other-app.service" ]
check "uninstall leaves an unmarked aesop-prefixed unit alone" \
  [ -e "$UNIT_DIR/aesop-daemon-hand.service" ]
check "uninstall disables the watchdog timer before removing it" \
  grep -qFx -- '--user disable --now aesop-daemon-watchdog.timer' "$SYSTEMCTL_LOG"

# ---------------------------------------------------------------------------
# Section 6: install refuses to overwrite a foreign unit (fail closed, nothing written)
# ---------------------------------------------------------------------------
reset_fixture
mkdir -p "$UNIT_DIR"
printf '[Service]\nExecStart=/bin/true\n' > "$WD_SVC"
run_installer install
check "install refuses a foreign aesop-daemon-watchdog.service" [ "$rc" -ne 0 ]
check "install leaves the foreign service unchanged" grep -qFx 'ExecStart=/bin/true' "$WD_SVC"
check "install writes no timer when it refuses" [ ! -e "$WD_TMR" ]
check "refused install runs no systemctl" [ ! -e "$SYSTEMCTL_LOG" ]

# ---------------------------------------------------------------------------
# Section 7: --cron prints one line per default task, writes and runs nothing
# ---------------------------------------------------------------------------
reset_fixture
run_installer --cron install
check "install --cron exits 0" [ "$rc" -eq 0 ]
check "install --cron prints exactly one line (one default task)" \
  [ "$(wc -l < "$OUT" | tr -d ' ')" -eq 1 ]
check "install --cron line runs every 5 minutes" grep -qF '*/5 * * * * ' "$OUT"
check "install --cron line runs run-watchdog.sh --once" \
  grep -qF "bash '$REPO_ROOT/daemons/run-watchdog.sh' --once" "$OUT"
check "install --cron line logs to state/cron-watchdog.log" \
  grep -qF "'$REPO_ROOT/state/cron-watchdog.log' 2>&1" "$OUT"
check "install --cron line carries CONDUCTOR_ROOT" \
  grep -qF "CONDUCTOR_ROOT='$CONDUCTOR_ROOT'" "$OUT"
check "install --cron writes no unit files" [ ! -e "$UNIT_DIR" ]
check "install --cron runs no systemctl" [ ! -e "$SYSTEMCTL_LOG" ]

# ---------------------------------------------------------------------------
# Section 8: no systemctl on PATH
# ---------------------------------------------------------------------------
reset_fixture
run_installer_nosys install
check "install without systemctl exits non-zero" [ "$rc" -ne 0 ]
check "install without systemctl says systemctl is missing" \
  grep -qi 'systemctl' "$ERR"
check "install without systemctl writes nothing" [ ! -e "$UNIT_DIR" ]
run_installer_nosys --cron install
check "install --cron works without systemctl" [ "$rc" -eq 0 ]
check "install --cron without systemctl prints the watchdog line" \
  grep -qF 'run-watchdog.sh' "$OUT"
run_installer_nosys --dry-run install
check "install --dry-run works without systemctl" [ "$rc" -eq 0 ]

# ---------------------------------------------------------------------------
# Section 9: usage errors
# ---------------------------------------------------------------------------
reset_fixture
run_installer install bogus
check "unknown task name is a usage error (exit 2)" [ "$rc" -eq 2 ]
run_installer install monitor
check "monitor is refused: it has no default command (exit 2)" [ "$rc" -eq 2 ]
run_installer
check "no verb is a usage error (exit 2)" [ "$rc" -eq 2 ]
run_installer --cron uninstall
check "--cron with uninstall is a usage error (exit 2)" [ "$rc" -eq 2 ]
check "usage errors write nothing" [ ! -e "$UNIT_DIR" ]

# ---------------------------------------------------------------------------
# Section 10: user manager unreachable -> nothing is written (P1 write-before-bus-check)
# ---------------------------------------------------------------------------
reset_fixture
run_installer_failing show-environment install
check "unreachable user manager: install exits non-zero" [ "$rc" -ne 0 ]
check "unreachable user manager: install probes the user manager first" \
  grep -qF -- '--user show-environment' "$SYSTEMCTL_LOG"
check "unreachable user manager: install writes no unit directory" [ ! -e "$UNIT_DIR" ]
check "unreachable user manager: install reloads nothing" \
  sh -c '[ ! -e "$1" ] || ! grep -qF daemon-reload "$1"' _ "$SYSTEMCTL_LOG"
check "unreachable user manager: message names --cron as the alternative" \
  grep -qF -- '--cron' "$ERR"

# ---------------------------------------------------------------------------
# Section 11: explicit PATH in the unit and the cron line (P1 no PATH)
# ---------------------------------------------------------------------------
reset_fixture
run_installer install
check "service carries an explicit Environment=PATH line" \
  grep -qFx "Environment=\"PATH=$PATH\"" "$WD_SVC"
reset_fixture
run_installer --cron install
check "cron line carries the installing user's PATH" grep -qF "PATH='$PATH'" "$OUT"
reset_fixture
bad_path="$TMP_DIR/q'path:$PATH"
rc=0
env "PATH=$bad_path" "$SH_BIN" "$SCRIPT" --cron install >"$OUT" 2>"$ERR" || rc=$?
check "PATH containing a quote is refused (safe_path)" [ "$rc" -ne 0 ]
check "PATH refusal writes no cron line" [ ! -s "$OUT" ]

# ---------------------------------------------------------------------------
# Section 12: systemctl failures after the unit files are written (P2)
# ---------------------------------------------------------------------------
reset_fixture
run_installer_failing daemon-reload install
check "daemon-reload failure exits non-zero" [ "$rc" -ne 0 ]
check "daemon-reload failure says the unit files were written" grep -qF 'were written' "$ERR"
check "daemon-reload failure names the uninstall removal path" grep -qF 'uninstall' "$ERR"
check "daemon-reload failure leaves the written units in place" \
  sh -c '[ -e "$1" ] && [ -e "$2" ]' _ "$WD_SVC" "$WD_TMR"

reset_fixture
run_installer_failing enable install
check "enable --now failure exits non-zero" [ "$rc" -ne 0 ]
check "enable --now failure says the unit files were written" grep -qF 'were written' "$ERR"
check "enable --now failure names the uninstall removal path" grep -qF 'uninstall' "$ERR"

# ---------------------------------------------------------------------------
# Section 13: uninstall with nothing installed needs no systemctl (P2 cron-only host)
# ---------------------------------------------------------------------------
reset_fixture
run_installer_nosys uninstall
check "uninstall with nothing installed and no systemctl exits 0" [ "$rc" -eq 0 ]
check "uninstall with nothing installed says nothing is installed" \
  grep -qF 'nothing is installed' "$OUT"
reset_fixture
rm -f "$SYSTEMCTL_LOG"
run_installer uninstall
check "uninstall with nothing installed exits 0 with systemctl present" [ "$rc" -eq 0 ]
check "uninstall with nothing installed runs no systemctl" [ ! -e "$SYSTEMCTL_LOG" ]

# ---------------------------------------------------------------------------
# Section 14: an interrupt during write_unit removes the temp file (P2)
# ---------------------------------------------------------------------------
for sig in INT TERM; do
  reset_fixture
  rc=0
  (
    PATH="$MV_STUB_DIR:$PATH"
    export PATH
    MV_SIGNAL=$sig
    export MV_SIGNAL
    exec "$SH_BIN" "$SCRIPT" install
  ) >"$OUT" 2>"$ERR" || rc=$?
  check "SIG$sig during unit write exits non-zero" [ "$rc" -ne 0 ]
  check "SIG$sig during unit write leaves no temp file behind" \
    sh -c '! ls -1A "$1" 2>/dev/null | grep -qF .tmp.' _ "$UNIT_DIR"
done

# ---------------------------------------------------------------------------
# Section 15: second run is idempotent
# ---------------------------------------------------------------------------
reset_fixture
run_installer install
cp "$WD_SVC" "$TMP_DIR/first.service"
cp "$WD_TMR" "$TMP_DIR/first.timer"
run_installer install
check "second install exits 0" [ "$rc" -eq 0 ]
check "second install rewrites the service byte-identically" cmp -s "$WD_SVC" "$TMP_DIR/first.service"
check "second install rewrites the timer byte-identically" cmp -s "$WD_TMR" "$TMP_DIR/first.timer"
check "second install leaves exactly the watchdog pair" \
  [ "$(ls -1A "$UNIT_DIR" | wc -l | tr -d ' ')" -eq 2 ]
check "second install re-enables the timer" \
  [ "$(grep -cF -- 'enable --now aesop-daemon-watchdog.timer' "$SYSTEMCTL_LOG")" -eq 2 ]

# ---------------------------------------------------------------------------
# Section 16: unresolved CONDUCTOR_ROOT refuses and writes nothing (fail closed)
# ---------------------------------------------------------------------------
reset_fixture
run_installer_no_conductor install
check "unresolved CONDUCTOR_ROOT: install exits non-zero" [ "$rc" -ne 0 ]
check "unresolved CONDUCTOR_ROOT: message names the variable" grep -qF 'CONDUCTOR_ROOT' "$ERR"
check "unresolved CONDUCTOR_ROOT: install writes no unit directory" [ ! -e "$UNIT_DIR" ]
check "unresolved CONDUCTOR_ROOT: install runs no systemctl" [ ! -e "$SYSTEMCTL_LOG" ]
run_installer_no_conductor --cron install
check "unresolved CONDUCTOR_ROOT: --cron refuses too" [ "$rc" -ne 0 ]
check "unresolved CONDUCTOR_ROOT: --cron prints no line" [ ! -s "$OUT" ]

# ---------------------------------------------------------------------------
# Section 17: install path containing a space
# ---------------------------------------------------------------------------
SPACE_CHECKOUT="$TMP_DIR/with space/checkout"
mkdir -p "$SPACE_CHECKOUT"
cp -R "$REPO_ROOT/daemons" "$SPACE_CHECKOUT/daemons"
SPACE_SCRIPT="$SPACE_CHECKOUT/daemons/install-tasks.sh"
reset_fixture
rc=0
sh "$SPACE_SCRIPT" install >"$OUT" 2>"$ERR" || rc=$?
check "install from a path with a space exits 0" [ "$rc" -eq 0 ]
check "spaced path: service ExecStart quotes the watchdog script path" \
  grep -qF "\"$SPACE_CHECKOUT/daemons/run-watchdog.sh\" --once" "$WD_SVC"
check "spaced path: service AESOP_ROOT Environment is quoted and intact" \
  grep -qFx "Environment=\"AESOP_ROOT=$SPACE_CHECKOUT\"" "$WD_SVC"
check "spaced path: service log path is intact" \
  grep -qFx "StandardOutput=append:$SPACE_CHECKOUT/state/cron-watchdog.log" "$WD_SVC"
rc=0
sh "$SPACE_SCRIPT" --cron install >"$OUT" 2>"$ERR" || rc=$?
check "spaced path: cron line single-quotes the watchdog script path" \
  grep -qF "bash '$SPACE_CHECKOUT/daemons/run-watchdog.sh' --once" "$OUT"

# ---------------------------------------------------------------------------
# Section 18: safe_path refusals for a quote and a newline (AESOP_STATE_ROOT)
# ---------------------------------------------------------------------------
reset_fixture
rc=0
env "AESOP_STATE_ROOT=$TMP_DIR/state'quote" "$SH_BIN" "$SCRIPT" --cron install >"$OUT" 2>"$ERR" || rc=$?
check "AESOP_STATE_ROOT with a quote is refused" [ "$rc" -ne 0 ]
check "quote refusal prints no cron line" [ ! -s "$OUT" ]
rc=0
nl_state=$(printf 'state\nroot')
env "AESOP_STATE_ROOT=$nl_state" "$SH_BIN" "$SCRIPT" --cron install >"$OUT" 2>"$ERR" || rc=$?
check "AESOP_STATE_ROOT with a newline is refused" [ "$rc" -ne 0 ]
check "newline refusal names the newline" grep -qF 'newline' "$ERR"

printf '\n%d tests: %d passed, %d failed\n' "$test_count" "$pass_count" "$fail_count"
[ "$fail_count" -eq 0 ]
