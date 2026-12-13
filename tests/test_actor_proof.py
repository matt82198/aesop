"""Offline actor-proof v1 examples, issued entirely with ephemeral test keys."""
import base64
import hashlib
from unittest import TestCase

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tools.actor_proof import verify_actor_proof
from tools.receipt_common import canonical_json


def public_bytes(key):
    return key.public_key().public_bytes(serialization.Encoding.Raw,
                                         serialization.PublicFormat.Raw)


def encode(raw):
    return base64.b64encode(raw).decode("ascii")


def sign(key, domain, claims):
    return encode(key.sign(domain + canonical_json(claims)))


class TestActorProof(TestCase):
    def setUp(self):
        self.root = Ed25519PrivateKey.generate()
        self.dispatch = Ed25519PrivateKey.generate()
        self.scope = dict(actor="worker", destination="inbox", dispatch_id="d-21",
                          record_kind="post")
        self.record = b'{"message":"hello"}\r\n'
        self.context = dict(**self.scope, record_id="p-7")
        self.grant = dict(**self.scope, version=1, public_key=encode(public_bytes(self.dispatch)))
        self.proof = dict(version=1, public_key=self.grant["public_key"],
                          grant_signature=sign(self.root, b"aesop.actor-grant\x00", self.grant),
                          record_signature=self.record_signature(self.context))

    def record_signature(self, context):
        claims = dict(**context, version=1, sha256=hashlib.sha256(self.record).hexdigest())
        return sign(self.dispatch, b"aesop.actor-record\x00", claims)

    def verify(self, **changes):
        args = dict(**self.context, record_bytes=self.record, proof=self.proof,
                    pinned_root=public_bytes(self.root))
        return verify_actor_proof(**(args | changes))

    def test_valid_only_for_issued_context(self):
        assert self.verify().status == "verified"
        for field in self.context:
            with self.subTest(field=field):
                assert self.verify(**{field: "other"}).status == "invalid"

    def test_grant_restricts_even_a_valid_dispatch_signature(self):
        for field in self.scope:
            with self.subTest(field=field):
                context = self.context | {field: "other"}
                proof = self.proof | {"record_signature": self.record_signature(context)}
                assert self.verify(proof=proof, **context).status == "invalid"
        other_key = Ed25519PrivateKey.generate()
        proof = self.proof | {"public_key": encode(public_bytes(other_key))}
        assert self.verify(proof=proof).status == "invalid"

    def test_exact_bytes_and_pinned_root(self):
        assert self.verify(record_bytes=self.record.replace(b"\r\n", b"\n")).status == "invalid"
        other_root = public_bytes(Ed25519PrivateKey.generate())
        assert self.verify(pinned_root=other_root).status == "invalid"

    def test_malformed_proof_has_invalid_reason(self):
        malformed = [{}, False, [], "", {"version": 1}]
        for field, value in (("version", True), ("version", 2), ("public_key", []),
                             ("record_signature", "?"), ("grant_signature", "")):
            malformed.append(self.proof | {field: value})
        for proof in malformed:
            with self.subTest(proof_type=type(proof).__name__):
                result = self.verify(proof=proof)
                assert result.status == "invalid"
                assert result.reason

    def test_no_proof_is_unsigned(self):
        assert self.verify(proof=None).status == "unsigned"
