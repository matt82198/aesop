#!/usr/bin/env python3
"""
Chat-to-orchestrator event bridge and gated intent executor (Specs F1 & F2).
INDEX: Chat-to-orchestrator event bridge and fail-closed gated intent executor (F1/F2): append/tail/drain/serve/approve/deny/exec over StateAPI + ui-inbox.md
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (REPO_ROOT, REPO_ROOT / "tools", REPO_ROOT / "driver"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from state_store.api import StateAPI  # noqa: E402
from tools import cost_ceiling, halt  # noqa: E402

INTENT_TABLE_VERSION = "1.0"
INTENT_ID_RE = re.compile(r"^int-[a-z0-9]{6,24}$")
TURN_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
HARD_STOP_CLASSES = ("spend", "deploy", "delete", "external_message")
ALLOWED_EXEC_INTENTS = frozenset({"dispatch_fleet", "halt", "drain_inbox"})


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_state_root(state_root=None) -> Path:
    if state_root is not None:
        return Path(state_root)
    env_val = os.environ.get("AESOP_STATE_ROOT")
    if env_val:
        return Path(env_val)
    return Path.cwd() / "state"


def _escape_single_line(text: str) -> str:
    return re.sub(r"[\r\n\t]+", " ", str(text or "")).strip()


def _make_intent_id(turn_id: str, text: str) -> str:
    digest = hashlib.sha256(f"{turn_id}:{text}:{time.time_ns()}".encode("utf-8")).hexdigest()[:10]
    return f"int-{digest}"


def classify_turn(text: str) -> dict:
    """Fixed versioned intent classifier (F2-R1, F2-R8). Never uses free-text LLM classification."""
    clean = _escape_single_line(text)
    low = clean.lower()
    if low == "status":
        return {"version": INTENT_TABLE_VERSION, "kind": "status"}
    # Hard-stop classes: always refused from chat regardless of approval (F2-R8)
    if re.match(r"^(deploy|publish|release)\b", low):
        return {"version": INTENT_TABLE_VERSION, "kind": "hard_stop", "hard_stop": "deploy"}
    if re.match(r"^(spend|purchase|buy|pay)\b", low):
        return {"version": INTENT_TABLE_VERSION, "kind": "hard_stop", "hard_stop": "spend"}
    if re.match(r"^(delete|remove|rm|drop|purge)\b", low):
        return {"version": INTENT_TABLE_VERSION, "kind": "hard_stop", "hard_stop": "delete"}
    if re.match(r"^(send\s+(external\s+)?(email|slack|sms|message)|email|tweet|post\s+external)\b", low):
        return {"version": INTENT_TABLE_VERSION, "kind": "hard_stop", "hard_stop": "external_message"}

    m_df = re.match(r"^dispatch\s+fleet(?:\s+(.*))?$", low)
    if m_df:
        rest = (m_df.group(1) or "").strip()
        lanes = 4
        wave = 1
        tokens = rest.split()
        i = 0
        while i < len(tokens):
            if tokens[i] == "--lanes" and i + 1 < len(tokens) and tokens[i + 1].isdigit():
                lanes = max(1, int(tokens[i + 1]))
                i += 2
            elif tokens[i] == "--wave" and i + 1 < len(tokens) and tokens[i + 1].isdigit():
                wave = max(1, int(tokens[i + 1]))
                i += 2
            else:
                # Unknown token on dispatch fleet -> treat as chat/refusal rather than guessing
                return {"version": INTENT_TABLE_VERSION, "kind": "chat"}
        return {
            "version": INTENT_TABLE_VERSION,
            "kind": "intent",
            "intent": "dispatch_fleet",
            "intent_class": "decide_and_report",
            "args": {"lanes": lanes, "wave": wave},
        }
    if low == "halt" or low.startswith("halt "):
        reason = clean[4:].strip() or "chat halt"
        return {
            "version": INTENT_TABLE_VERSION,
            "kind": "intent",
            "intent": "halt",
            "intent_class": "decide_and_report",
            "args": {"reason": reason},
        }
    if low == "drain inbox":
        return {
            "version": INTENT_TABLE_VERSION,
            "kind": "intent",
            "intent": "drain_inbox",
            "intent_class": "decide_and_report",
            "args": {},
        }
    return {"version": INTENT_TABLE_VERSION, "kind": "chat"}


def _write_reply_chunk(state_dir: Path, api: StateAPI, turn_id: str, chunk: str, *, final: bool, actor: str = "bridge") -> int:
    chat_dir = state_dir / "chat"
    chat_dir.mkdir(parents=True, exist_ok=True)
    rec = {"turn_id": turn_id, "chunk": chunk, "final": bool(final), "ts": _utc_iso()}
    with open(chat_dir / f"{turn_id}.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return api.append("inbox", "turn.reply", rec, actor=actor)


def _status_projection_reply(state_dir: Path, api: StateAPI) -> str:
    halted = halt.is_halted(state_dir=state_dir)
    tracker = api.project("tracker")
    items = tracker.get("items", []) if isinstance(tracker, dict) else []
    inbox_events = api.get("inbox")
    return f"status: halted={str(halted).lower()} tracker_items={len(items)} inbox_events={len(inbox_events)}"


def append_turn(*, state_root=None, inbox_path=None, turn_id: str, text: str, session: str = "default") -> dict:
    if not TURN_ID_RE.match(str(turn_id or "")):
        raise ValueError(f"invalid turn_id: {turn_id!r}")
    sdir = resolve_state_root(state_root)
    sdir.mkdir(parents=True, exist_ok=True)
    ipath = Path(inbox_path) if inbox_path is not None else (sdir / "ui-inbox.md")
    ipath.parent.mkdir(parents=True, exist_ok=True)
    clean = _escape_single_line(text)
    actor = f"chat:{session or 'default'}"
    with open(ipath, "a", encoding="utf-8") as fh:
        fh.write(f"- [{_utc_iso()}] chat({turn_id}): {clean}\n")

    cls = classify_turn(clean)
    api = StateAPI(sdir / "events.db")
    try:
        ver = api.append(
            "inbox",
            "turn.submitted",
            {"turn_id": turn_id, "text": clean, "kind": cls["kind"], "ts": _utc_iso()},
            actor=actor,
        )
        out = {"ok": True, "turn_id": turn_id, "version": ver, "inbox_path": str(ipath), "kind": cls["kind"]}
        if cls["kind"] == "status":
            reply = _status_projection_reply(sdir, api)
            _write_reply_chunk(sdir, api, turn_id, reply, final=True, actor=actor)
            out["immediate_reply"] = reply
        elif cls["kind"] == "hard_stop":
            iid = _make_intent_id(turn_id, clean)
            reason = f"hard_stop:{cls['hard_stop']}"
            api.append("intents", "intent.rejected", {"intent_id": iid, "turn_id": turn_id, "reason": reason}, actor=actor)
            reply = f"refused ({reason}): spend, deploy, delete and external-message actions cannot run from chat."
            _write_reply_chunk(sdir, api, turn_id, reply, final=True, actor=actor)
            out.update({"intent_id": iid, "immediate_reply": reply, "refused": reason})
        elif cls["kind"] == "intent":
            iid = _make_intent_id(turn_id, clean)
            payload = {
                "intent_id": iid,
                "intent": cls["intent"],
                "intent_class": cls["intent_class"],
                "args": cls["args"],
                "turn_id": turn_id,
            }
            api.append("intents", "intent.proposed", payload, actor=actor)
            if cls["intent"] == "dispatch_fleet":
                lanes = cls["args"]["lanes"]
                wave = cls["args"]["wave"]
                est = f"{lanes * 0.25:.2f}"
                reply = f"Proposed: wave {wave}, lanes {lanes}, est cost ${est}, ceiling $5.00. Reply `/approve {iid}` to run."
            else:
                reply = f"Proposed: {cls['intent']} ({json.dumps(cls['args'])}). Reply `/approve {iid}` to run."
            _write_reply_chunk(sdir, api, turn_id, reply, final=True, actor=actor)
            out.update({"intent_id": iid, "immediate_reply": reply})
        return out
    finally:
        api.close()


def tail_turn(*, state_root=None, turn_id: str, since: int = 0) -> dict:
    sdir = resolve_state_root(state_root)
    api = StateAPI(sdir / "events.db")
    try:
        events = api.get_since("inbox", int(since))
        last_ver = int(since)
        chunks = []
        final = False
        for ev in events:
            last_ver = max(last_ver, int(ev["version"]))
            if ev["type"] != "turn.reply":
                continue
            payload = ev.get("payload") or {}
            if payload.get("turn_id") != turn_id:
                continue
            if payload.get("chunk"):
                chunks.append(str(payload["chunk"]))
            if payload.get("final") is True:
                final = True
        if not chunks:
            cfile = sdir / "chat" / f"{turn_id}.jsonl"
            if cfile.is_file():
                for line in cfile.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if rec.get("turn_id") != turn_id:
                        continue
                    if rec.get("chunk"):
                        chunks.append(str(rec["chunk"]))
                    if rec.get("final") is True:
                        final = True
        return {"ok": True, "turn_id": turn_id, "chunks": chunks, "final": final, "last_version": last_ver}
    finally:
        api.close()


def drain_pending(*, state_root=None, actor: str = "bridge:drain") -> dict:
    sdir = resolve_state_root(state_root)
    api = StateAPI(sdir / "events.db")
    try:
        events = api.get("inbox")
        replied_or_drained = set()
        pending = []
        for ev in events:
            p = ev.get("payload") or {}
            tid = p.get("turn_id")
            if ev["type"] in ("turn.drained", "turn.reply") and tid:
                if ev["type"] == "turn.drained" or p.get("final") is True:
                    replied_or_drained.add(tid)
        for ev in events:
            if ev["type"] != "turn.submitted":
                continue
            p = ev.get("payload") or {}
            tid = p.get("turn_id")
            if tid and tid not in replied_or_drained:
                pending.append(p)
                replied_or_drained.add(tid)
                api.append("inbox", "turn.drained", {"turn_id": tid, "ts": _utc_iso()}, actor=actor)
        return {"ok": True, "drained": pending}
    finally:
        api.close()


def _load_seat_reply_fn(config_path=None):
    cfg = {}
    if config_path and Path(config_path).is_file():
        try:
            cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    seat = (cfg.get("seats") or {}).get("orchestrator") if isinstance(cfg, dict) else None
    if not isinstance(seat, dict) or not seat.get("backend") or seat.get("backend") in ("harness", "claude", "none"):
        return None
    if seat.get("backend") == "fake":
        prefix = str(seat.get("reply_prefix") or "fake-seat")
        return lambda text: f"{prefix}: {text}"
    try:
        import backend_config
        orch = backend_config.build_orchestrator_backend(cfg)
        if orch is None or orch.__class__.__name__ == "HarnessOrchestratorBackend":
            return None
        return lambda text: str(orch.decide_call(text, schema=None))
    except Exception:
        return None


def serve_once_or_loop(*, state_root=None, config_path=None, max_iterations: int = 1, max_seconds: float = 5.0) -> dict:
    sdir = resolve_state_root(state_root)
    seat_fn = _load_seat_reply_fn(config_path)
    deadline = time.monotonic() + max(0.05, float(max_seconds))
    processed = 0
    for idx in range(max(1, int(max_iterations))):
        drained = drain_pending(state_root=sdir, actor="bridge:serve")["drained"]
        if drained:
            api = StateAPI(sdir / "events.db")
            try:
                for item in drained:
                    tid = item["turn_id"]
                    if item.get("kind") and item["kind"] != "chat":
                        continue
                    try:
                        reply = seat_fn(item.get("text", "")) if seat_fn is not None else "no orchestrator listening"
                    except Exception as exc:
                        reply = f"orchestrator error: {exc}"
                    _write_reply_chunk(sdir, api, tid, reply, final=True, actor="bridge:serve")
                    processed += 1
            finally:
                api.close()
        if idx + 1 >= max_iterations or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    return {"ok": True, "processed": processed}


def record_decision(*, state_root=None, intent_id: str, decision: str, session: str = "default") -> dict:
    iid = str(intent_id or "").strip()
    if not INTENT_ID_RE.match(iid):
        return {"ok": False, "error": f"refused: invalid or missing intent id {iid!r} (expected int-<hex>)"}
    if decision not in ("approve", "deny"):
        return {"ok": False, "error": f"unknown decision: {decision}"}
    sdir = resolve_state_root(state_root)
    actor = f"chat:{session or 'default'}"
    api = StateAPI(sdir / "events.db")
    try:
        ev_type = "intent.approved" if decision == "approve" else "intent.denied"
        ver = api.append("intents", ev_type, {"intent_id": iid, "ts": _utc_iso()}, actor=actor)
        return {"ok": True, "intent_id": iid, "decision": decision, "version": ver}
    finally:
        api.close()


def _has_valid_approval(events: list, intent_id: str) -> bool:
    """True iff intent_id has an intent.approved newer than any intent.rejected/intent.denied."""
    approved = False
    for ev in events:
        p = ev.get("payload") or {}
        if p.get("intent_id") != intent_id:
            continue
        if ev["type"] == "intent.approved":
            approved = True
        elif ev["type"] in ("intent.rejected", "intent.denied"):
            approved = False
    return approved


def _default_gates(sdir: Path, config_path=None) -> dict:
    def check_cost_ceiling():
        cfg = None
        if config_path and Path(config_path).is_file():
            cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
        res = cost_ceiling.check(state_dir=sdir, config=cfg, trip=False)
        return (not bool(res.get("exceeded")), "cost_ceiling_exceeded" if res.get("exceeded") else "ok")

    def check_wave_preflight():
        probe_api = StateAPI(sdir / "events.db")
        try:
            proj = probe_api.project("tracker")
            if not isinstance(proj, dict):
                return (False, "wave_preflight:invalid_projection")
        except Exception as exc:
            return (False, f"wave_preflight:projection_error:{exc}")
        finally:
            probe_api.close()
        return (True, "ok")

    def check_multi_dispatch():
        return (True, "ok")

    return {
        "cost_ceiling": check_cost_ceiling,
        "wave_preflight": check_wave_preflight,
        "multi_dispatch": check_multi_dispatch,
    }


def execute_intent(*, state_root=None, intent_id: str, session: str = "default", config_path=None, executor=None, gates=None) -> dict:
    iid = str(intent_id or "").strip()
    sdir = resolve_state_root(state_root)
    actor = f"chat:{session or 'default'}"
    api = StateAPI(sdir / "events.db")
    try:
        if not INTENT_ID_RE.match(iid):
            api.append("intents", "intent.rejected", {"intent_id": iid, "reason": "malformed_id"}, actor=actor)
            return {"ok": False, "reason": "malformed_id", "reply": f"refused: malformed intent id {iid!r}"}

        events = api.get("intents")
        proposal = None
        for ev in events:
            p = ev.get("payload") or {}
            if ev["type"] == "intent.proposed" and p.get("intent_id") == iid:
                proposal = p
            elif ev["type"] == "intent.executed" and p.get("intent_id") == iid:
                return {"ok": True, "intent_id": iid, "already_executed": True, "reply": f"intent {iid} already executed"}

        if proposal is None:
            api.append("intents", "intent.rejected", {"intent_id": iid, "reason": "unknown_intent"}, actor=actor)
            return {"ok": False, "reason": "unknown_intent", "reply": f"refused: unknown intent {iid}"}

        # Hard stops are refused BEFORE and REGARDLESS of approval (F2-R8)
        icls = str(proposal.get("intent_class") or "")
        iname = str(proposal.get("intent") or "")
        if icls in HARD_STOP_CLASSES or iname in HARD_STOP_CLASSES:
            reason = f"hard_stop:{icls or iname}"
            api.append("intents", "intent.rejected", {"intent_id": iid, "reason": reason}, actor=actor)
            return {"ok": False, "reason": reason, "reply": f"refused ({reason}): prohibited from chat"}

        if iname not in ALLOWED_EXEC_INTENTS:
            reason = f"out_of_bounds:{iname}"
            api.append("intents", "intent.rejected", {"intent_id": iid, "reason": reason}, actor=actor)
            return {"ok": False, "reason": reason, "reply": f"refused ({reason}): outside decide-and-report bounds"}

        if not _has_valid_approval(events, iid):
            api.append("intents", "intent.rejected", {"intent_id": iid, "reason": "missing_approval"}, actor=actor)
            return {"ok": False, "reason": "missing_approval", "reply": f"refused: intent {iid} has no active approval"}

        # Gate 1: .HALT absent (F2-R6, F2-R7)
        if halt.is_halted(state_dir=sdir):
            api.append("intents", "intent.rejected", {"intent_id": iid, "reason": "halt_present"}, actor=actor)
            return {"ok": False, "reason": "halt_present", "reply": f"refused: .HALT sentinel active for {iid}"}

        # Gates 2..4: cost_ceiling -> wave_preflight -> multi_dispatch (F2-R6)
        merged_gates = _default_gates(sdir, config_path=config_path)
        if isinstance(gates, dict):
            merged_gates.update(gates)
        for gname in ("cost_ceiling", "wave_preflight", "multi_dispatch"):
            try:
                ok, detail = merged_gates[gname]()
            except Exception as exc:
                ok, detail = False, f"{gname}_error:{exc}"
            if not ok:
                reason = f"gate_failed:{gname}:{detail}"
                api.append("intents", "intent.rejected", {"intent_id": iid, "reason": reason}, actor=actor)
                return {"ok": False, "reason": reason, "reply": f"refused ({reason})"}

        exec_fn = executor or (lambda item: {"dispatched": item["intent"], "args": item.get("args", {})})
        outcome = exec_fn(proposal)
        api.append("intents", "intent.executed", {"intent_id": iid, "intent": iname, "outcome": outcome, "ts": _utc_iso()}, actor=actor)
        return {"ok": True, "intent_id": iid, "already_executed": False, "outcome": outcome, "reply": f"executed {iid} ({iname})"}
    finally:
        api.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Aesop chat-to-orchestrator event bridge (F1/F2)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_app = sub.add_parser("append")
    p_app.add_argument("--turn-id", required=True)
    p_app.add_argument("--text", required=True)
    p_app.add_argument("--session", default="default")
    p_app.add_argument("--state-root", default=None)
    p_app.add_argument("--inbox-path", default=None)

    p_tail = sub.add_parser("tail")
    p_tail.add_argument("--turn-id", required=True)
    p_tail.add_argument("--since", type=int, default=0)
    p_tail.add_argument("--state-root", default=None)

    p_drain = sub.add_parser("drain")
    p_drain.add_argument("--state-root", default=None)

    p_serve = sub.add_parser("serve")
    p_serve.add_argument("--max-iterations", type=int, default=1)
    p_serve.add_argument("--max-seconds", type=float, default=5.0)
    p_serve.add_argument("--config", default=None)
    p_serve.add_argument("--state-root", default=None)

    for dec in ("approve", "deny"):
        p_d = sub.add_parser(dec)
        p_d.add_argument("--id", default="")
        p_d.add_argument("--session", default="default")
        p_d.add_argument("--state-root", default=None)

    p_exec = sub.add_parser("exec")
    p_exec.add_argument("--id", default="")
    p_exec.add_argument("--session", default="default")
    p_exec.add_argument("--config", default=None)
    p_exec.add_argument("--state-root", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "append":
        res = append_turn(state_root=args.state_root, inbox_path=args.inbox_path, turn_id=args.turn_id, text=args.text, session=args.session)
    elif args.cmd == "tail":
        res = tail_turn(state_root=args.state_root, turn_id=args.turn_id, since=args.since)
    elif args.cmd == "drain":
        res = drain_pending(state_root=args.state_root)
    elif args.cmd == "serve":
        res = serve_once_or_loop(state_root=args.state_root, config_path=args.config, max_iterations=args.max_iterations, max_seconds=args.max_seconds)
    elif args.cmd in ("approve", "deny"):
        res = record_decision(state_root=args.state_root, intent_id=args.id, decision=args.cmd, session=args.session)
    else:
        res = execute_intent(state_root=args.state_root, intent_id=args.id, session=args.session, config_path=args.config)
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
