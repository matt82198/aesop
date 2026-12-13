#!/usr/bin/env python3
"""Context pack builder for the OrchestratorDriver seam.

Enforces cardinal rule 4 in code: the orchestrator reads ONLY control files
from the file brain, never arbitrary paths. build_context_pack() constructs
size-bounded snapshots from allowlisted sources with a manifest
of what was included/truncated.

Context sources are logical names, NOT paths:
  'state' -> STATE.md (from repo/conductor root)
  'buildlog_tail' -> last N lines of BUILDLOG.md
  'tracker_open' -> subset of open items from state/tracker.json
  'brief:<explicit-path>' -> explicitly passed file under repo/conductor allowlist

Attempts to read arbitrary paths raise ContextPackViolation (the code-level
enforcement of cardinal rule 4).

The default main-content cap is 32KB. Log excerpts carry verified recovery pointers.

stdlib-only, ASCII-only, Windows + Linux safe.
"""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

if __package__:
    from . import context_evidence as logs
else:
    import context_evidence as logs


class ContextPackViolation(Exception):
    """Raised when a context pack request violates the allowlist."""


@dataclass
class ContextPack:
    """Snapshot of orchestrator-readable control files, size-bounded.

    Attributes:
        decision_type: Decision class name (e.g., 'rank_backlog', 'adjudicate_findings').
        sources_requested: Logical names passed to build_context_pack().
        content: Dict mapping source -> (text content | error message).
        evidence: Dict mapping evidence_name -> text (code excerpts, repro output, etc.).
        manifest: List of {source, included, truncated, truncation_reason, size_bytes}.
        evidence_manifest: List of {name, included, truncated, truncation_reason, size_bytes}.
        total_size_bytes: Sum of all content sizes.
        total_size_cap: The size limit enforced (default ~32KB).
        evidence_size_bytes: Sum of all evidence sizes.
        evidence_size_cap: Separate size limit for evidence (default ~4KB).
    """

    decision_type: str
    sources_requested: Tuple[str, ...] = field(default_factory=tuple)
    content: Dict[str, str] = field(default_factory=dict)
    evidence: Dict[str, str] = field(default_factory=dict)
    manifest: List[Dict] = field(default_factory=list)
    evidence_manifest: List[Dict] = field(default_factory=list)
    total_size_bytes: int = 0
    total_size_cap: int = 32768  # ~32KB default
    evidence_size_bytes: int = 0
    evidence_size_cap: int = 4096  # ~4KB default for evidence


def _is_allowed_path(path: str, repo_root: str, conductor_root: str) -> bool:
    """Check if a path is in the allowlist (repo or conductor root only).

    Args:
        path: The path to check (normalized, absolute or relative).
        repo_root: Root of the aesop repo.
        conductor_root: Root of the conductor3 directory.

    Returns:
        True if the path is under repo_root or conductor_root; False otherwise.
    """
    p = Path(path).resolve()
    try:
        p.relative_to(Path(repo_root).resolve())
        return True
    except ValueError:
        pass

    try:
        p.relative_to(Path(conductor_root).resolve())
        return True
    except ValueError:
        pass

    return False


