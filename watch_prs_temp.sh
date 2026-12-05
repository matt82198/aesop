#!/bin/bash
set -e

REPO="matt82198/aesop"
PRS=(1376 1375 1374)
MAX_WAIT_SECONDS=2400
POLL_INTERVAL=120
START_TIME=$(date +%s)

declare -A pr_status
declare -A pr_done

# Initialize
for pr in "${PRS[@]}"; do
  pr_done[$pr]=0
done

echo "Starting PR watch loop at $(date -u)"
poll_count=0

while true; do
  poll_count=$((poll_count + 1))
  echo ""
  echo "=== Poll #$poll_count at $(date -u) ==="

  all_done=1

  for pr in "${PRS[@]}"; do
    if [ "${pr_done[$pr]}" -eq 1 ]; then
      echo "PR #$pr: already DONE, skipping"
      continue
    fi

    echo "Checking PR #$pr..."
    result=$(gh pr view "$pr" --repo "$REPO" --json state,mergeCommit,mergeStateStatus,statusCheckRollup --jq '{state,mergeCommit,mergeStateStatus,failed:[.statusCheckRollup[]|select(.conclusion=="FAILURE")|.name],pending:[.statusCheckRollup[]|select(.status!="COMPLETED")|.name]}' 2>&1) || {
      echo "ERROR checking PR #$pr: $result"
      continue
    }

    pr_status[$pr]="$result"

    state=$(echo "$result" | jq -r '.state')
    failed_count=$(echo "$result" | jq '.failed | length')
    pending_count=$(echo "$result" | jq '.pending | length')

    echo "  State: $state, Failed: $failed_count, Pending: $pending_count"
    echo "  Full response: $result"

    # Check if DONE
    if [ "$state" = "MERGED" ] || [ "$state" = "CLOSED" ] || ([ "$failed_count" -gt 0 ] && [ "$pending_count" -eq 0 ]); then
      echo "  -> PR #$pr is DONE"
      pr_done[$pr]=1
    else
      echo "  -> PR #$pr still in progress"
      all_done=0
    fi
  done

  # Check time
  elapsed=$(($(date +%s) - START_TIME))
  if [ $elapsed -ge $MAX_WAIT_SECONDS ]; then
    echo ""
    echo "TIMEOUT: 40 minutes reached. Stopping watch loop."
    break
  fi

  if [ $all_done -eq 1 ]; then
    echo ""
    echo "All PRs are DONE. Exiting watch loop."
    break
  fi

  echo ""
  echo "Sleeping $POLL_INTERVAL seconds before next poll..."
  sleep $POLL_INTERVAL
done

echo ""
echo "=== Final Status Summary ==="
for pr in "${PRS[@]}"; do
  if [ -n "${pr_status[$pr]}" ]; then
    echo ""
    echo "PR #$pr final state:"
    echo "${pr_status[$pr]}" | jq '.'
  fi
done

# Get origin/main sha
echo ""
echo "=== Recording origin/main SHA ==="
main_sha=$(git -C /c/Users/matt8/aesop ls-remote origin refs/heads/main | awk '{print $1}')
echo "origin/main SHA: $main_sha"

end_time=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
echo ""
echo "Watch started at: 2026-10-29T03:47:27Z"
echo "Watch ended at: $end_time"
echo "Duration: $((elapsed / 60)) minutes $((elapsed % 60)) seconds"
echo "Tool call count (polls): $poll_count"
