"""Verify lossless pointer-page splits against the original Git blobs."""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
BATCH = ("examples/first-wave-baseline/README.md",)
POINTER = re.compile(
    r"- (.+?) -> ([^|]+?) \| (\d+) B \| (\d+) lines \| ([a-f0-9]{8}) \| (\S.*)"
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def trusted_baseline(base):
    """Return the Git revision the split must reproduce.

    An explicit --base wins. Otherwise the baseline is the merge-base of HEAD and
    origin/main. The manifest's base_commit is never used as the baseline: the split
    controls that field, so trusting it would let a split vouch for itself. If
    origin/main does not resolve, fail closed.
    """
    if base:
        return base
    try:
        return subprocess.check_output(
            ["git", "merge-base", "HEAD", "origin/main"],
            cwd=REPO,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
        ).strip()
    except subprocess.CalledProcessError as exc:
        raise ValueError(
            "no trusted baseline: origin/main does not resolve to a merge-base with HEAD "
            "and no --base was given (fetch origin/main or pass --base); refusing to "
            "fall back to the manifest revision"
        ) from exc


def read_baseline_manifest(revision, folder):
    """Return the manifest committed at the trusted baseline, or None if there is no split there.

    The baseline manifest is the provenance of an established split: once the split is on
    the baseline, the baseline page is the pointer page, not the original, so the original
    can only be vouched for by the manifest the baseline already carries.
    """
    rel = folder.relative_to(REPO).as_posix() + "/MANIFEST.json"
    probe = subprocess.run(
        ["git", "cat-file", "-e", f"{revision}:{rel}"], cwd=REPO, capture_output=True
    )
    if probe.returncode != 0:
        return None
    return json.loads(subprocess.check_output(["git", "show", f"{revision}:{rel}"], cwd=REPO))


def check(page_name, base):
    root = REPO / page_name
    folder = root.with_name(root.stem.lower() + ".d")
    revision = trusted_baseline(base)
    base_manifest = read_baseline_manifest(revision, folder)
    head_manifest = folder / "MANIFEST.json"
    if not head_manifest.exists():
        if base_manifest is None:
            print(f"PASS {page_name}: no split on baseline {revision} and none at head; "
                  "nothing to check")
            return
        raise ValueError(
            f"established split deleted or renamed at head: baseline {revision} has "
            f"{folder.relative_to(REPO).as_posix()}/MANIFEST.json and head does not; "
            "restore the manifest (a split is removed only after the baseline no longer has it)"
        )
    manifest = json.loads(head_manifest.read_bytes())
    if manifest["original_path"] != page_name:
        raise ValueError("manifest names a different page")
    if base_manifest is not None and manifest["original_path"] != base_manifest["original_path"]:
        raise ValueError(
            f"original_path differs from the baseline manifest at {revision}: an established "
            "split's original_path is fixed at the baseline"
        )

    # Pass 1: the leaves must be unique, inside the folder and small. Introduction also
    # requires the original ranges to be contiguous; their concatenation is the candidate
    # original and must rebuild to the baseline digest.
    base_ranges = {}
    if base_manifest is not None:
        base_ranges = {entry["file"]: entry["original_lines"] for entry in base_manifest["leaves"]}
    next_line = 1
    leaves = set()
    entries = []
    for entry in manifest["leaves"]:
        leaf = (folder / entry["file"]).resolve()
        if leaf.parent != folder or leaf in leaves:
            raise ValueError(f"invalid or repeated leaf: {leaf}")
        data = leaf.read_bytes()
        if len(data) > 16384:
            raise ValueError(f"oversize or changed original lines: {leaf}")
        if base_manifest is None:
            start, end = entry["original_lines"]
            if start != next_line or start > end:
                raise ValueError(f"invalid original range {start}..{end}: {leaf}")
            next_line = end + 1
        else:
            # Established split. The leaves are the source of truth: each leaf must carry the
            # sha256 of its current bytes, and original_lines is provenance frozen at the
            # baseline (null for a leaf the baseline never had).
            if entry["file"] in base_ranges:
                expected_range = base_ranges[entry["file"]]
            else:
                expected_range = None
            if entry.get("original_lines") != expected_range:
                raise ValueError(
                    f"original_lines differ from the baseline manifest at {revision} for "
                    f"{entry['file']}: an established split's provenance is fixed at the "
                    "baseline; a new leaf must have null original_lines"
                )
            if entry.get("sha256") is None:
                raise ValueError(
                    f"leaf {entry['file']} has no sha256 in manifest; an established split "
                    "records each leaf's sha256"
                )
            if entry["sha256"] != digest(data):
                raise ValueError(
                    f"leaf {entry['file']} sha256 in manifest differs from the leaf bytes; "
                    "when editing a leaf, update its manifest entry and its pointer row together"
                )
        leaves.add(leaf)
        entries.append((leaf, entry, data))
    if not leaves:
        raise ValueError("manifest lists no leaves")
    rebuilt = b"".join(data for _, _, data in entries)
    largest = max(len(data) for _, _, data in entries)

    # Pass 2: the introduction proof. The baseline blob is the original, and the leaves must
    # rebuild to its digest and cover it line for line. This runs once, when the split is
    # introduced. An established split has no such check: its original is not reconstructed.
    if base_manifest is None:
        original = subprocess.check_output(
            ["git", "show", f"{revision}:{page_name}"], cwd=REPO
        )
        expected = manifest["original_sha256"]
        if digest(original) != expected:
            raise ValueError(
                f"split is stale against the baseline {revision}:{page_name}: manifest "
                f"(base_commit {manifest['base_commit']}) SHA-256 differs from the baseline "
                "blob; regenerate the split from the baseline"
            )
        if digest(rebuilt) != expected:
            raise ValueError("rebuilt SHA-256 differs from original")
        original_lines = original.splitlines(keepends=True)
        for leaf, entry, data in entries:
            start, end = entry["original_lines"]
            if end > len(original_lines) or data != b"".join(original_lines[start - 1:end]):
                raise ValueError(f"oversize or changed original lines: {leaf}")
    if leaves != {p.resolve() for p in folder.rglob("*.md")}:
        raise ValueError("leaf inventory differs from manifest")

    page = root.read_bytes()
    if len(page) > 4096:
        raise ValueError(f"root is {len(page)} bytes")
    duplicates = manifest["root_duplicates"]
    positions = [pair["root_line"] for pair in duplicates]
    source_lines = [pair["original_line"] for pair in duplicates]
    if positions != sorted(set(positions)) or source_lines != sorted(set(source_lines)):
        raise ValueError("duplicate-line mapping is repeated or out of order")
    page_lines = page.splitlines(keepends=True)
    if base_manifest is None:
        for position, source in zip(positions, source_lines):
            if not (1 <= position <= len(page_lines) and 1 <= source <= len(original_lines)):
                raise ValueError("duplicate line number is out of bounds")
            if page_lines[position - 1] != original_lines[source - 1]:
                raise ValueError(f"root line {position} differs from original line {source}")
    else:
        # No original exists at head to compare root lines against, so the mapping is
        # provenance frozen at the baseline and only bounds are checked against the root.
        if duplicates != base_manifest["root_duplicates"]:
            raise ValueError(
                f"root_duplicates differ from the baseline manifest at {revision}: an "
                "established split's duplicate-line mapping is fixed at the baseline"
            )
        for position in positions:
            if not 1 <= position <= len(page_lines):
                raise ValueError("duplicate line number is out of bounds")

    targets = set()
    for number, line in enumerate(page_lines, start=1):
        if number in positions or not line.strip():
            continue
        match = POINTER.fullmatch(line.decode("utf-8").rstrip("\r\n"))
        if not match:
            raise ValueError(f"invalid pointer on line {number}")
        _, path, size, lines, sha, _ = match.groups()
        target = (root.parent / path).resolve()
        if REPO not in target.parents or target == root or target in targets:
            raise ValueError(f"invalid or repeated target on line {number}")
        data = target.read_bytes()
        if (len(data), len(data.splitlines()), digest(data)[:8]) != (int(size), int(lines), sha):
            raise ValueError(f"pointer metadata differs on line {number}: {path}")
        targets.add(target)
    references = {(root.parent / name).resolve() for name in manifest["references"]}
    if targets != leaves | references or len(targets) > 30:
        raise ValueError("unreachable or unexpected target, or root exceeds 30 pointers")
    if base_manifest is None:
        print(f"PASS {page_name}: {len(rebuilt)} B, {len(original_lines)} original lines, "
              f"sha256={expected}, {len(page)} B root, {len(targets)} pointers, "
              f"{len(leaves)} leaves, largest {largest} B")
    else:
        print(f"PASS {page_name}: established split (baseline {revision}), "
              f"{len(rebuilt)} B of leaves, {len(page)} B root, {len(targets)} pointers, "
              f"{len(leaves)} leaves, largest {largest} B")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base",
        help="verify against this Git revision (default: merge-base of HEAD and origin/main)",
    )
    args = parser.parse_args()
    for page in BATCH:
        try:
            check(page, args.base)
        except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
            print(f"FAIL {page}: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