def _order_sources_by_priority(sources: Dict[str, Optional[str]]) -> List[Tuple[str, Optional[str]]]:
    """Order sources by deterministic priority for consistent truncation.

    Priority order (B1):
      1. 'state'
      2. 'tracker_open'
      3. 'buildlog_tail:*'
      4. 'brief:*' (in original order)

    This ensures truncation is predictable: log sources are truncated before
    state, and state before brief sources.

    Args:
        sources: Dict of logical source names to specs.

    Returns:
        List of (source_name, source_spec) tuples in priority order.

    Raises:
        ContextPackViolation: if an unknown source type is found.
    """
    ordered = []
    seen_sources = set()

    # Priority 1: state
    if "state" in sources:
        ordered.append(("state", sources["state"]))
        seen_sources.add("state")

    # Priority 2: tracker_open
    if "tracker_open" in sources:
        ordered.append(("tracker_open", sources["tracker_open"]))
        seen_sources.add("tracker_open")

    # Priority 3: buildlog_tail:*
    buildlog_sources = [
        (name, spec) for name, spec in sources.items()
        if name.startswith("buildlog_tail")
    ]
    ordered.extend(sorted(buildlog_sources))  # Sort for determinism if multiple.
    seen_sources.update(name for name, _ in buildlog_sources)

    # Priority 4: brief:* (in original dict order for now).
    brief_sources = [
        (name, spec) for name, spec in sources.items()
        if name.startswith("brief:")
    ]
    ordered.extend(brief_sources)
    seen_sources.update(name for name, _ in brief_sources)

    # Validate: all sources must be recognized.
    for source_name in sources.keys():
        if source_name and source_name not in seen_sources:
            raise ContextPackViolation(
                f"Unknown context source '{source_name}'; "
                f"allowed: 'state', 'buildlog_tail:N', 'tracker_open', 'brief:<path>'"
            )

    return ordered


def build_context_pack(
    decision_type: str,
    sources: Dict[str, Optional[str]],
    repo_root: Optional[str] = None,
    conductor_root: Optional[str] = None,
    size_cap: int = 32768,
    evidence: Optional[Dict[str, Union[str, bytes]]] = None,
    evidence_cap: int = 4096,
    *, excerpt_mode: Optional[str] = None,
) -> ContextPack:
    """Build a size-bounded context pack from allowlisted sources.

    The orchestrator reads ONLY:
      - STATE.md (the working plan/phase).
      - BUILDLOG.md (append-only wave audit trail).
      - MEMORY.md and similar control files (git-tracked state).
      - state/tracker.json (work items).
      - Explicitly passed files under the repo or conductor roots.
      - Evidence excerpts (code snippets, repro output, etc.) passed explicitly.

    Args:
        decision_type: Name of the decision (e.g., 'rank_backlog').
        sources: Dict mapping logical names to file paths or None.
                 Recognized logical sources:
                   'state' -> reads STATE.md from repo/conductor root.
                   'buildlog_tail' -> last N lines of BUILDLOG.md.
                   'tracker_open' -> open items subset of tracker.json.
                   'brief:<path>' -> explicit path (must be under allowlist).

        repo_root: Path to the aesop repo root. If None, uses cwd.
        conductor_root: Path to conductor3 root. If None, assumes ~/conductor3.
        size_cap: Size limit in bytes for main content (default 32KB).
        evidence: Optional dict mapping evidence_name -> evidence_text.
                  Evidence must be passed explicitly (not read from arbitrary paths).
                  Appended to pack under '[evidence]' section; size-bounded separately.
        evidence_cap: Size limit in bytes for evidence content (default 4KB).
                      Oversize evidence uses a verified source pointer and a bounded excerpt.
        excerpt_mode: source, qwen or qwen-haiku; defaults to AESOP_CONTEXT_EXCERPT or qwen.

    Returns:
        ContextPack with content dict + evidence dict + manifest.

    Raises:
        ContextPackViolation: if a source path violates the allowlist.
    """
    if size_cap < 0 or evidence_cap < 0:
        raise ValueError("context pack budgets must be nonnegative")
    mode = _mode(excerpt_mode)
    if repo_root is None:
        repo_root = os.getcwd()
    if conductor_root is None:
        conductor_root = os.path.expanduser("~/conductor3")

    pack = ContextPack(
        decision_type=decision_type,
        sources_requested=tuple(sources.keys()),
        total_size_cap=size_cap,
        evidence_size_cap=evidence_cap,
    )

    # Read sources in INSERTION ORDER to preserve byte-identity for under-cap packs.
    # B1 priority ordering is used ONLY for truncation decisions (see _truncate_pack).
    # Validate all sources first to raise ContextPackViolation for unknown types.
    for source_name in sources.keys():
        if not source_name:
            continue
        # Validate source type (reuse the validation from _order_sources_by_priority logic).
        if not (source_name == "state" or
                source_name == "tracker_open" or
                source_name.startswith("buildlog_tail") or
                source_name.startswith("brief:")):
            raise ContextPackViolation(
                f"Unknown context source '{source_name}'; "
                f"allowed: 'state', 'buildlog_tail:N', 'tracker_open', 'brief:<path>'"
            )

    originals = {}
    # Read in insertion order.
    for source_name, source_spec in sources.items():
        if not source_name:
            continue

        content_dict, manifest_entry = _read_source(
            source_name, source_spec, repo_root, conductor_root
        )

        raw = manifest_entry.pop("_raw", None)
        if raw is not None:
            originals[source_name] = raw
        pack.content.update(content_dict)
        pack.manifest.append(manifest_entry)
        for text in content_dict.values():
            pack.total_size_bytes += len(text.encode("utf-8"))

    # Enforce size cap on main content: truncate oldest-first (log sources first).
    if pack.total_size_bytes > pack.total_size_cap:
        _truncate_pack(pack, pack.total_size_cap, originals, mode)

    # Seal the bytes from the same read used to build the view. tracker_open
    # represents only its authorized open-item projection.
    for entry in pack.manifest:
        name = entry["source"]
        if not entry["included"]:
            continue
        raw = originals[name]
        entry.pop("_tail_start", None)
        if "original" not in entry and (entry["truncated"] or pack.content[name].encode() != raw):
            entry["original"] = logs.seal(raw)

    # Add evidence if provided (explicit, allowlist-only).
    if evidence:
        add_evidence_to_pack(pack, evidence, pack.evidence_size_cap, excerpt_mode=excerpt_mode)

    return pack


