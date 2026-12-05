#!/usr/bin/env python3
"""Quick test to reproduce the autocrlf bug."""
import os
import sys
import tempfile
import subprocess
import shutil
from pathlib import Path

def git(repo, *args):
    proc = subprocess.run(
        ["git"] + list(args), cwd=str(repo), capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=120)
    return proc

def py(repo, *args):
    proc = subprocess.run(
        [sys.executable] + list(args), cwd=str(repo), capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=180)
    return proc

# Create a temp repo
tmp = Path(tempfile.mkdtemp(prefix="test-autocrlf-"))
repo = tmp / "repo"
(repo / "tools").mkdir(parents=True)

# Copy the generator tools
REPO_ROOT = Path(__file__).resolve().parent
for name in ("gen_tool_index.py", "generated_paths.py", "generated_merge.py", "generated_push_gate.py"):
    shutil.copy(REPO_ROOT / "tools" / name, repo / "tools" / name)

# Init git
git(repo, "init", "-q", "-b", "main")
git(repo, "config", "user.email", "test@example.com")
git(repo, "config", "user.name", "Test User")
git(repo, "config", "core.autocrlf", "true")  # KEY: autocrlf enabled

git(repo, "add", "-A")
(repo / ".gitattributes").write_text("tools/INDEX.md merge=union\n", encoding="utf-8", newline="\n")

# Add initial tool
(repo / "tools" / "alpha.py").write_text('"""alpha.\nINDEX: alpha purpose\n"""\n', encoding="utf-8", newline="\n")
git(repo, "add", "-A")

# Regenerate index (with LF endings)
py(repo, str(repo / "tools" / "gen_tool_index.py"), "--regenerate")
git(repo, "add", "-A")
git(repo, "commit", "-q", "-m", "base with alpha")
base = git(repo, "rev-parse", "HEAD").stdout.strip()

print("Base commit:", base[:7])

# Create branch
git(repo, "checkout", "-q", "-b", "feature")

# Add tool
(repo / "tools" / "beta.py").write_text('"""beta.\nINDEX: beta purpose\n"""\n', encoding="utf-8", newline="\n")
git(repo, "add", "-A")

# Regenerate
py(repo, str(repo / "tools" / "gen_tool_index.py"), "--regenerate")
git(repo, "add", "-A")
git(repo, "commit", "-q", "-m", "add beta")
feature = git(repo, "rev-parse", "HEAD").stdout.strip()

print("Feature commit:", feature[:7])

# Check the file in git vs working tree
git_bytes = git(repo, "show", f"{feature}:tools/INDEX.md").stdout.encode("utf-8")
wt_bytes = (repo / "tools" / "INDEX.md").read_bytes()

print(f"\nGit bytes (length={len(git_bytes)}, ends with LF={git_bytes[-1:] == b'\n'})")
print(f"WT bytes (length={len(wt_bytes)}, ends with CRLF={wt_bytes[-2:] == b'\r\n'})")

# Show the issue
if git_bytes != wt_bytes:
    print("\nISSUE: bytes differ even though content is identical")
    print(f"First 50 chars of git blob: {git_bytes[:50]}")
    print(f"First 50 chars of WT file:  {wt_bytes[:50]}")
else:
    print("Bytes are identical")

# Now run the gate
result = py(repo, str(repo / "tools" / "generated_push_gate.py"), "--range", f"{base}..{feature}")
print(f"\nGate result (rc={result.returncode}):")
if result.returncode != 0:
    print("STDERR:", result.stderr)
    print("STDOUT:", result.stdout)
else:
    print("Gate passed")

# Cleanup
git(repo, "worktree", "prune")
shutil.rmtree(tmp)
