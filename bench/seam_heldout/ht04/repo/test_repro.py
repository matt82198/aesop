"""Visible reproduction test for duplicate dependencies and partial-graph cycles."""
import pytest

from executor import execute_build
from graph import CycleError


class TestBuildSchedulerRepro:
    """Reproduces premature/duplicate scheduling and missed cycle detection."""

    def test_duplicate_dependency_waits_for_all_prereqs_and_runs_once(self) -> None:
        manifest = {
            "core": [],
            "util": ["core"],
            "app": ["core", "core", "util"],
        }
        trace = execute_build(manifest)
        assert trace.count("app") == 1
        assert trace.index("util") < trace.index("app")

    def test_cycle_alongside_valid_root_raises_cycle_error(self) -> None:
        manifest = {
            "lint": [],
            "a": ["b"],
            "b": ["a"],
        }
        with pytest.raises(CycleError):
            execute_build(manifest)