def _mode(mode):
    raw = os.environ.get("AESOP_CONTEXT_EXCERPT", "") if mode is None else mode
    value = (raw.strip() or "qwen") if isinstance(raw, str) and (mode is None or raw.strip()) else raw
    if value not in ("source", "qwen", "qwen-haiku"):
        raise ValueError("unknown context excerpt mode")
    return value


def add_evidence_to_pack(
    pack: ContextPack, evidence: Dict[str, Union[str, bytes]], evidence_cap: Optional[int] = None,
    *, excerpt_mode: Optional[str] = None,
) -> None:
    """Attach supplied data, preserving complete originals when displaying excerpts.

    Byte inputs are sealed verbatim. Strings represent UTF-8 text. Source names
    are labels, never filesystem paths. Re-budgeting uses the verified originals.
    """
    cap = pack.evidence_size_cap if evidence_cap is None else evidence_cap
    if cap < 0:
        raise ValueError("evidence cap must be nonnegative")
    mode = _mode(excerpt_mode)
    prior = {item["name"]: item for item in pack.evidence_manifest}
    raw_inputs = {}
    pointers = {}
    for name, text in pack.evidence.items():
        if name in evidence:
            continue
        prior_item = prior.get(name, {})
        pointer = prior_item.get("original")
        if pointer:
            pointers[name] = pointer
            raw_inputs[name] = logs.recover(pointer["sha256"])
        elif prior_item.get("truncated"):
            raise ValueError(f"truncated evidence {name!r} missing original pointer")
        else:
            raw_inputs[name] = text.encode()
    for name, value in evidence.items():
        if name:
            raw_inputs[name] = value if isinstance(value, bytes) else value.encode()
            if isinstance(value, bytes):
                pointers[name] = logs.seal(value)

    names = [name for name in dict.fromkeys((*pack.evidence, *evidence)) if name]
    views = {name: raw_inputs[name].decode("utf-8", errors="replace") for name in names}
    sizes = {name: len(text.encode()) for name, text in views.items()}
    manifests = {name: {"name": name, "included": True, "truncated": False,
                        "truncation_reason": None, "size_bytes": sizes[name]} for name in names}
    total = sum(sizes.values())
    for name in sorted(names, key=sizes.get):
        if total <= cap:
            break
        size = sizes[name]
        if not size:
            continue
        # Leave room for a short note from every source when the cap permits it.
        budget = max(min(size, 96, cap // len(names)), size - (total - cap))
        if budget == size:
            continue
        raw = raw_inputs[name]
        if name not in pointers:
            pointers[name] = logs.seal(raw)
        views[name], selection = logs.excerpt(raw, budget, mode)
        used = len(views[name].encode())
        total += used - size
        manifests[name].update(size_bytes=used, truncated=True, excerpt=selection,
                               truncation_reason="evidence_size_cap_exceeded")
    for name, pointer in pointers.items():
        manifests[name]["original"] = pointer
    # Commit only after all reads, integrity checks and writes succeed.
    pack.evidence = views
    pack.evidence_manifest = list(manifests.values())
    pack.evidence_size_bytes = total
    pack.evidence_size_cap = cap


def _read_source(
    source_name: str,
    source_spec: Optional[str],
    repo_root: str,
    conductor_root: str,
) -> Tuple[Dict[str, str], Dict]:
    """Read one context source and return (content_dict, manifest_entry).

    Args:
        source_name: Logical name (e.g., 'state', 'buildlog_tail:50').
        source_spec: File path or None (for implicit sources like 'state').
        repo_root: Repo root path.
        conductor_root: Conductor root path.

    Returns:
        (dict of {source_name: text}, manifest_entry dict)

    Raises:
        ContextPackViolation: if the path is not allowlisted.
    """
    manifest = {
        "source": source_name,
        "included": False,
        "truncated": False,
        "truncation_reason": None,
        "size_bytes": 0,
    }

    def read_allowed(path):
        resolved = path.resolve()
        if not _is_allowed_path(str(resolved), repo_root, conductor_root):
            raise ContextPackViolation(f"{source_name} resolves outside the allowed roots")
        return resolved.read_bytes()

    def display(raw):
        return raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")

    # Implicit sources (no path given).
    if source_name == "state":
        # Read STATE.md from repo or conductor root.
        state_file = Path(repo_root) / "STATE.md"
        if not state_file.exists():
            state_file = Path(conductor_root) / "STATE.md"
        if state_file.exists():
            try:
                manifest["_raw"] = read_allowed(state_file)
                text = display(manifest["_raw"])
                manifest["included"] = True
                manifest["size_bytes"] = len(text.encode("utf-8"))
                return {source_name: text}, manifest
            except OSError as e:
                return {source_name: f"Error reading STATE.md: {e}"}, manifest
        else:
            return {source_name: "STATE.md not found"}, manifest

    elif source_name.startswith("buildlog_tail:"):
        # Read last N lines of BUILDLOG.md.
        parts = source_name.split(":", 1)
        try:
            tail_count = int(parts[1])
        except (ValueError, IndexError):
            tail_count = 20  # default

        buildlog_file = Path(repo_root) / "BUILDLOG.md"
        if not buildlog_file.exists():
            buildlog_file = Path(conductor_root) / "BUILDLOG.md"

        if buildlog_file.exists():
            try:
                raw = read_allowed(buildlog_file)
                lines = raw.splitlines(keepends=True)
                tail = b"".join(lines[-tail_count:]) if tail_count > 0 else raw
                manifest["_raw"] = raw
                manifest["_tail_start"] = len(raw) - len(tail)
                text = display(tail).removesuffix("\n")
                manifest["included"] = True
                manifest["size_bytes"] = len(text.encode("utf-8"))
                return {source_name: text}, manifest
            except OSError as e:
                return {source_name: f"Error reading BUILDLOG.md: {e}"}, manifest
        else:
            return {source_name: "BUILDLOG.md not found"}, manifest

    elif source_name == "tracker_open":
        # Read open items from state/tracker.json.
        tracker_file = Path(repo_root) / "state" / "tracker.json"
        if not tracker_file.exists():
            tracker_file = Path(conductor_root) / "state" / "tracker.json"

        if tracker_file.exists():
            try:
                tracker_data = json.loads(read_allowed(tracker_file).decode("utf-8"))
                # Extract open items (status != 'closed' or similar).
                open_items = [
                    item
                    for item in tracker_data.get("items", [])
                    if item.get("status") != "closed"
                ]
                text = json.dumps(open_items, indent=2, ensure_ascii=True)
                manifest["_raw"] = text.encode()
                manifest["included"] = True
                manifest["size_bytes"] = len(text.encode("utf-8"))
                return {source_name: text}, manifest
            except (OSError, json.JSONDecodeError) as e:
                return {
                    source_name: f"Error reading tracker_open: {e}"
                }, manifest
        else:
            return {source_name: "tracker.json not found"}, manifest

    elif source_name.startswith("brief:"):
        # Explicit file path (must be allowlisted).
        path_spec = source_name[6:]  # Remove 'brief:' prefix.
        if not path_spec:
            raise ContextPackViolation(
                f"brief: source has no path: {source_name}"
            )

        # Resolve ONCE, validate the RESOLVED path, then read that exact path.
        # (Resolving separately for the check and the read is a TOCTOU window:
        # a symlink swap between the two resolves could redirect the read
        # outside the allowlist.)
        brief_file = Path(path_spec).resolve()
        if not _is_allowed_path(str(brief_file), repo_root, conductor_root):
            raise ContextPackViolation(
                f"brief:{path_spec} is not under allowlisted roots "
                f"({repo_root}, {conductor_root})"
            )
        if brief_file.exists():
            try:
                manifest["_raw"] = read_allowed(brief_file)
                text = display(manifest["_raw"])
                manifest["included"] = True
                manifest["size_bytes"] = len(text.encode("utf-8"))
                return {source_name: text}, manifest
            except OSError as e:
                return {source_name: f"Error reading {path_spec}: {e}"}, manifest
        else:
            return {source_name: f"File not found: {path_spec}"}, manifest

    else:
        # Unknown source type (not allowlisted).
        raise ContextPackViolation(
            f"Unknown context source '{source_name}'; "
            f"allowed: 'state', 'buildlog_tail:N', 'tracker_open', 'brief:<path>'"
        )


def _find_next_steps_section(text: str) -> Tuple[int, int]:
    """Find the byte range of a NEXT STEPS section in markdown (B2).

    Args:
        text: The markdown text to search.

    Returns:
        Tuple of (start_byte_pos, end_byte_pos) if NEXT STEPS found,
        or (len(text), len(text)) if not found.
    """
    lines = text.split("\n")
    next_steps_start_line = None

    for i, line in enumerate(lines):
        if "NEXT STEPS" in line.upper():
            next_steps_start_line = i
            break

    if next_steps_start_line is None:
        text_bytes = text.encode("utf-8")
        return (len(text_bytes), len(text_bytes))

    # Find the end of the NEXT STEPS section (next markdown header or EOF).
    next_steps_end_line = len(lines)
    for i in range(next_steps_start_line + 1, len(lines)):
        if lines[i].startswith("#"):
            next_steps_end_line = i
            break

    # Convert line numbers to byte positions.
    start_bytes = len("\n".join(lines[:next_steps_start_line]).encode("utf-8"))
    end_bytes = len("\n".join(lines[:next_steps_end_line]).encode("utf-8"))

    return (start_bytes, end_bytes)


def _truncate_at_markdown_boundary(text: str, target_size: int, preserve_range: Tuple[int, int]) -> str:
    """B2: Truncate text at markdown section boundary, avoiding bisection of preserve_range.

    Args:
        text: The text to truncate.
        target_size: Target size in bytes.
        preserve_range: Tuple of (start_byte, end_byte) for a section that must be preserved.

    Returns:
        Truncated text, cut at a markdown section boundary if possible.
    """
    if len(text.encode("utf-8")) <= target_size:
        return text

    # If preserve_range is within the text, ensure we keep at least up to end of preserve_range.
    preserve_start, preserve_end = preserve_range
    text_bytes = len(text.encode("utf-8"))

    if preserve_end < text_bytes and preserve_end > 0:
        # We must preserve at least up to preserve_end; adjust target if needed.
        target_size = max(target_size, preserve_end + 100)  # +100 for some buffer.

    lines = text.split("\n")
    best_cut = 0
    best_size = len(text.encode("utf-8"))

    # Try cutting at each markdown section boundary (lines starting with #).
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("#"):
            # Try cutting after this header.
            cut_text = "\n".join(lines[:i])
            cut_size = len(cut_text.encode("utf-8"))

            if cut_size <= target_size and cut_size < best_size:
                best_cut = i
                best_size = cut_size

    if best_cut > 0:
        result = "\n".join(lines[:best_cut])
    else:
        # No good section boundary found; truncate to target size directly.
        text_bytes = text.encode("utf-8")
        result = text_bytes[:target_size].decode("utf-8", errors="ignore")

    return result


def _truncate_pack(pack: ContextPack, size_cap: int, originals, mode: str) -> None:
    """Truncate pack content to fit within size_cap.

    B1+B2+B3: Truncates with awareness of:
      - Source priority (logs first, state last).
      - Markdown section boundaries (B2: cut at headers, preserve NEXT STEPS).
      - Log structure (B3: keep errors, drop routine noise).

    Mutates pack.content and pack.manifest in place.

    Args:
        pack: The context pack to truncate.
        size_cap: The target size limit in bytes.
    """
    # Sort manifest by source type: logs (buildlog_tail) first, then others.
    log_sources = [
        m for m in pack.manifest if m["source"].startswith("buildlog_tail")
    ]
    other_sources = [
        m for m in pack.manifest if not m["source"].startswith("buildlog_tail")
    ]
    sorted_manifest = log_sources + other_sources

    # Truncate from log sources first, aggressively.
    for manifest_entry in sorted_manifest:
        if pack.total_size_bytes <= size_cap:
            break

        source_name = manifest_entry["source"]
        if source_name not in pack.content:
            continue

        text = pack.content[source_name]
        current_size = len(text.encode("utf-8"))

        target = max(0, current_size - (pack.total_size_bytes - size_cap))
        if source_name.startswith("buildlog_tail") and source_name in originals:
            raw = originals[source_name]
            manifest_entry["original"] = logs.seal(raw)
            start = manifest_entry.get("_tail_start", 0)
            best_text, selection = logs.excerpt(raw[start:], target, mode)
            selection["ranges"] = [[a + start, b + start] for a, b in selection["ranges"]]
            manifest_entry["excerpt"] = selection

        # For other sources (state, tracker, brief), use B2 markdown-aware truncation.
        else:
            # B2: Find NEXT STEPS section to preserve.
            preserve_range = _find_next_steps_section(text) if source_name == "state" else (len(text), len(text))

            best_text = text
            best_size = current_size
            for reduction in [2, 4, 10, 100]:
                target_size = max(100, current_size // reduction)
                new_text = _truncate_at_markdown_boundary(text, target_size, preserve_range)
                if not new_text.endswith("\n") and new_text:
                    new_text += "\n... TRUNCATED ..."
                new_size = len(new_text.encode("utf-8"))

                # Accept this reduction if it helps us get closer to the cap.
                if new_size < best_size:
                    best_text = new_text
                    best_size = new_size
                if pack.total_size_bytes - current_size + new_size <= size_cap:
                    break

        pack.content[source_name] = best_text
        best_size = len(best_text.encode())
        pack.total_size_bytes -= current_size - best_size
        if best_size < current_size:
            manifest_entry["truncated"] = True
            manifest_entry["truncation_reason"] = "size_cap_exceeded"
        manifest_entry["size_bytes"] = best_size
