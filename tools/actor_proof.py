"""Verify a detached v1 actor proof over exact persisted bytes.
INDEX: Classify a persisted record as verified, unsigned or invalid against a detached actor proof.

The proof is a JSON object with version (integer 1), public_key (the dispatch
key), grant_signature and record_signature. Binary fields use padded base64.
Both Ed25519 signatures cover a domain prefix ending in NUL followed by
receipt_common.canonical_json of the claims. Scope and native record ID come
from the caller's record context. The trust root is a separate raw public key.
"""
import base64
import hashlib
from typing import Literal, NamedTuple

from tools.receipt_common import canonical_json


class Verification(NamedTuple):
    status: Literal["verified", "unsigned", "invalid"]
    reason: str = ""


def _decode_field(proof, field, size):
    value = proof[field]
    if type(value) is not str or len(value) != 4 * ((size + 2) // 3):
        raise ValueError(f"invalid {field}")
    raw = base64.b64decode(value, validate=True)
    if len(raw) != size or base64.b64encode(raw).decode("ascii") != value:
        raise ValueError(f"invalid {field}")
    return raw


def verify_actor_proof(record_bytes: bytes, *, record_kind: str, destination: str,
                       dispatch_id: str, actor: str, record_id: str,
                       pinned_root: bytes, proof: object = None) -> Verification:
    """Check a root-issued grant for one scope, then the dispatch's record signature."""
    if proof is None:
        return Verification("unsigned", "no actor proof supplied")
    fields = {"version", "public_key", "grant_signature", "record_signature"}
    if type(proof) is not dict or proof.keys() != fields:
        return Verification("invalid", "malformed actor proof")
    if type(proof["version"]) is not int or proof["version"] != 1:
        return Verification("invalid", "unsupported actor proof version")
    if type(pinned_root) is not bytes or len(pinned_root) != 32:
        return Verification("invalid", "expected a raw Ed25519 public root")
    if type(record_bytes) is not bytes:
        return Verification("invalid", "expected persisted record bytes")

    scope = dict(record_kind=record_kind, destination=destination, dispatch_id=dispatch_id,
                 actor=actor)
    for value in (*scope.values(), record_id):
        if type(value) is not str or not value:
            return Verification("invalid", "record context requires nonempty text")
        # Unpaired surrogates and explicit surrogate pairs are not scalar text.
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return Verification("invalid", "invalid Unicode in record context")

    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        return Verification("invalid", "Ed25519 verification unavailable")
    try:
        dispatch_key = _decode_field(proof, "public_key", 32)
        grant_signature = _decode_field(proof, "grant_signature", 64)
        record_signature = _decode_field(proof, "record_signature", 64)
        grant = dict(**scope, version=1, public_key=proof["public_key"])
        root = Ed25519PublicKey.from_public_bytes(pinned_root)
        root.verify(grant_signature, b"aesop.actor-grant\x00" + canonical_json(grant))

        record = dict(**scope, version=1, record_id=record_id,
                      sha256=hashlib.sha256(record_bytes).hexdigest())
        dispatch = Ed25519PublicKey.from_public_bytes(dispatch_key)
        dispatch.verify(record_signature, b"aesop.actor-record\x00" + canonical_json(record))
    except InvalidSignature:
        return Verification("invalid", "signature mismatch")
    except ValueError as exc:
        return Verification("invalid", str(exc))
    except UnsupportedAlgorithm:
        return Verification("invalid", "Ed25519 verification unavailable")
    return Verification("verified")
