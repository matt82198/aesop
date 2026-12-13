"""Tests for the CI receipt wire format.
PURPOSE: this artifact exists to build the versioned statement a trusted CI workflow will attest, bound to the exact head and tree with four named shard exits; status: real
"""
import json
import unittest

from tools.ci_receipt_statement import build_statement, parse_statement, serialize_statement


REPO = "owner/repo"
HEAD = "1" * 40
TREE = "2" * 40
RESULTS = [(0, 0), (1, 19), (2, -1), (3, 0)]


class ReceiptStatementTests(unittest.TestCase):
    def test_versioned_statement_and_named_exits(self):
        statement = build_statement(REPO, HEAD, TREE, RESULTS)
        self.assertEqual(statement["_type"], "https://in-toto.io/Statement/v1")
        self.assertEqual(statement["predicateType"], "https://github.com/matt82198/aesop/attestations/ci-receipt/v1")
        self.assertEqual(statement["subject"][0]["name"], REPO)
        self.assertEqual(statement["predicate"], {
            "version": 1, "repository": REPO, "head_sha": HEAD, "tree_hash": TREE,
            "shard_exits": {"py-shard-0": 0, "py-shard-1": 19, "py-shard-2": -1, "py-shard-3": 0},
        })

    def test_subject_digest_binds_both_git_ids(self):
        def digest(head, tree):
            return build_statement(REPO, head, tree, RESULTS)["subject"][0]["digest"]["sha256"]

        original = digest(HEAD, TREE)
        self.assertRegex(original, r"^[0-9a-f]{64}$")
        self.assertNotEqual(original, digest("3" * 40, TREE))
        self.assertNotEqual(original, digest(HEAD, "4" * 40))

    def test_invalid_shard_results(self):
        for results, message in [
            (RESULTS[1:], "missing"), (RESULTS + [(0, 7)], "duplicate"),
            (RESULTS + [(-1, 0)], "index"), (RESULTS + [(4, 0)], "index"),
            ([(False, 0)] + RESULTS[1:], "index"),
        ]:
            with self.subTest(results=results), self.assertRaisesRegex(ValueError, message):
                build_statement(REPO, HEAD, TREE, results)
        for code in (False, "0", 0.0, None):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, "integer"):
                build_statement(REPO, HEAD, TREE, [(0, code)] + RESULTS[1:])

    def test_canonical_round_trip(self):
        statement = build_statement(REPO, HEAD, TREE, RESULTS)
        wire = serialize_statement(statement)
        self.assertEqual(wire, json.dumps(statement, sort_keys=True, separators=(",", ":")).encode())
        self.assertEqual(wire, serialize_statement(build_statement(REPO, HEAD, TREE, reversed(RESULTS))))
        self.assertEqual(parse_statement(wire), statement)

    def test_reject_invalid_wire_data(self):
        wire = serialize_statement(build_statement(REPO, HEAD, TREE, RESULTS))
        for old, new in [
            (HEAD.encode(), b"5" * 40), (TREE.encode(), b"6" * 40),
            (b"Statement/v1", b"Statement/v2"), (b"ci-receipt/v1", b"other/v1"),
            (b'"version":1', b'"version":true'), (b'"version":1', b'"version":2'),
            (b'"py-shard-1":19,', b""), (b'"py-shard-1":19', b'"py-shard-1":false'),
            (b'"py-shard-1":19', b'"py-shard-1":0,"py-shard-1":19'),
            (b'"py-shard-3"', b'"py-shard-4"'),
        ]:
            with self.subTest(new=new), self.assertRaises(ValueError):
                parse_statement(wire.replace(old, new))
        for malformed in (b"{", b"[]", b"{}", b"null", b"\xff"):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                parse_statement(malformed)
