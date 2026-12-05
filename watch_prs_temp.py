#!/usr/bin/env python3
import subprocess
import json
import time
import sys
from datetime import datetime

REPO = "matt82198/aesop"
PRS = [1376, 1375, 1374]
MAX_WAIT_SECONDS = 2400
POLL_INTERVAL = 120
START_TIME = time.time()

pr_status = {}
pr_done = {}

# Initialize
for pr in PRS:
    pr_done[pr] = False

print(f"Starting PR watch loop at {datetime.utcnow().isoformat()}Z")
poll_count = 0

while True:
    poll_count += 1
    print(f"\n=== Poll #{poll_count} at {datetime.utcnow().isoformat()}Z ===")

    all_done = True

    for pr in PRS:
        if pr_done[pr]:
            print(f"PR #{pr}: already DONE, skipping")
            continue

        print(f"Checking PR #{pr}...")
        try:
            result = subprocess.run(
                [
                    "gh", "pr", "view", str(pr), "--repo", REPO,
                    "--json", "state,mergeCommit,mergeStateStatus,statusCheckRollup"
                ],
                capture_output=True,
                text=True,
                check=True
            )
            data = json.loads(result.stdout)
            pr_status[pr] = data

            state = data.get("state", "UNKNOWN")

            # Count failures and pending checks
            check_rollup = data.get("statusCheckRollup", [])
            failed_checks = [c for c in check_rollup if c.get("conclusion") == "FAILURE"]
            pending_checks = [c for c in check_rollup if c.get("status") != "COMPLETED"]

            failed_count = len(failed_checks)
            pending_count = len(pending_checks)

            print(f"  State: {state}, Failed: {failed_count}, Pending: {pending_count}")
            print(f"  Full response: {json.dumps(data, indent=2)}")

            # Check if DONE
            if state == "MERGED" or state == "CLOSED" or (failed_count > 0 and pending_count == 0):
                print(f"  -> PR #{pr} is DONE")
                pr_done[pr] = True
            else:
                print(f"  -> PR #{pr} still in progress")
                all_done = False

        except subprocess.CalledProcessError as e:
            print(f"ERROR checking PR #{pr}: {e.stderr}")
            all_done = False
        except json.JSONDecodeError as e:
            print(f"ERROR parsing JSON for PR #{pr}: {e}")
            all_done = False

    # Check time
    elapsed = time.time() - START_TIME
    if elapsed >= MAX_WAIT_SECONDS:
        print(f"\nTIMEOUT: 40 minutes reached. Stopping watch loop.")
        break

    if all_done:
        print(f"\nAll PRs are DONE. Exiting watch loop.")
        break

    print(f"\nSleeping {POLL_INTERVAL} seconds before next poll...")
    time.sleep(POLL_INTERVAL)

print("\n=== Final Status Summary ===")
for pr in PRS:
    if pr in pr_status:
        print(f"\nPR #{pr} final state:")
        print(json.dumps(pr_status[pr], indent=2))

# Get origin/main sha
print("\n=== Recording origin/main SHA ===")
try:
    result = subprocess.run(
        ["git", "-C", "/c/Users/matt8/aesop", "ls-remote", "origin", "refs/heads/main"],
        capture_output=True,
        text=True,
        check=True
    )
    main_sha = result.stdout.split()[0]
    print(f"origin/main SHA: {main_sha}")
except Exception as e:
    print(f"ERROR getting origin/main SHA: {e}")

end_time = datetime.utcnow().isoformat() + "Z"
elapsed_int = int(time.time() - START_TIME)
print(f"\nWatch started at: 2026-10-29T03:47:27Z")
print(f"Watch ended at: {end_time}")
print(f"Duration: {elapsed_int // 60} minutes {elapsed_int % 60} seconds")
print(f"Tool call count (polls): {poll_count}")
