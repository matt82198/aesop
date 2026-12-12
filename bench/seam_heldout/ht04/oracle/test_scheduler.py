"""Oracle tests for dependency graph construction and wave planning."""
import pytest

from executor import execute_build
from graph import CycleError
from manifest import load_graph
from planner import plan_waves


class TestSchedulerOracle:
    """Comprehensive verification for DAG build wave scheduling."""

    def test_diamond_dag_runs_each_target_once_in_order(self) -> None:
        manifest = {
            "base": [],
            "lib_a": ["base"],
            "lib_b": ["base"],
            "app": ["lib_a", "lib_b"],
        }
        waves = plan_waves(load_graph(manifest))
        assert waves == [["base"], ["lib_a", "lib_b"], ["app"]]
        assert execute_build(manifest) == ["base", "lib_a", "lib_b", "app"]

    def test_duplicate_dependency_preserves_wave_ordering(self) -> None:
        manifest = {
            "core": [],
            "util": ["core"],
            "app": ["core", "core", "util", "core"],
        }
        waves = plan_waves(load_graph(manifest))
        assert waves == [["core"], ["util"], ["app"]]
        assert execute_build(manifest) == ["core", "util", "app"]

    def test_disconnected_cycle_with_valid_root_raises(self) -> None:
        manifest = {
            "lint": [],
            "format": ["lint"],
            "x": ["y"],
            "y": ["x"],
        }
        with pytest.raises(CycleError):
            plan_waves(load_graph(manifest))

    def test_self_dependency_with_valid_root_raises(self) -> None:
        manifest = {
            "ok": [],
            "broken": ["broken"],
        }
        with pytest.raises(CycleError):
            execute_build(manifest)

    def test_empty_manifest_returns_empty_plan(self) -> None:
        assert plan_waves(load_graph({})) == []
        assert execute_build({}) == []
