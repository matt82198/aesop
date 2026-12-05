"""Offline conformance examples for the Aesop transfer contract."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from jsonschema import Draft7Validator, ValidationError
from transfer_v1 import digest, load, manifest, prepare_transport, read_rendered, render, validator, verify_delivery


def rejects(action):
    try:
        action()
    except (ValidationError, ValueError, KeyError):
        return
    raise AssertionError("invalid fixture accepted")


def main():
    result_schema = load("handback.schema.json")
    records = load("record.schema.json")
    for schema in (records, result_schema, load("manifest.schema.json"), load("pointer.schema.json")):
        Draft7Validator.check_schema(schema)

    agy = Draft7Validator(load("agy-answer.schema.json"))
    agy.check_schema(agy.schema)
    agy.validate({"result": "done"})
    rejects(lambda: agy.validate({"status": "failed", "text": "diagnostic"}))
    rejects(lambda: agy.validate({"result": " "}))
    pool = Draft7Validator(load("pool-result.schema.json"))
    pool.check_schema(pool.schema)
    refused = dict(ok=False, status="refused", target="agy", cooldown_ms=0, job_id=None,
                   input_ptr=None, output_ptr=None, error="empty prompt")
    pool.validate(refused)
    rejects(lambda: pool.validate(dict(refused, ok=True)))
    rejects(lambda: pool.validate(dict(refused, request_id="stale")))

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
        adapter = prepare_transport(name, pointer, raw, objects, pointer["root"], "worker",
                                    output="fresh.json", thread="91cbe310-cc41-49f4-a44f-fac442ca520c")
        assert (adapter["argv"] + [adapter["stdin"]]).count(prompt) == 1
    with TemporaryDirectory() as staging:
        archive = Path(staging)
        for name, data in {**objects, pointer["manifest"]: raw}.items():
            path = archive / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(data)
        pointer_file = archive / "dispatch-pointer.json"
        pointer_file.write_text(json.dumps(pointer), encoding="utf-8")
        common = ["--pointer", str(pointer_file), "--objects-root", staging, "--expected-root", pointer["root"],
                  "--recipient", "worker", "--output", str(archive / "final.json"),
                  "--thread", "91cbe310-cc41-49f4-a44f-fac442ca520c"]
        cli = [sys.executable, str(Path(__file__).with_name("transfer_v1.py"))]
        for profile in ("codex-app", "codex-exec", "agy-print"):
            spec = json.loads(subprocess.check_output([*cli, profile, *common]))
            assert (spec["argv"] + [spec["stdin"]]).count(prompt) == 1
        (archive / pointer["body"]).write_bytes(body + b"changed")
        attempt = subprocess.run([*cli, "agy-print", *common], capture_output=True)
        assert attempt.returncode == 1 and not attempt.stdout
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
    rejects(lambda: prepare_transport("codex-app", pointer, raw, objects, pointer["root"], "worker", thread="other"))
    rejects(lambda: render("dispatch", dict(dispatch, inline_brief="changed"), validator("dispatch")))
    finding = dict(id="F1", summary="Missing fixture", disposition="open", files=["tests/fixture"], evidence=["log.txt"])
    typed = dict(response, findings=[finding], evidence=["log.txt"], discoveries=["Fixture moved"])
    assert read_rendered("handback", render("handback", typed, validator("handback")), validator("handback")) == typed
    rejects(lambda: render("handback", dict(typed, findings=[finding, finding]), validator("handback")))
    rejects(lambda: render("handback", dict(typed, findings=[dict(finding, evidence=["unknown"])]), validator("handback")))
    print("Dispatch, handback, note, receipt, pointer and 3 adapters passed; 23 rejection cases passed.")
    print("Example dispatch manifest SHA-256:", pointer["root"])


if __name__ == "__main__":
    main()
