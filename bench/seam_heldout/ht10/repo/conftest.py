"""Pytest configuration for visible tests."""
import sys
from pathlib import Path

repo_dir = Path(__file__).resolve().parent
if str(repo_dir) not in sys.path:
    sys.path.insert(0, str(repo_dir))
