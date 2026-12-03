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


def check(page_name, base):
    root = REPO / page_name
    folder = root.with_name(root.stem.lower() + ".d")
    manifest = json.loads((folder / "MANIFEST.json").read_bytes())
    if manifest["original_path"] != page_name:
        raise ValueError("manifest names a different page")
    revision = trusted_baseline(base)
    original = subprocess.check_output(
        ["git", "show", f"{revision}:{page_name}"], cwd=REPO
    )
    original_lines = original.splitlines(keepends=True)
    expected = manifest["original_sha256"]
    if digest(original) != expected:
        raise ValueError(
            f"split is stale against the baseline {revision}:{page_name}: manifest "
            f"(base_commit {manifest['base_commit']}) SHA-256 differs from the baseline "
            "blob; regenerate the split from the baseline"
        )

    rebuilt = bytearray()
    next_line = 1
    leaves = set()
    largest = 0
    for entry in manifest["leaves"]:
        leaf = (folder / entry["file"]).resolve()
        if leaf.parent != folder or leaf in leaves:
            raise ValueError(f"invalid or repeated leaf: {leaf}")
        start, end = entry["original_lines"]
        if start != next_line or not start <= end <= len(original_lines):
            raise ValueError(f"invalid original range {start}..{end}: {leaf}")
        data = leaf.read_bytes()
        if len(data) > 16384 or data != b"".join(original_lines[start - 1:end]):
            raise ValueError(f"oversize or changed original lines: {leaf}")
        leaves.add(leaf)
        rebuilt.extend(data)
        largest = max(largest, len(data))
        next_line = end + 1
    if not leaves or digest(rebuilt) != expected:
        raise ValueError("rebuilt SHA-256 differs from original")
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
    for position, source in zip(positions, source_lines):
        if not (1 <= position <= len(page_lines) and 1 <= source <= len(original_lines)):
            raise ValueError("duplicate line number is out of bounds")
        if page_lines[position - 1] != original_lines[source - 1]:
            raise ValueError(f"root line {position} differs from original line {source}")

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
    print(f"PASS {page_name}: {len(rebuilt)} B, {len(original_lines)} original lines, "
          f"sha256={expected}, {len(page)} B root, {len(targets)} pointers, "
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
