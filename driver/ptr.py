import argparse, json, sys
from pathlib import Path
from driver.cas_store import inspect_ptr, pin_envelope, raw_bytes, search_ptr, slice_ptr

class _Parser(argparse.ArgumentParser):
    def error(self, message): raise ValueError(message)

def main(argv=None) -> int:
    p = _Parser(prog="python -m driver.ptr")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("pin")
    for flag, dflt in (("--file", None), ("--kind", "artifact"), ("--content-type", "text/plain; charset=utf-8"), ("--thread-id", ""), ("--created-utc", None), ("--in-reply-to", None)): sp.add_argument(flag, default=dflt)
    sub.add_parser("inspect").add_argument("ptr_id")
    ss = sub.add_parser("slice"); ss.add_argument("ptr_id"); ss.add_argument("--field", default="body"); ss.add_argument("--offset", type=int, default=0); ss.add_argument("--limit", type=int, default=4096)
    sr = sub.add_parser("raw"); sr.add_argument("ptr_id"); sr.add_argument("--field", default="body")
    sq = sub.add_parser("search"); sq.add_argument("ptr_id"); sq.add_argument("query"); sq.add_argument("--field", default="body"); sq.add_argument("--max-hits", type=int, default=20); sq.add_argument("--regex", action="store_true")
    try:
        ns = p.parse_args(argv)
        if ns.cmd == "raw": sys.stdout.buffer.write(raw_bytes(ns.ptr_id, field=ns.field)); return 0
        out = pin_envelope({"body": Path(ns.file).read_bytes() if ns.file else sys.stdin.buffer.read(), "kind": ns.kind, "content_type": ns.content_type, "thread_id": ns.thread_id, "created_utc": ns.created_utc, "in_reply_to_ptr": ns.in_reply_to}) if ns.cmd == "pin" else inspect_ptr(ns.ptr_id) if ns.cmd == "inspect" else slice_ptr(ns.ptr_id, field=ns.field, offset=ns.offset, limit=ns.limit) if ns.cmd == "slice" else search_ptr(ns.ptr_id, ns.query, field=ns.field, max_hits=ns.max_hits, regex=ns.regex)
        sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8")); return 0
    except (ValueError, KeyError, OSError) as exc:
        sys.stderr.write(f"error: {exc}\n"); return 2

if __name__ == "__main__": raise SystemExit(main())
