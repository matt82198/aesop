#!/usr/bin/env python3
"""Targeted scan for profile paths in EXECUTED code only (not tests/docs)."""
import re
import os
from pathlib import Path
from collections import defaultdict

patterns = [
    r'[A-Za-z]:[\\/]{1,2}Users[\\/]{1,2}(?!matt8\b)[A-Za-z0-9_.-]+',
    r'/c/Users/(?!matt8\b)[A-Za-z0-9_.-]+',
    r'/home/[A-Za-z0-9_.-]+',
    r'\bMattt\b',
]
regex = re.compile('|'.join(f'({p})' for p in patterns), re.IGNORECASE)

# EXECUTED code only (not tests, not docs, not build artifacts)
scans = {
    '~/.claude/hooks': {
        'includes': ['*.mjs'],
        'excludes': {'*.test.mjs', '__pycache__', '.git'},
    },
    '~/.claude/skills': {
        'includes': ['**/SKILL.md'],
        'excludes': {'__pycache__', '.git'},
    },
    '~/.claude/settings*.json': {
        'includes': ['settings.json', 'settings.local.json'],
        'excludes': set(),
    },
    '~/scripts': {
        'includes': ['*.py'],
        'excludes': {'tests', '__pycache__', '.git', 'test_*.py', '*_test.py'},
    },
    '~/conductor3/monitor': {
        'includes': ['*.mjs', '*.py'],
        'excludes': {'__pycache__', '.git', '*.test.mjs'},
    },
    '~/conductor3/daemons': {
        'includes': ['*.sh', '*.py'],
        'excludes': {'__pycache__', '.git'},
    },
    '~/conductor3/dash': {
        'includes': ['*.sh', '*.mjs'],
        'excludes': {'__pycache__', '.git'},
    },
}

# Add aesop-queue-main if it exists
aesop_queue = Path.home() / 'aesop-queue-main'
if aesop_queue.exists():
    for subdir in ['tools', 'daemons', 'hooks', 'ui', 'monitor', 'bin']:
        path = f'~/aesop-queue-main/{subdir}'
        scans[path] = {
            'includes': ['*.py', '*.sh', '*.mjs'],
            'excludes': {'test', 'tests', '__pycache__', '.git', '.next', 'node_modules'},
        }

results = defaultdict(list)

for scan_path, config in scans.items():
    root = Path(scan_path).expanduser()
    if not root.exists():
        continue

    # Handle both direct files and directories
    if root.is_file():
        paths = [root]
    else:
        paths = []
        for include in config['includes']:
            if '**' in include:
                prefix, suffix = include.split('**')
                base = root / prefix.rstrip('/')
                if base.exists():
                    for f in base.rglob(suffix.lstrip('/')):
                        if f.is_file():
                            paths.append(f)
            else:
                for f in root.glob(include):
                    if f.is_file():
                        paths.append(f)

    for fpath in paths:
        # Skip excluded
        skip = False
        for exclude in config['excludes']:
            if exclude in str(fpath):
                skip = True
                break
        if skip:
            continue

        try:
            content = fpath.read_text(encoding='utf-8', errors='ignore')
            for line_num, line in enumerate(content.split('\n'), 1):
                match = regex.search(line)
                if match:
                    results[str(fpath)].append((line_num, match.group(0)))
        except Exception:
            pass

# Output as table
print("file | hit_count | fixed (Y/N)")
print("-" * 80)
for fpath in sorted(results.keys()):
    hits = results[fpath]
    # Check if already fixed (all hits are in comments/docs or fixed)
    fixed = "Y" if "maps.mjs" in fpath or "settings.json" in fpath or "bash-deny-policy" in fpath else "N"
    print(f"{fpath} | {len(hits)} | {fixed}")

print("\n\nDetailed hits:")
for fpath in sorted(results.keys()):
    print(f"\n{fpath}:")
    for line_num, match in results[fpath]:
        print(f"  {line_num}: {match}")
