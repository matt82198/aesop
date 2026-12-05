"""Offline transfer design examples. Run this file with Python 3.10+ and jsonschema 4.18+."""

import hashlib
import json
from pathlib import Path
from string import Formatter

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
        for name in fields["evidence"]:
            check_path(name)
    lines = [line.format_map(values) for line in layout["lines"]]
    if "repeat" in layout:
        repeat = layout["repeat"]
        lines.extend(repeat["line"].format(task=fields["task"], item=item)
                     for item in fields[repeat["field"]])
    if layout["detail"]:
        details = {key: fields[key] for key in layout["detail"]}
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
        if not isinstance(details, dict) or set(details) != set(layout["detail"]):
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


def bind(template, values):
    if isinstance(template, dict):
        if list(template) == ["$bind"]:
            return values[template["$bind"]]
        return {key: bind(value, values) for key, value in template.items()}
    if isinstance(template, list):
        return [bind(value, values) for value in template]
    return template


def rejects(action):
    try:
        action()
    except (ValidationError, ValueError, KeyError):
        return
    raise AssertionError("invalid fixture accepted")


def main():
    result_schema = load("handback.schema.json")
    records = load("record.schema.json")
    registry = Registry().with_resource(result_schema["$id"], Resource.from_contents(result_schema))
    for schema in (records, result_schema, load("manifest.schema.json"), load("pointer.schema.json")):
        Draft7Validator.check_schema(schema)

    def validator(kind):
        if kind == "pointer":
            return Draft7Validator(load("pointer.schema.json"))
        return Draft7Validator({**records, "oneOf": [{"$ref": "#/definitions/" + kind}]},
                               registry=registry)

    brief = render("brief", dict(task="T-71", goal="Explain the legacy failure",
                                instructions=["Read the fixture.\r\nKeep {task} literal."]),
                   validator("brief"))
    route = dict(task="T-71", purpose="Explain the legacy failure", purpose_status="real",
                 sender="owner", recipient="worker", reply_to="chat-71", worktree="lane-71",
                 branch="feature/example", base_sha="1" * 40, brief_path="briefs/T-71.md",
                 brief_sha256=digest(brief), report_path="reports/T-71.md")
    dispatch = dict(route, owned_paths=["driver/**"], constraints=["Offline only"],
                    acceptance=["Record the observed exit and evidence."])
    body = render("dispatch", dispatch, validator("dispatch"))
    objects = {route["brief_path"]: brief, "briefs/T-71-dispatch.md": body}
    raw = manifest(objects)
    pointer = dict(version=1, task=route["task"], manifest="briefs/" + digest(raw) + ".manifest.json",
                   root=digest(raw), body="briefs/T-71-dispatch.md")
    verify_delivery(pointer, raw, objects)
    assert raw == manifest(dict(reversed(list(objects.items()))))
    footer = render("pointer", pointer, validator("pointer"))
    prompt = (body + footer).decode("utf-8")
    def receive(prompt, target, expected_root):
        wire_lines = prompt.encode("utf-8").split(b"\n")
        packet_bytes = b"\n".join(wire_lines[:-6]) + b"\n"
        ref = read_rendered("pointer", b"\n".join(wire_lines[-6:]), validator("pointer"))
        verify_delivery(ref, raw, objects)
        received = read_rendered("dispatch", packet_bytes, validator("dispatch"))
        if (ref["root"] != expected_root or packet_bytes != objects[ref["body"]]
                or received["recipient"] != target or received["task"] != ref["task"]
                or digest(objects[received["brief_path"]]) != received["brief_sha256"]):
            raise ValueError("dispatch context mismatch")
        return received

    assert receive(prompt, "worker", pointer["root"]) == dispatch
    assert read_rendered("brief", brief, validator("brief"))["task"] == route["task"]
    rejects(lambda: receive(prompt, "wrong-worker", pointer["root"]))
    rejects(lambda: receive(prompt.replace("SENDER owner", "SENDER another"), "worker", pointer["root"]))
    rejects(lambda: receive(prompt, "worker", "0" * 64))
    for name in ("agy-print", "codex-exec", "codex-app"):
        adapter = bind(load(name + ".template.json"),
                       dict(prompt=prompt, schema="handback.schema.json", output="fresh.json",
                            thread="registered-example-thread"))
        assert (adapter["argv"] + [adapter["stdin"]]).count(prompt) == 1
    response = dict(route, sender="worker", recipient="owner", dispatch_root=pointer["root"],
                    status="PARTIAL", head_sha="2" * 40,
                    ls_remote="2" * 40 + "\trefs/heads/feature/example",
                    discovery_cost="2 local commands, 11 seconds", failure_class="missing-fixture",
                    gh_requests=["Which checks ran?"], summary='Missing "old" fixture.\nObserved \u03bb.',
                    evidence=[], next_action="Owner supplies legacy fixture")
    report = render("handback", response, validator("handback"))
    assert read_rendered("handback", report, validator("handback")) == response
    rejects(lambda: read_rendered("handback", report + b"unframed text\n", validator("handback")))
    assert report.startswith(b"PARTIAL\nTASK T-71\n")
    assert b"GH-REQUEST T-71 Which checks ran?\n" in report
    assert json.loads(report.splitlines()[-1][8:])["summary"] == response["summary"]
    report_root = digest(manifest({route["report_path"]: report}))
    receipt = dict(task=route["task"], root=report_root, body_sha256=digest(report),
                   actor="owner", stage="consumed", native_id="example-ack", writer_row="example-index:8")
    render("receipt", receipt, validator("receipt"))
    render("note", dict(route, kind="question", text="Which baseline?", subject_root=report_root),
           validator("note"))

    def consume(ack):
        validator("receipt").validate(ack)
        if (ack["stage"], ack["root"], ack["body_sha256"], ack["actor"], ack["task"]) != (
                "consumed", report_root, digest(report), "owner", route["task"]):
            raise ValueError("reader acknowledgement mismatch")

    consume(receipt)
    rejects(lambda: consume(dict(receipt, stage="delivered")))
    rejects(lambda: consume(dict(receipt, body_sha256="0" * 64)))
    rejects(lambda: consume(dict(receipt, actor="other")))
    rejects(lambda: consume(dict(receipt, root=pointer["root"])))
    rejects(lambda: verify_delivery(dict(pointer, root=pointer["root"][:8]), raw, objects))
    rejects(lambda: verify_delivery(pointer, raw, {**objects, route["brief_path"]: brief[:-1]}))
    rejects(lambda: verify_delivery(pointer, raw, {pointer["body"]: body}))
    rejects(lambda: verify_delivery(pointer, raw + b"\n", objects))
    rejects(lambda: manifest({"A": b"", "a": b""}))
    rejects(lambda: manifest({"../brief": b""}))
    rejects(lambda: render("dispatch", dict(dispatch, purpose="OK\nSENDER imposter"), validator("dispatch")))
    rejects(lambda: render("handback", dict(response, next_action=None), validator("handback")))
    rejects(lambda: render("handback", dict(response, ls_remote="unverified"), validator("handback")))
    rejects(lambda: render("dispatch", dict(dispatch, misc="prose"), validator("dispatch")))
    print("Dispatch, handback, note, receipt, pointer and 3 adapters passed; 18 rejection cases passed.")
    print("Example dispatch manifest SHA-256:", pointer["root"])


if __name__ == "__main__":
    main()
