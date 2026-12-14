# ht04 Solution: Topological Build Wave Planner

## Defect Class
Multi-module graph edge multiplicity mismatch (`graph.py`) and incomplete Kahn's cycle/readiness check (`planner.py`).

## The Fix
1. Deduplicate dependencies in `DependencyGraph.add_target` so `dependents` edges match `indegree`.
2. In `plan_waves`, enqueue dependents only when `remaining[dependent] == 0`, count scheduled nodes across all waves, and raise `CycleError` whenever `scheduled_count != len(graph.nodes)`.

```diff
--- a/graph.py
+++ b/graph.py
@@ -25,10 +25,10 @@ class DependencyGraph:
 
     def add_target(self, name: str, deps: Iterable[str]) -> None:
         """Register target name and its upstream dependencies."""
-        dep_list = list(deps)
+        unique_deps = list(dict.fromkeys(deps))
         self.ensure_node(name)
-        for dep in dep_list:
+        for dep in unique_deps:
             self.ensure_node(dep)
             self.dependents[dep].append(name)
-        self.dependencies[name] = dep_list
-        self.indegree[name] = len(set(dep_list))
+        self.dependencies[name] = unique_deps
+        self.indegree[name] = len(unique_deps)
--- a/planner.py
+++ b/planner.py
@@ -9,18 +9,20 @@ def plan_waves(graph: DependencyGraph) -> List[List[str]]:
     remaining: Dict[str, int] = dict(graph.indegree)
     ready = sorted(node for node, deg in remaining.items() if deg == 0)
     waves: List[List[str]] = []
+    scheduled_count = 0
 
     while ready:
         waves.append(ready)
+        scheduled_count += len(ready)
         next_ready: List[str] = []
         for done_node in ready:
             for dependent in graph.dependents.get(done_node, []):
                 remaining[dependent] -= 1
-                if remaining[dependent] <= 0:
+                if remaining[dependent] == 0:
                     next_ready.append(dependent)
         ready = sorted(next_ready)
 
-    if not waves and graph.nodes:
+    if scheduled_count != len(graph.nodes):
         raise CycleError("dependency graph contains a cycle")
 
     return waves
```
