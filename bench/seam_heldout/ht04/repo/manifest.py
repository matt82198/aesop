"""Build manifest loader."""
from typing import Dict, Iterable

from graph import DependencyGraph


def load_graph(manifest: Dict[str, Iterable[str]]) -> DependencyGraph:
    """Build a DependencyGraph from a mapping of target -> dependency iterable."""
    graph = DependencyGraph()
    for target, deps in manifest.items():
        graph.add_target(target, deps)
    return graph
