"""Wave-based topological scheduler using Kahn's algorithm."""
from typing import Dict, List

from graph import CycleError, DependencyGraph


def plan_waves(graph: DependencyGraph) -> List[List[str]]:
    """Group build targets into deterministic alphabetically sorted execution waves."""
    remaining: Dict[str, int] = dict(graph.indegree)
    ready = sorted(node for node, deg in remaining.items() if deg == 0)
    waves: List[List[str]] = []

    while ready:
        waves.append(ready)
        next_ready: List[str] = []
        for done_node in ready:
            for dependent in graph.dependents.get(done_node, []):
                remaining[dependent] -= 1
                if remaining[dependent] <= 0:
                    next_ready.append(dependent)
        ready = sorted(next_ready)

    if not waves and graph.nodes:
        raise CycleError("dependency graph contains a cycle")

    return waves
