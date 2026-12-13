"""Directed acyclic dependency graph for build targets."""
from typing import Dict, Iterable, List, Set


class CycleError(ValueError):
    """Raised when a build dependency graph contains a cycle."""


class DependencyGraph:
    """Stores target nodes, dependency edges, and indegrees."""

    def __init__(self) -> None:
        self.nodes: Set[str] = set()
        self.dependencies: Dict[str, List[str]] = {}
        self.dependents: Dict[str, List[str]] = {}
        self.indegree: Dict[str, int] = {}

    def ensure_node(self, name: str) -> None:
        """Ensure target node exists in graph tracking maps."""
        if name not in self.nodes:
            self.nodes.add(name)
            self.dependencies.setdefault(name, [])
            self.dependents.setdefault(name, [])
            self.indegree.setdefault(name, 0)

    def add_target(self, name: str, deps: Iterable[str]) -> None:
        """Register target name and its upstream dependencies."""
        dep_list = list(deps)
        self.ensure_node(name)
        for dep in dep_list:
            self.ensure_node(dep)
            self.dependents[dep].append(name)
        self.dependencies[name] = dep_list
        self.indegree[name] = len(set(dep_list))
