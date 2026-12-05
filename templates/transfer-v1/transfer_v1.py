"""Canonical Aesop v1 wire encoder and verifier. Requires jsonschema 4.18+."""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from string import Formatter
from uuid import UUID

from jsonschema import Draft7Validator, ValidationError
from referencing import Registry, Resource

HERE = Path(__file__).resolve().parent


def load(name):
    return json.loads((HERE / name).read_bytes())


def canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check_path(path):
    # All portable object names are relative to a trusted root, even on Windows.
    devices = {"con", "nul", "aux", "prn", *(f"com{i}" for i in range(1, 10)),
               *(f"lpt{i}" for i in range(1, 10))}
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", path):
        raise ValueError("unsafe logical path")
    for part in path.split("/"):
        if part in ("", ".", "..") or part.endswith(".") or part.lower().split(".")[0] in devices:
            raise ValueError("unsafe logical path")


def render(kind, fields, validator):
    validator.validate(fields)
    layout = load(kind + ".template.json")
    # format_map only interprets trusted templates. Values stay literal.
    values = {key: "-" if value is None else value for key, value in fields.items()}
    if kind in ("dispatch", "handback", "note"):
        for key in ("report_path", "brief_path"):
            check_path(fields[key])
    if kind == "dispatch" and "inline_brief" in fields:
        brief = fields["inline_brief"].encode("utf-8")
        if digest(brief) != fields["brief_sha256"]:
            raise ValueError("inline brief differs from the assigned brief")
    if kind == "handback":
        stdout = fields["ls_remote"]
        if stdout is not None:
            parts = stdout.split("\t")
            if (len(parts) != 2 or parts != [fields["head_sha"], "refs/heads/" + fields["branch"]]):
                raise ValueError("remote line differs from the declared branch or head")
        if fields["status"] == "DONE" and fields["head_sha"] is None:
            raise ValueError("missing head")
        if fields["status"] != "DONE" and not (fields["next_action"] or "").strip():
            raise ValueError("missing next action")
        ids = [item["id"] for item in fields.get("findings", [])]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate finding id")
        for finding in fields.get("findings", []):
            for name in finding["files"]:
                check_path(name)
            if not set(finding["evidence"]).issubset(fields["evidence"]):
                raise ValueError("finding cites evidence absent from report")
        for name in fields["evidence"]:
            check_path(name)
    lines = [line.format_map(values) for line in layout["lines"]]
    if any(line.splitlines() != [line] for line in lines):
        raise ValueError("header must be one plain line")
    if "repeat" in layout:
        repeat = layout["repeat"]
        lines.extend(repeat["line"].format(task=fields["task"], item=item)
                     for item in fields[repeat["field"]])
    if layout["detail"]:
        details = {key: fields[key] for key in layout["detail"]}
        details.update({key: fields[key] for key in layout.get("optional_detail", []) if key in fields})
        lines.append("DETAILS " + canonical(details).decode("utf-8"))
    return ("\n".join(lines) + "\n").encode("utf-8")


def read_rendered(kind, data, validator):
    """Parse only the selected layout, then prove the record regenerates the same bytes."""
    if len(data) > 16777216 or not data.endswith(b"\n"):
        raise ValueError("invalid body size or termination")
    lines = iter(data[:-1].decode("utf-8").split("\n"))
    layout = load(kind + ".template.json")
    fields = {}
    for pattern in layout["lines"]:
        line = next(lines, None)
        if line is None:
            raise ValueError("missing header")
        if pattern.startswith("PURPOSE: "):
            prefix = "PURPOSE: "
            purpose, separator, status = line[len(prefix):].rpartition("; status: ")
            if not line.startswith(prefix) or not separator:
                raise ValueError("invalid PURPOSE")
            fields.update(purpose=purpose, purpose_status=status)
            continue
        (prefix, key, _, _), = Formatter().parse(pattern)
        if not line.startswith(prefix):
            raise ValueError("unexpected header")
        value = line[len(prefix):]
        if key == "version" and value == "1":
            value = 1
        if key in {"ls_remote", "head_sha"} and value == "-":
            value = None
        fields[key] = value
    tail = list(lines)
    if "repeat" in layout:
        prefix = "GH-REQUEST " + fields["task"] + " "
        requests = []
        for item in tail:
            if not item.startswith(prefix):
                break
            requests.append(item[len(prefix):])
        fields["gh_requests"] = requests
        tail = tail[len(requests):]
    if layout["detail"]:
        if len(tail) != 1 or not tail[0].startswith("DETAILS "):
            raise ValueError("missing or extra details")
        details = json.loads(tail[0][8:])
        if (not isinstance(details, dict) or not set(layout["detail"]).issubset(details)
                or set(details) - set(layout["detail"]) - set(layout.get("optional_detail", []))):
            raise ValueError("wrong details keys")
        fields.update(details)
    elif tail:
        raise ValueError("unexpected trailing text")
    # Canonical re-render rejects duplicate keys, padding, delimiters and suffixes.
    if render(kind, fields, validator) != data:
        raise ValueError("noncanonical body")
    return fields


def manifest(objects):
    leaves = [{"path": path, "bytes": len(data), "sha256": digest(data)}
              for path, data in sorted(objects.items())]
    Draft7Validator(load("manifest.schema.json")).validate(leaves)
    for leaf in leaves:
        check_path(leaf["path"])
    if len({leaf["path"].lower() for leaf in leaves}) != len(leaves):
        raise ValueError("aliased names")
    if sum(leaf["bytes"] for leaf in leaves) > 64 * 1024 * 1024:
        raise ValueError("transfer exceeds byte budget")
    return canonical(leaves)


