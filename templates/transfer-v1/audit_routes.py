"""Find unreviewed source files referencing Aesop agent-text transfer endpoints.

Run from any directory. This is a discovery check; the named tests exercise the contracts.
"""
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SIGNALS = re.compile(
    r"codex_send\.py|console_send\.py|--output-last-message|ui-inbox\.md|activity\.jsonl|chat_bridge\.py"
    r"|\b(?:postPeerMessage|dispatchPoolTarget|append_to_inbox|render_row|feedFrames|append_reply|fleet_prompt_extractor"
    r"|valid_event|transfer_v1|agy_stream|agy_json|codex_answer|run_worker_pool)\b"
    r"|codex[^\r\n]{0,22}\bexec\b|agy[^\r\n]{0,18}(?:-p\b|--print\b)|shape-confirmed|verify_handback\b|tracker-inbox\.jsonl|\b(?:validate_tracker|drain_tracker_inbox)\b"
    r"|(?:dispatch|peer-index|pool-pointer|activity)\.template|(?:handback|review-prompt|chat-reply)\.schema"
)
GROUPS = {
    "Dashboard and remote inbox": (
        "ui/config.py ui/handler.py ui/api/submit.py tools/remote_inbox.py tools/inbox_drain.py templates/transfer-v1/inbox_wire.py",
        "tests/test_remote_inbox.py tests/test_ui_handler.py tests/test_tools_inbox_drain.py"),
    "Tracker item intake": ("ui/collectors.py ui/api/tracker.py ui/serve.py ui/sse.py",
                            "tests/test_collectors.py tests/test_ui_collectors.py tests/test_api_tracker.py"),
    "Orchestrator chat": ("chat/backends/orchestrator_source.mjs tools/chat_bridge.py",
                          "tests/chat-orchestrator-backend.test.mjs tests/test_chat_bridge.py"),
    "Activity, status and approval": (
        "auth/approval.mjs chat/activity_feed.mjs driver/activity_feed.py driver/cross_llm_bus.py driver/fleet_probe.py",
        "tests/chat-approval-flow.test.mjs tests/chat-activity-feed.test.mjs tests/test_cross_llm_bus.py tests/test_fleet_probe.py"),
    "Peer bus and worker pool": ("chat/cli.mjs chat/peer_bus.mjs driver/worker_pool.py",
                                "tests/chat-peer-bus.test.mjs tests/chat-worker-pool.test.mjs tests/test_worker_pool.py"),
    "Native launch and return": (
        "chat/job_control.mjs chat/launch_kinds.mjs driver/backend_config.py driver/native_returns.py driver/headless_cli_driver.py",
        "tests/chat-launch-kinds.test.mjs tests/chat-job-control.test.mjs tests/test_headless_cli_driver.py"),
    "Dispatch, handback and wave": (
        "driver/wave_bridge.py driver/wave_loop.py driver/wave_scheduler.py skills/buildsystem/wave-flat-dispatch.template.mjs "
        "templates/transfer-v1/transfer_v1.py tools/verify_handback.py tools/receipt_common.py",
        "templates/transfer-v1/check_examples.py tests/test_wave_bridge.py tests/test_verify_handback.py"),
    "Review prompt export": ("tools/transcript_reader.py tools/fleet_prompt_extractor.py", "tests/test_transcript_reader.py"),
    "Diagnostics and fixtures referencing routes": (
        "monitor/collect-signals.mjs tools/doctor.js tools/power_selftest.py tools/verify_submit_encoding.py templates/transfer-v1/check_examples.py",
        "tests/cli-doctor-codex-exec.test.mjs"),
}
SOURCE = {".py", ".mjs", ".js", ".cjs", ".ts", ".tsx", ".sh", ".ps1", ".cmd", ".bat"}


def main():
    owners = {path: group for group, (sources, _) in GROUPS.items() for path in sources.split()}
    proof = {path for _, tests in GROUPS.values() for path in tests.split()}
    missing = sorted(path for path in proof if not (ROOT / path).is_file())
    listed = subprocess.check_output(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=ROOT)
    hits = []
    for name in listed.decode("utf-8").split("\0"):
        path = ROOT / name
        if (not name or name.startswith(("tests/", "bench/", "node_modules/")) or path.suffix not in SOURCE
                or path == Path(__file__).resolve() or not path.is_file()):
            continue
        if SIGNALS.search(path.read_text(encoding="utf-8-sig", errors="replace")):
            hits.append(name)
    unknown = sorted(set(hits) - owners.keys())
    print(json.dumps({"matched_files": len(hits), "unreviewed": unknown, "missing_test_files": missing}, indent=2))
    return int(bool(unknown or missing or not hits))


if __name__ == "__main__":
    raise SystemExit(main())
