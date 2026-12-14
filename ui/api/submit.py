#!/usr/bin/env python3
"""
Aesop UI API — inbox-submit logic (wave-10 P0 split from handler.py).

Free function: given already-validated, non-empty text, append it to the UI
inbox file. UTF-8/LF-safe (matches the encoding used to read the file back
elsewhere) and guarded against a symlinked inbox file (TOCTOU defense --
reject rather than follow a symlink another local user/process may have
planted at config.INBOX_FILE).

Reads config.INBOX_FILE live via `import config` at call time, never
`from config import INBOX_FILE` -- a frozen import goes stale after
config.reload() (breaks test-fixture isolation). See ui/CLAUDE.md.

Detects both POSIX symlinks and Windows junctions/reparse points.
"""
import os
import stat
import sys
from pathlib import Path
from datetime import datetime

import config

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "templates/transfer-v1"))
from inbox_wire import InboxSymlinkError, InboxTailError, append_inbox_row, render_row


def _is_link_or_reparse(path):
    """Check if path is a symlink or Windows reparse point (junction/etc).

    Returns True if:
    - On all platforms: path is a POSIX symlink (detected via st_mode)
    - On Windows: path has the FILE_ATTRIBUTE_REPARSE_POINT attribute
      (which includes junctions, symlinks, and other reparse points)

    Uses os.lstat() to detect without following links (includes dangling ones).
    On error (e.g., path doesn't exist), returns False to let caller's
    exists() check handle it normally.
    """
    try:
        stat_result = os.lstat(str(path))

        # On POSIX, check the symlink bit in st_mode
        if stat.S_ISLNK(stat_result.st_mode):
            return True

        # On Windows, check for reparse point attribute (junctions, symlinks, etc)
        # FILE_ATTRIBUTE_REPARSE_POINT = 0x400 (1024 decimal)
        # st_file_attributes only exists on Windows
        if hasattr(stat_result, 'st_file_attributes'):
            FILE_ATTRIBUTE_REPARSE_POINT = 0x400
            if stat_result.st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT:
                return True

        return False
    except (OSError, AttributeError):
        # If we can't stat it, let it fall through to the exists() check
        # (file doesn't exist, which is fine)
        return False


def append_to_inbox(text):
    """Append one inbox line for `text` to config.INBOX_FILE.

    Creates the file (with a header comment) if it doesn't exist yet.

    Args:
        text: non-empty, already-stripped text to record (caller is
            responsible for validating it's non-empty -- this function does
            not re-check).

    Returns:
        (True, None) on success.
        (False, (400, {"error": "..."})) if config.INBOX_FILE exists and is
            a symlink (rejected for security).
    """
    try:
        inbox_content = render_row(datetime.now().isoformat(), text)
    except ValueError as exc:
        return False, (400, {"error": str(exc)})

    # Security + durability: reject symlinks/junctions before and under .append.lock,
    # create with 0o666 UTF-8/LF header, refuse unterminated tails (409), and fsync.
    try:
        append_inbox_row(
            config.INBOX_FILE,
            inbox_content,
            header="# UI Inbox — orchestrator reads each turn / on /power\n\n",
            is_link=_is_link_or_reparse,
        )
    except InboxSymlinkError as exc:
        return False, (400, {"error": str(exc)})
    except InboxTailError as exc:
        return False, (409, {"error": str(exc)})

    return True, None
