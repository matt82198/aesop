"""Build executor that runs planned waves in sequence."""
from typing import Dict, Iterable, List

from manifest import load_graph
from planner import plan_waves


def execute_build(manifest: Dict[str, Iterable[str]]) -> List[str]:
    """Plan and execute all build targets, returning the ordered execution log."""
    graph = load_graph(manifest)
    waves = plan_waves(graph)
    executed: List[str] = []
    for wave in waves:
        for target in wave:
            executed.append(target)
    return executed
