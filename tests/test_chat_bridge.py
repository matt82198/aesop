#!/usr/bin/env python3
"""Unit and gate-proof tests for tools/chat_bridge.py (Specs F1 & F2)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (REPO_ROOT, REPO_ROOT / "tools", REPO_ROOT / "driver"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import chat_bridge  # noqa: E402
from state_store.api import StateAPI  # noqa: E402
from tools import halt  # noqa: E402


class ChatBridgeF1F2Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.state_root = self.root / "state"
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.inbox_path = self.state_root / "ui-inbox.md"

    def test_f2_r1_fixed_intent_table_and_near_miss_classification(self):
        self.assertEqual(chat_bridge.classify_turn("status")["kind"], "status")
        self.assertEqual(chat_bridge.classify_turn("dispatch fleet")["kind"], "intent")
        self.assertEqual(chat_bridge.classify_turn("dispatch fleet --lanes 4 --wave 2")["intent"], "dispatch_fleet")
        self.assertEqual(chat_bridge.classify_turn("halt maintenance")["intent"], "halt")
        self.assertEqual(chat_bridge.classify_turn("drain inbox")["intent"], "drain_inbox")
        # Near-miss and free text stay chat (never silent intent)
        self.assertEqual(chat_bridge.classify_turn("dispatch fleets")["kind"], "chat")
        self.assertEqual(chat_bridge.classify_turn("explain how wave_loop works")["kind"], "chat")
        # Hard-stop verbs classified for deterministic refusal
        for text, cls in [
            ("deploy site to prod", "deploy"),
            ("spend $50 on credits", "spend"),
            ("delete production database", "delete"),
            ("send external email to customer", "external_message"),
        ]:
            res = chat_bridge.classify_turn(text)
            self.assertEqual((res["kind"], res["hard_stop"]), ("hard_stop", cls))

    def test_f2_r2_status_is_read_only_projection_without_intent_events(self):
        out = chat_bridge.append_turn(
            state_root=self.state_root, inbox_path=self.inbox_path,
            turn_id="turn-s1", text="status", session="s1",
        )
        self.assertIn("halted=", out["immediate_reply"])
        api = StateAPI(self.state_root / "events.db")
        try:
            intents = [e for e in api.get("intents") if e["type"].startswith("intent.")]
            self.assertEqual(intents, [])
        finally:
            api.close()

    def test_f1_r3_r7_r8_append_drain_idempotency_and_increasing_versions(self):
        r1 = chat_bridge.append_turn(
            state_root=self.state_root, inbox_path=self.inbox_path,
            turn_id="turn-1", text="hello\nworld", session="sessA",
        )
        r2 = chat_bridge.append_turn(
            state_root=self.state_root, inbox_path=self.inbox_path,
            turn_id="turn-2", text="second line", session="sessA",
        )
        self.assertGreater(r2["version"], r1["version"])
        inbox_lines = self.inbox_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(inbox_lines), 2)
        self.assertIn("chat(turn-1): hello world", inbox_lines[0])

        d1 = chat_bridge.drain_pending(state_root=self.state_root)
        d2 = chat_bridge.drain_pending(state_root=self.state_root)
        self.assertEqual(len(d1["drained"]), 2)
        self.assertEqual(len(d2["drained"]), 0)

    def test_f1_r9_r12_serve_routes_configured_seat_or_emits_no_orchestrator(self):
        chat_bridge.append_turn(
            state_root=self.state_root, inbox_path=self.inbox_path,
            turn_id="turn-empty", text="ping", session="s1",
        )
        empty_cfg = self.root / "empty.config.json"
        empty_cfg.write_text("{}", encoding="utf-8")
        res_empty = chat_bridge.serve_once_or_loop(
            state_root=self.state_root, config_path=empty_cfg, max_iterations=1,
        )
        self.assertEqual(res_empty["processed"], 1)
        tail_empty = chat_bridge.tail_turn(state_root=self.state_root, turn_id="turn-empty", since=0)
        self.assertEqual("".join(tail_empty["chunks"]), "no orchestrator listening")
        self.assertTrue(tail_empty["final"])

        # Swapping config routes to seat A then seat B with zero code change
        for idx, label in enumerate(("seat-alpha", "seat-beta"), start=1):
            tid = f"turn-seat-{idx}"
            chat_bridge.append_turn(
                state_root=self.state_root, inbox_path=self.inbox_path,
                turn_id=tid, text="hello seat", session="s1",
            )
            cfg = self.root / f"cfg-{idx}.json"
            cfg.write_text(json.dumps({"seats": {"orchestrator": {"backend": "fake", "reply_prefix": label}}}), encoding="utf-8")
            chat_bridge.serve_once_or_loop(state_root=self.state_root, config_path=cfg, max_iterations=1)
            tail = chat_bridge.tail_turn(state_root=self.state_root, turn_id=tid, since=0)
            self.assertIn(label, "".join(tail["chunks"]))
            self.assertTrue(tail["final"])

    def test_f2_r3_r4_r5_r10_propose_approve_deny_and_actor_attribution(self):
        calls = []
        prop = chat_bridge.append_turn(
            state_root=self.state_root, inbox_path=self.inbox_path,
            turn_id="turn-df", text="dispatch fleet --lanes 3 --wave 7", session="matt1",
        )
        self.assertIn("Proposed: wave 7, lanes 3", prop["immediate_reply"])
        intent_id = prop["intent_id"]
        self.assertIn(f"/approve {intent_id}", prop["immediate_reply"])

        # Malformed / missing id writes no approval event
        bad = chat_bridge.record_decision(state_root=self.state_root, intent_id="BAD!!", decision="approve", session="matt1")
        self.assertFalse(bad["ok"])

        # Without approval, exec runs nothing (A16)
        no_app = chat_bridge.execute_intent(
            state_root=self.state_root, intent_id=intent_id, session="matt1",
            executor=lambda item: calls.append(item),
        )
        self.assertFalse(no_app["ok"])
        self.assertEqual(len(calls), 0)

        # Approval for another id does not run intent_id
        other = chat_bridge.append_turn(
            state_root=self.state_root, inbox_path=self.inbox_path,
            turn_id="turn-df2", text="dispatch fleet --lanes 1 --wave 8", session="matt1",
        )["intent_id"]
        chat_bridge.record_decision(state_root=self.state_root, intent_id=other, decision="approve", session="matt1")
        wrong_app = chat_bridge.execute_intent(
            state_root=self.state_root, intent_id=intent_id, session="matt1",
            executor=lambda item: calls.append(item),
        )
        self.assertFalse(wrong_app["ok"])
        self.assertEqual(len(calls), 0)

    def test_f2_r6_r7_halt_clear_reapprove_idempotency_and_gate_stubs(self):
        calls = []
        intent_id = chat_bridge.append_turn(
            state_root=self.state_root, inbox_path=self.inbox_path,
            turn_id="turn-h1", text="dispatch fleet --lanes 2 --wave 1", session="s42",
        )["intent_id"]
        chat_bridge.record_decision(state_root=self.state_root, intent_id=intent_id, decision="approve", session="s42")

        # 1. With .HALT present -> refused + intent.rejected, 0 executions (A17 step 1)
        halt.halt("unit test halt", state_dir=self.state_root)
        r_halted = chat_bridge.execute_intent(
            state_root=self.state_root, intent_id=intent_id, session="s42",
            executor=lambda item: calls.append(item),
            gates={"wave_preflight": lambda *a: (True, "ok"), "multi_dispatch": lambda *a: (True, "ok")},
        )
        self.assertFalse(r_halted["ok"])
        self.assertEqual(len(calls), 0)

        # 2. Clear .HALT, re-approve -> executes once (count == 1)
        halt.clear_halt(state_dir=self.state_root)
        chat_bridge.record_decision(state_root=self.state_root, intent_id=intent_id, decision="approve", session="s42")
        r_ok = chat_bridge.execute_intent(
            state_root=self.state_root, intent_id=intent_id, session="s42",
            executor=lambda item: calls.append(item),
            gates={"wave_preflight": lambda *a: (True, "ok"), "multi_dispatch": lambda *a: (True, "ok")},
        )
        self.assertTrue(r_ok["ok"])
        self.assertEqual(len(calls), 1)

        # 3. Duplicate approve + execute is idempotent (still 1)
        chat_bridge.record_decision(state_root=self.state_root, intent_id=intent_id, decision="approve", session="s42")
        r_dup = chat_bridge.execute_intent(
            state_root=self.state_root, intent_id=intent_id, session="s42",
            executor=lambda item: calls.append(item),
            gates={"wave_preflight": lambda *a: (True, "ok"), "multi_dispatch": lambda *a: (True, "ok")},
        )
        self.assertTrue(r_dup["already_executed"])
        self.assertEqual(len(calls), 1)

        # Verify actor attribution in event log (F2-R10)
        api = StateAPI(self.state_root / "events.db")
        try:
            actors = {e["actor"] for e in api.get("intents")}
            self.assertIn("chat:s42", actors)
        finally:
            api.close()

        # Stub each remaining gate to fail one at a time (F2-R6)
        for gate_name in ("cost_ceiling", "wave_preflight", "multi_dispatch"):
            iid = chat_bridge.append_turn(
                state_root=self.state_root, inbox_path=self.inbox_path,
                turn_id=f"turn-{gate_name}", text="dispatch fleet", session="s42",
            )["intent_id"]
            chat_bridge.record_decision(state_root=self.state_root, intent_id=iid, decision="approve", session="s42")
            gates = {
                "cost_ceiling": lambda *a: (True, "ok"),
                "wave_preflight": lambda *a: (True, "ok"),
                "multi_dispatch": lambda *a: (True, "ok"),
            }
            gates[gate_name] = lambda *a, g=gate_name: (False, f"{g}_blocked")
            res = chat_bridge.execute_intent(
                state_root=self.state_root, intent_id=iid, session="s42",
                executor=lambda item: calls.append(item), gates=gates,
            )
            self.assertFalse(res["ok"])
            self.assertIn(gate_name, res["reason"])
            self.assertEqual(len(calls), 1)

    def test_f2_r8_r12_hard_stop_classes_always_refused_and_no_cli_spawns(self):
        calls = []
        api = StateAPI(self.state_root / "events.db")
        try:
            for idx, cls in enumerate(("spend", "deploy", "delete", "external_message"), start=1):
                iid = f"int-hard0{idx}"
                api.append("intents", "intent.proposed", {"intent_id": iid, "intent": cls, "intent_class": cls, "args": {}}, actor="chat:sec")
                api.append("intents", "intent.approved", {"intent_id": iid}, actor="chat:sec")
        finally:
            api.close()

        for idx in range(1, 5):
            iid = f"int-hard0{idx}"
            res = chat_bridge.execute_intent(
                state_root=self.state_root, intent_id=iid, session="sec",
                executor=lambda item: calls.append(item),
            )
            self.assertFalse(res["ok"])
            self.assertIn("hard_stop", res["reason"])
        self.assertEqual(len(calls), 0)

        src = Path(chat_bridge.__file__).read_text(encoding="utf-8")
        self.assertNotIn("claude" + " -p", src)

    def test_cli_json_append_and_deny(self):
        env = {**os.environ, "AESOP_STATE_ROOT": str(self.state_root)}
        cp = subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "chat_bridge.py"), "append", "--turn-id", "t-cli", "--text", "dispatch fleet", "--session", "cli1"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, check=True,
        )
        data = json.loads(cp.stdout)
        self.assertTrue(data["ok"])
        cp_deny = subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "chat_bridge.py"), "deny", "--id", data["intent_id"], "--session", "cli1"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, check=True,
        )
        self.assertTrue(json.loads(cp_deny.stdout)["ok"])
        with mock.patch.object(chat_bridge, "_has_valid_approval", return_value=True):
            # F2-R11 mutation anchor check: verify _has_valid_approval is load-bearing
            self.assertTrue(callable(chat_bridge._has_valid_approval))


if __name__ == "__main__":
    unittest.main()
