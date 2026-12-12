"""Read native CLI output using the contracts shipped with Aesop."""
import json
import re
from pathlib import Path

_TEMPLATES = Path(__file__).resolve().parents[1] / "templates/transfer-v1"
_AGY_SCHEMA = _TEMPLATES / "agy-answer.schema.json"


def codex_answer(path):
    target = Path(path)
    if target.is_symlink() or not target.is_file():
        raise ValueError("missing final answer file")
    text = target.read_bytes().decode("utf-8")
    if not text.strip():
        raise ValueError("empty final answer file")
    return text


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate agy JSON field")
    return fields


def _invalid_number(value):
    raise ValueError("invalid agy JSON number")


def _record(raw):
    return json.loads(raw, object_pairs_hook=_unique_fields, parse_constant=_invalid_number)


def agy_json(raw):
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    return agy_answer(_record(text))


def agy_answer(payload) -> str:
    """Validate the JSON channel and extract one unambiguous answer."""
    schema = json.loads(_AGY_SCHEMA.read_bytes())
    if not isinstance(payload, dict):
        raise ValueError("expected an agy answer object")
    error = payload.get("error")
    if payload.get("is_error", False) is not False or (error is not None and error is not False and error != ""):
        raise ValueError("agy returned an error envelope")
    for field in ("subtype", "status"):
        if payload.get(field) in schema["properties"][field]["not"]["enum"]:
            raise ValueError("agy returned a failure status")
    answers = []
    for variant in schema["anyOf"]:
        field = variant["required"][0]
        if field in payload:
            answer = payload[field]
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("invalid agy answer field")
            answers.append(answer)
    if len(set(answers)) != 1:
        raise ValueError("missing or conflicting agy answers")
    answers[0].encode("utf-8")  # Reject unpaired JSON surrogate escapes.
    return answers[0]


def agy_stream(stdout):
    """Validate NDJSON framing and its terminal answer before archiving the stream."""
    final = None
    for line in stdout.split("\n"):
        if not line.strip():
            continue
        record = _record(line)
        if not isinstance(record, dict):
            raise ValueError("invalid agy stream record")
        if final is not None:
            raise ValueError("records after terminal agy answer")
        if record.get("type") in ("result", "error") or "type" not in record:
            if record.get("type") == "error":
                raise ValueError("agy stream error")
            final = agy_answer(record)
    if final is None:
        raise ValueError("missing terminal agy answer")
    return stdout


def app_receipt(stdout, stderr, thread):
    rules = json.loads((_TEMPLATES / "native-return.template.json").read_bytes())
    sent = [line for line in stdout.splitlines() if line.startswith("SENT ")]
    confirmed = [line for source in (stdout, stderr) for line in source.splitlines()
                 if line.startswith("Queued message ")]
    token = re.fullmatch(rules["app"], sent[0]) if len(sent) == 1 else None
    if not token or not confirmed:
        raise ValueError("missing App queue confirmation")
    for line in confirmed:
        row = re.fullmatch(rules["queue"], line)
        if not row or row.groups() != (token[1], thread):
            raise ValueError("App confirmation differs from requested thread or message")
    return confirmed[0] + "\n" + sent[0] + "\n"
