"""Verify a CI receipt offline using a local Sigstore trust root and Cosign.
PURPOSE: authenticate the protected CI signer and check all shard exits for the exact tested Git head; status: real
INDEX: Verify a CI attestation against base-owned policy and local Git objects.
"""
import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

if __package__:
    from . import ci_receipt_statement as receipt
else:
    import ci_receipt_statement as receipt


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    run = subprocess.run(["git", "--no-replace-objects", "-C", repo, *args], env=env,
                         capture_output=True, timeout=15)
    if run.returncode:
        raise ValueError("cannot read requested object from local Git repository")
    return run.stdout


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field")
    return obj


def load_statement(bundle):
    obj = json.loads(bundle.decode("utf-8"), object_pairs_hook=unique_fields)
    # Both consumers must interpret exactly the same envelope and payload.
    if not isinstance(obj, dict) or set(obj) != {"mediaType", "verificationMaterial", "dsseEnvelope"}:
        raise ValueError("expected a Sigstore DSSE bundle")
    envelope = obj["dsseEnvelope"]
    if (not isinstance(envelope, dict) or set(envelope) != {"payloadType", "payload", "signatures"}
            or envelope["payloadType"] != "application/vnd.in-toto+json"
            or not envelope["signatures"]):
        raise ValueError("expected a signed in-toto envelope")
    return receipt.parse_statement(base64.b64decode(envelope["payload"], validate=True))


def verify_signature(bundle, artifact, policy, root):
    identity = (f"https://github.com/{policy['repository']}/{policy['signer_workflow']}"
                f"@{policy['signer_ref']}")
    with tempfile.TemporaryDirectory() as tmp:
        # Verify the same bytes we parsed, even if the input file is replaced.
        snapshot = Path(tmp) / "bundle.json"
        snapshot.write_bytes(bundle)
        blob = Path(tmp) / "subject"
        blob.write_bytes(artifact)
        result = subprocess.run([
            "cosign", "verify-blob-attestation", "--offline", "--new-bundle-format",
            "--trusted-root", root.resolve(strict=True), "--bundle", snapshot,
            "--certificate-oidc-issuer", "https://token.actions.githubusercontent.com",
            "--certificate-identity", identity, "--type", policy["predicate_type"], blob,
        ], cwd=tmp, capture_output=True, timeout=30)
        if result.returncode:
            raise ValueError("bundle signature or protected signer verification failed")


def verify(args, report):
    for name, oid in (("base", args.base), ("head", args.head_sha)):
        if (not receipt.GIT_ID.fullmatch(oid)
                or git(args.repo, "rev-parse", "--verify", oid + "^{commit}").strip() != oid.encode("ascii")):
            raise ValueError(f"{name} must be a full local commit ID")
    raw = git(args.repo, "cat-file", "blob", args.base + ":tools/ci-receipt-policy.json")
    policy = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    if (not isinstance(policy, dict)
            or set(policy) != {"repository", "signer_workflow", "signer_ref", "predicate_type"}
            or not all(isinstance(v, str) and v.strip() for v in policy.values())):
        raise ValueError("invalid base CI receipt policy")
    bundle = args.bundle.read_bytes()
    statement = load_statement(bundle)
    pred = statement["predicate"]
    if pred["repository"] != policy["repository"] or statement["predicateType"] != policy["predicate_type"]:
        raise ValueError("repository or predicate type differs from base policy")
    tree = git(args.repo, "rev-parse", "--verify", args.head_sha + "^{tree}").decode("ascii").strip()
    exits = pred["shard_exits"]
    expected = receipt.build_statement(policy["repository"], args.head_sha, tree,
                                       enumerate(exits[name] for name in receipt.SHARD_NAMES))
    if pred["head_sha"] != args.head_sha or expected["subject"] != statement["subject"]:
        raise ValueError("subject differs from the requested Git head and tree")
    report["subject_match"] = True
    verify_signature(bundle, receipt.serialize_statement([args.head_sha, tree]), policy, args.trusted_root)
    report["shard_exits"] = exits
    if any(exits.values()):
        raise ValueError("one or more shard exits are nonzero")
    report["overall"] = True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="local Git repository")
    parser.add_argument("--head-sha", required=True, help="full tested commit ID")
    parser.add_argument("--base", required=True, help="full trusted base commit ID supplying policy")
    parser.add_argument("--bundle", required=True, type=Path, help="issuer's Sigstore JSON bundle")
    parser.add_argument("--trusted-root", required=True, type=Path, help="trusted local Sigstore root JSON")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = dict(head_sha=args.head_sha, base=args.base, subject_match=False, shard_exits=None, overall=False)
    try:
        verify(args, report)
    except (ValueError, TypeError, OSError, subprocess.TimeoutExpired, RecursionError) as exc:
        print(" ".join(str(exc).splitlines()), file=sys.stderr)
    if args.json:
        print(json.dumps(report, sort_keys=True))
    elif report["overall"]:
        print(f"verified {args.head_sha} with four zero shard exits")
    return 0 if report["overall"] else 1


if __name__ == "__main__":
    sys.exit(main())
