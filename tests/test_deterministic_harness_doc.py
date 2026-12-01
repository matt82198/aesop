#!/usr/bin/env python3
"""Doc-truth test for docs/DETERMINISTIC-HARNESS.md.

Every repo-relative path cited in backticks in the doc must exist in the
tree, except paths listed under the single "Not yet shipped" section. Every
path in that section must NOT exist yet, so the doc has to be edited in the
same change that lands one of those files.

Behavioural check only: the test resolves real paths on disk. It does not
grep the prose.
"""

import posixpath
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC_PATH = REPO_ROOT / "docs" / "DETERMINISTIC-HARNESS.md"
NOT_YET_SHIPPED_HEADING = "not yet shipped"

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_TARGET_RE = re.compile(r"\]\(([^)\s]+)\)")
_PATH_CHARS_RE = re.compile(r"^[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)*$")
_FILE_EXT_RE = re.compile(r"\.(?:py|mjs|js|ts|sh|json|md|yml|yaml|toml)$")


def _is_fence(line: str) -> bool:
    return line.lstrip().startswith("```")


def split_sections(text: str) -> list[tuple[str, list[str]]]:
    """Split markdown into (heading_text, body_lines) pairs.

    Fenced code blocks are kept inside their section body and never count as
    headings. Content before the first heading is returned with heading "".
    """
    sections: list[tuple[str, list[str]]] = []
    current_heading = ""
    current_body: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if _is_fence(line):
            in_fence = not in_fence
            current_body.append(line)
            continue
        match = None if in_fence else _HEADING_RE.match(line)
        if match:
            sections.append((current_heading, current_body))
            current_heading = match.group(2)
            current_body = []
        else:
            current_body.append(line)
    sections.append((current_heading, current_body))
    return sections


def backticked_paths(lines: list[str]) -> list[str]:
    """Return backticked tokens that look like repo-relative file paths.

    Fenced code blocks are skipped. A token qualifies when it has no
    whitespace, is a plain path (letters, digits, ``._-`` and ``/``), and
    either contains a ``/`` or ends in a known source/doc extension.
    """
    found: list[str] = []
    in_fence = False
    for line in lines:
        if _is_fence(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for token in _INLINE_CODE_RE.findall(line):
            if not _PATH_CHARS_RE.match(token):
                continue
            if "/" in token or _FILE_EXT_RE.search(token):
                found.append(token)
    return found


def link_target_paths(lines: list[str]) -> list[str]:
    """Return repo-relative paths for local markdown link targets.

    Link targets are relative to docs/, where the harness doc lives. URLs,
    pure anchors and absolute paths are skipped. A ``#fragment`` suffix is
    dropped before resolution. Fenced code blocks are skipped.
    """
    found: list[str] = []
    in_fence = False
    for line in lines:
        if _is_fence(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for target in _LINK_TARGET_RE.findall(line):
            if "://" in target or target.startswith(("#", "/", "mailto:")):
                continue
            target = target.split("#", 1)[0]
            if not target:
                continue
            found.append(posixpath.normpath(posixpath.join("docs", target)))
    return found


def extract_doc_paths(text: str) -> tuple[list[str], list[str]]:
    """Return (shipped_paths, not_yet_shipped_paths) cited in the doc.

    Cited paths are backticked repo-relative paths plus local markdown link
    targets. The "Not yet shipped" section is matched case-insensitively
    against the heading text. If it is absent, every cited path counts as
    shipped.
    """
    shipped: list[str] = []
    not_shipped: list[str] = []
    for heading, body in split_sections(text):
        paths = backticked_paths(body) + link_target_paths(body)
        if heading.strip().lower() == NOT_YET_SHIPPED_HEADING:
            not_shipped.extend(paths)
        else:
            shipped.extend(paths)
    return _dedupe(shipped), _dedupe(not_shipped)


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


class DeterministicHarnessDocTest(unittest.TestCase):
    """Every path the harness doc cites must match what is on disk."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.text = DOC_PATH.read_text(encoding="utf-8")
        cls.shipped, cls.not_shipped = extract_doc_paths(cls.text)

    def test_extractor_finds_cited_paths(self) -> None:
        # Anti-vacuity: the extractor must actually see paths in the doc.
        self.assertGreater(len(self.shipped), 0)

    def test_every_shipped_path_exists(self) -> None:
        missing = [p for p in self.shipped if not (REPO_ROOT / p).exists()]
        self.assertEqual(
            missing,
            [],
            "docs/DETERMINISTIC-HARNESS.md cites these paths as shipped but "
            f"they do not exist under {REPO_ROOT}: {missing}",
        )

    def test_not_yet_shipped_section_exists_and_lists_paths(self) -> None:
        headings = [h.strip().lower() for h, _ in split_sections(self.text)]
        self.assertEqual(
            headings.count(NOT_YET_SHIPPED_HEADING),
            1,
            "doc must contain exactly one 'Not yet shipped' section",
        )
        self.assertGreater(len(self.not_shipped), 0)

    def test_every_not_yet_shipped_path_is_absent(self) -> None:
        present = [p for p in self.not_shipped if (REPO_ROOT / p).exists()]
        self.assertEqual(
            present,
            [],
            "these paths are listed under 'Not yet shipped' but now exist; "
            f"move them into the shipped sections and describe them there: {present}",
        )


class ExtractorTest(unittest.TestCase):
    """Anti-vacuity for the extractor itself, on synthetic markdown."""

    def test_splits_shipped_and_not_yet_shipped(self) -> None:
        sample = (
            "# Title\n\n"
            "See `tools/real.py` and `not-a-path`.\n\n"
            "## Not yet shipped\n\n"
            "Pending: `tools/future.py`.\n\n"
            "## After\n\n"
            "`docs/x.md` here.\n"
        )
        shipped, not_shipped = extract_doc_paths(sample)
        self.assertEqual(shipped, ["tools/real.py", "docs/x.md"])
        self.assertEqual(not_shipped, ["tools/future.py"])

    def test_resolves_local_link_targets_relative_to_docs(self) -> None:
        sample = (
            "# T\n\n"
            "[a](./concepts/a.md) [b](../tools/b.py#frag) "
            "[c](https://example.com/x) [d](#anchor)\n"
        )
        shipped, _ = extract_doc_paths(sample)
        self.assertEqual(shipped, ["docs/concepts/a.md", "tools/b.py"])

    def test_ignores_fenced_code_and_prose_tokens(self) -> None:
        sample = (
            "# T\n\n"
            "```text\n`tools/inside_fence.py`\n```\n\n"
            "Run `python -m unittest tests.x -v` and `remedy.args`.\n"
        )
        shipped, _ = extract_doc_paths(sample)
        self.assertEqual(shipped, [])


if __name__ == "__main__":
    unittest.main()
