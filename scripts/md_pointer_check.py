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

    # Pass 1: the leaves must be contiguous, unique, inside the folder and small; their
    # concatenation is the candidate original.
    next_line = 1
    leaves = set()
    entries = []
    for entry in manifest["leaves"]:
        leaf = (folder / entry["file"]).resolve()
        if leaf.parent != folder or leaf in leaves:
            raise ValueError(f"invalid or repeated leaf: {leaf}")
        start, end = entry["original_lines"]
        if start != next_line or start > end:
            raise ValueError(f"invalid original range {start}..{end}: {leaf}")
        data = leaf.read_bytes()
        if len(data) > 16384:
            raise ValueError(f"oversize or changed original lines: {leaf}")
        leaves.add(leaf)
        entries.append((leaf, start, end, data))
        next_line = end + 1
    rebuilt = b"".join(data for _, _, _, data in entries)

    # Pass 2: decide the original's provenance from the trusted baseline, never from the
    # head manifest alone.
    if base_manifest is None:
        # The split is being introduced: the baseline blob is the original.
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
    else:
        # The split is established: the baseline manifest fixes the original. The head
        # manifest must name the same page and digest. This gate has no re-split path, so
        # any change to original_sha256 or original_path fails outright.
        for key in ("original_path", "original_sha256"):
            if manifest[key] != base_manifest[key]:
                raise ValueError(
                    f"{key} differs from the baseline manifest at {revision}: an established "
                    f"split's {key} is fixed at the baseline, and this gate has no re-split "
                    f"path; {key} must equal the baseline value"
                )
        expected = base_manifest["original_sha256"]
        original = rebuilt

    if not leaves or digest(rebuilt) != expected:
        raise ValueError("rebuilt SHA-256 differs from original")
    original_lines = original.splitlines(keepends=True)
    largest = 0
    for leaf, start, end, data in entries:
        if end > len(original_lines) or data != b"".join(original_lines[start - 1:end]):
            raise ValueError(f"oversize or changed original lines: {leaf}")
        largest = max(largest, len(data))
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