def verify_delivery(pointer, raw_manifest, objects):
    Draft7Validator(load("pointer.schema.json")).validate(pointer)
    for key in ("manifest", "body"):
        check_path(pointer[key])
    if len(raw_manifest) > 128 * 1024 or Path(pointer["manifest"]).name != pointer["root"] + ".manifest.json":
        raise ValueError("invalid manifest locator or size")
    if digest(raw_manifest) != pointer["root"]:
        raise ValueError("wrong root")
    if raw_manifest != manifest(objects) or pointer["body"] not in objects:
        raise ValueError("leaf inventory differs")


def prepare_transport(profile, pointer, raw_manifest, objects, expected_root, recipient, *, output=None, thread=None):
    """Return the adapter's argv/stdin after verifying the exact assignment and frozen bytes."""
    if profile not in {"agy-print", "codex-exec", "codex-app"}:
        raise ValueError("unknown transport")
    if expected_root != pointer["root"]:
        raise ValueError("unexpected dispatch root")
    verify_delivery(pointer, raw_manifest, objects)
    body = objects[pointer["body"]]
    record = read_rendered("dispatch", body, validator("dispatch"))
    if record["recipient"] != recipient or record["task"] != pointer["task"]:
        raise ValueError("dispatch recipient or task mismatch")
    brief = objects[record["brief_path"]]
    if (digest(brief) != record["brief_sha256"]
            or read_rendered("brief", brief, validator("brief"))["task"] != record["task"]):
        raise ValueError("dispatch brief mismatch")
    if profile == "codex-app" and (not thread or str(UUID(thread)) != thread):
        raise ValueError("the registered App target must be a canonical UUID")
    if profile == "codex-exec" and (not output or Path(output).exists()):
        raise ValueError("a fresh output path is required")
    prompt = (body + render("pointer", pointer, validator("pointer"))).decode("utf-8")
    return bind(load(profile + ".template.json"), {
        "prompt": prompt, "schema": str(HERE / "handback.schema.json"), "thread": thread, "output": output,
    })


def bind(template, values):
    if isinstance(template, dict):
        if list(template) == ["$bind"]:
            return values[template["$bind"]]
        return {key: bind(value, values) for key, value in template.items()}
    if isinstance(template, list):
        return [bind(value, values) for value in template]
    return template


def validator(kind):
    if kind in {"manifest", "pointer", "handback"}:
        return Draft7Validator(load(kind + ".schema.json"))
    records = load("record.schema.json")
    handback = load("handback.schema.json")
    registry = Registry().with_resource(handback["$id"], Resource.from_contents(handback))
    if kind not in {variant["$ref"].split("/")[-1] for variant in records["oneOf"]}:
        raise ValueError("unknown record kind")
    return Draft7Validator({**records, "oneOf": [{"$ref": "#/definitions/" + kind}]}, registry=registry)


def read_archive(pointer_path, expected_root, directory):
    """Read and verify each bounded object from the registered archive."""
    directory = Path(directory).resolve(strict=True)

    def bounded(path, size):
        with path.open("rb") as stream:
            raw = stream.read(size + 1)
        if len(raw) > size:
            raise ValueError("oversized transfer object")
        return raw

    def read(name, size):
        check_path(name)
        path = (directory / name).resolve(strict=True)
        if not path.is_relative_to(directory) or not path.is_file():
            raise ValueError("object outside the archive")
        return bounded(path, size)

    pointer = json.loads(bounded(Path(pointer_path), 131072))
    validator("pointer").validate(pointer)
    if pointer["root"] != expected_root:
        raise ValueError("unexpected transfer root")
    raw = read(pointer["manifest"], 131072)
    if digest(raw) != expected_root:
        raise ValueError("unexpected manifest bytes")
    leaves = json.loads(raw)
    validator("manifest").validate(leaves)
    if sum(item["bytes"] for item in leaves) > 67108864:
        raise ValueError("transfer exceeds reader budget")
    objects = {item["path"]: read(item["path"], item["bytes"]) for item in leaves}
    verify_delivery(pointer, raw, objects)
    return pointer, raw, objects


def main(argv=None):
    parser = argparse.ArgumentParser(description="Verify a frozen assignment and emit the selected transport's argv/stdin as JSON.")
    parser.add_argument("profile", choices=("agy-print", "codex-exec", "codex-app"))
    parser.add_argument("--pointer", type=Path, required=True)
    parser.add_argument("--objects-root", type=Path, required=True)
    parser.add_argument("--expected-root", required=True)
    parser.add_argument("--recipient", required=True)
    parser.add_argument("--thread", help="registered App target UUID")
    parser.add_argument("--output", help="fresh Codex exec output file")
    args = parser.parse_args(argv)
    try:
        pointer, raw, objects = read_archive(args.pointer, args.expected_root, args.objects_root)
        invocation = prepare_transport(args.profile, pointer, raw, objects, args.expected_root, args.recipient,
                                       output=args.output, thread=args.thread)
        print(json.dumps(invocation, allow_nan=False))
        return 0
    except (ValueError, OSError, KeyError, ValidationError) as exc:
        print(f"transfer-v1: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
