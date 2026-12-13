"""Build and read v1 in-toto statements for the four CI shard exits.
PURPOSE: this artifact exists to build the versioned statement a trusted CI workflow will attest, bound to the exact head and tree with four named shard exits; status: real
INDEX: Build, serialize and validate head- and tree-bound CI receipt statements.
"""
import hashlib
import json
import re


STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
PREDICATE_TYPE = "https://github.com/matt82198/aesop/attestations/ci-receipt/v1"
SHARD_NAMES = tuple(f"py-shard-{index}" for index in range(4))
GIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def serialize_statement(statement):
    """Return sorted, compact UTF-8 JSON bytes."""
    return json.dumps(statement, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _subject_digest(head_sha, tree_hash):
    """Hash the UTF-8 JSON array [head_sha,tree_hash] with no whitespace."""
    return hashlib.sha256(serialize_statement([head_sha, tree_hash])).hexdigest()


def build_statement(repository, head_sha, tree_hash, shard_results):
    """Build a statement from an owner/repo, full Git IDs and (index, exit) pairs."""
    if not isinstance(repository, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repository, re.ASCII):
        raise ValueError("repository must be an owner/repo slug")
    for name, value in (("head_sha", head_sha), ("tree_hash", tree_hash)):
        if not isinstance(value, str) or not GIT_ID.fullmatch(value):
            raise ValueError(f"{name} must be a full lowercase hexadecimal Git object ID")

    exits = {}
    for index, code in shard_results:
        if type(index) is not int or index not in range(len(SHARD_NAMES)):
            raise ValueError("shard index must be an integer from 0 to 3")
        name = SHARD_NAMES[index]
        if name in exits:
            raise ValueError(f"duplicate shard: {name}")
        if type(code) is not int:
            raise ValueError(f"{name} exit code must be an integer")
        exits[name] = code
    missing = sorted(set(SHARD_NAMES) - exits.keys())
    if missing:
        raise ValueError(f"missing shards: {', '.join(missing)}")

    return {
        "_type": STATEMENT_TYPE,
        "subject": [{"name": repository, "digest": {"sha256": _subject_digest(head_sha, tree_hash)}}],
        "predicateType": PREDICATE_TYPE,
        "predicate": {
            "version": 1,
            "repository": repository,
            "head_sha": head_sha,
            "tree_hash": tree_hash,
            "shard_exits": exits,
        },
    }


def _unique_fields(pairs):
    fields = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError(f"duplicate JSON field: {name}")
        fields[name] = value
    return fields


def parse_statement(data):
    """Validate the v1 schema and recompute the subject from the recorded Git IDs."""
    statement = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
    try:
        predicate = statement["predicate"]
        exits = predicate["shard_exits"]
        if not isinstance(exits, dict) or exits.keys() != set(SHARD_NAMES):
            raise ValueError("expected four named shard exits")
        expected = build_statement(
            predicate["repository"], predicate["head_sha"], predicate["tree_hash"],
            ((index, exits[name]) for index, name in enumerate(SHARD_NAMES)),
        )
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid CI receipt predicate") from exc
    # Compare the JSON representation so booleans and floats cannot impersonate integers.
    if serialize_statement(statement) != serialize_statement(expected):
        raise ValueError("CI receipt does not match its v1 schema or subject digest")
    return expected
