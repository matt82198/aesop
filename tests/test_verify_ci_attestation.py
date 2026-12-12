"""Offline CLI contract for the base-owned CI attestation verifier."""
import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools.ci_receipt_statement import build_statement, serialize_statement


ROOT = Path(__file__).resolve().parents[1]
POLICY = "tools/ci-receipt-policy.json"
REPO = "matt82198/aesop"
SIGNER = f"https://github.com/{REPO}/.github/workflows/attest-receipt.yml@refs/heads/main"
EXITS = {f"py-shard-{i}": 0 for i in range(4)}


class VerifyAttestationTests(unittest.TestCase):
    def setUp(self):
        from tools import verify_ci_attestation
        self.cli = verify_ci_attestation
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.bundle = self.repo / "bundle.json"
        self.root = self.repo / "trusted-root.json"
        self.root.write_bytes(b"fixture trust root")
        self.git("init", "-q")
        self.policy = json.loads((ROOT / POLICY).read_bytes())
        self.base = self.policy_commit(self.policy)
        self.tree = self.git("rev-parse", self.base + "^{tree}")
        self.head = self.git("commit-tree", self.tree, "-p", self.base, "-m", "tested")
        self.statement = build_statement(REPO, self.head, self.tree, enumerate([0] * 4))
        self.issue(self.statement)

    def git(self, *args, data=b""):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        for role in ("AUTHOR", "COMMITTER"):
            env[f"GIT_{role}_NAME"] = "Fixture"
            env[f"GIT_{role}_EMAIL"] = "fixture@example.test"
        return subprocess.run(["git", *args], cwd=self.repo, env=env, input=data,
                              check=True, capture_output=True).stdout.decode().strip()

    def policy_commit(self, policy):
        blob = self.git("hash-object", "-w", "--stdin", data=json.dumps(policy).encode())
        tools = self.git("mktree", data=f"100644 blob {blob}\tci-receipt-policy.json\n".encode())
        tree = self.git("mktree", data=f"040000 tree {tools}\ttools\n".encode())
        return self.git("commit-tree", tree, "-m", "policy")

    def issue(self, statement):
        payload = base64.b64encode(serialize_statement(statement)).decode()
        envelope = {"payloadType": "application/vnd.in-toto+json", "payload": payload,
                    "signatures": [{"sig": "Zml4dHVyZQ=="}]}
        self.issued = {"mediaType": "application/vnd.dev.sigstore.bundle.v0.3+json",
                       "dsseEnvelope": envelope, "verificationMaterial": {}}
        self.bundle.write_text(json.dumps(self.issued), encoding="utf-8")

    def invoke(self, *, head=None, base=None, ok=False, subject=None, reason=None):
        head, base = head or self.head, base or self.base
        args = ["--bundle", str(self.bundle), "--trusted-root", str(self.root),
                "--repo", str(self.repo), "--head-sha", head, "--base", base, "--json"]
        out, err = io.StringIO(), io.StringIO()
        real_run = subprocess.run

        def run(argv, **kwargs):
            if argv[0] != "cosign":
                return real_run(argv, **kwargs)
            # Model only the external verifier. Git, bundle parsing and CLI run for real.
            self.assertEqual(argv[1], "verify-blob-attestation")
            self.assertIn("--offline", argv)
            self.assertEqual(argv[argv.index("--certificate-oidc-issuer") + 1],
                             "https://token.actions.githubusercontent.com")
            self.assertEqual(Path(argv[argv.index("--trusted-root") + 1]).read_bytes(),
                             b"fixture trust root")
            artifact = Path(argv[-1]).read_bytes()
            bundle = json.loads(Path(argv[argv.index("--bundle") + 1]).read_bytes())
            authenticated = (argv[argv.index("--certificate-identity") + 1] == SIGNER
                             and bundle == self.issued and argv[argv.index("--type") + 1]
                             == self.statement["predicateType"] and hashlib.sha256(artifact).hexdigest()
                             == self.statement["subject"][0]["digest"]["sha256"])
            return subprocess.CompletedProcess(argv, 0 if authenticated else 1, b"", b"")

        with patch.object(subprocess, "run", run), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.cli.main(args)
        self.assertEqual(code, 0 if ok else 1)
        report = json.loads(out.getvalue())
        self.assertEqual(set(report), {"head_sha", "base", "subject_match", "shard_exits", "overall"})
        self.assertEqual((report["head_sha"], report["base"]), (head, base))
        self.assertIs(report["overall"], ok)
        if subject is not None:
            self.assertIs(report["subject_match"], subject)
        if ok:
            self.assertEqual(report["shard_exits"], EXITS)
        else:
            self.assertEqual(len(err.getvalue().strip().splitlines()), 1)
            if reason:
                self.assertIn(reason, err.getvalue())
        return report

    def test_break_and_restore_base_signer_pin(self):
        wrong = dict(self.policy, signer_ref="refs/heads/other")
        self.invoke(base=self.policy_commit(wrong), reason="signature")
        self.invoke(ok=True, subject=True)

    def test_different_commit_same_tree(self):
        self.invoke(head=self.base, subject=False)

    def test_changed_tree_in_valid_statement(self):
        self.issue(build_statement(REPO, self.head, "1" * 40, enumerate([0] * 4)))
        self.invoke(subject=False)

    def test_policy_schema(self):
        for policy in (dict(self.policy, unexpected=True),
                       {k: v for k, v in self.policy.items() if k != "repository"}):
            with self.subTest(policy=policy):
                self.invoke(base=self.policy_commit(policy), reason="policy")

    def test_nonzero_shard(self):
        self.issue(build_statement(REPO, self.head, self.tree, enumerate([0, 0, 9, 0])))
        report = self.invoke(subject=True, reason="shard")
        self.assertEqual(report["shard_exits"]["py-shard-2"], 9)

    def test_missing_and_noninteger_shard(self):
        exits = self.statement["predicate"]["shard_exits"]
        for invalid in ({}, dict(EXITS, **{"py-shard-2": False})):
            exits.clear()
            exits.update(invalid)
            self.issue(self.statement)
            self.invoke()

    def test_wrong_repository_or_predicate_type(self):
        for field in ("repository", "predicate_type"):
            with self.subTest(field=field):
                self.invoke(base=self.policy_commit(dict(self.policy, **{field: "other/value"})))

    def test_tampered_signature(self):
        bundle = json.loads(self.bundle.read_bytes())
        bundle["dsseEnvelope"]["signatures"][0]["sig"] = "AAAA"
        self.bundle.write_text(json.dumps(bundle), encoding="utf-8")
        self.invoke(reason="signature")

    def test_missing_bundle_or_unsigned_statement(self):
        self.bundle.unlink()
        self.invoke()
        self.bundle.write_bytes(serialize_statement(self.statement))
        self.invoke()

    def test_full_commit_ids_required(self):
        self.invoke(head=self.head[:10])
        self.invoke(base=self.tree)
        self.invoke(head="f" * 40)
