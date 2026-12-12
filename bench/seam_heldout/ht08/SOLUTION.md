# ht08 Solution: Hierarchical RBAC Evaluator and Segment Wildcards

## Defect Class
Multi-module authorization bugs: prefix-based wildcard leakage (`scopes.py`), last-write-wins rule deduplication overwriting deny (`roles.py`), and allow short-circuit evaluation (`evaluator.py`).

## The Fix
1. Enforce colon-segment prefix matching for `:*` wildcards in `scopes.scope_matches`.
2. Preserve all collected `(effect, pattern)` rules in `roles.collect_effective_rules` instead of overwriting a pattern's effect in a dict.
3. Evaluate every matching rule in `evaluator.check_access`, returning `False` if any matching rule denies and `True` only if at least one matching rule allows with no matching deny.

```diff
--- a/scopes.py
+++ b/scopes.py
@@ -13,7 +13,8 @@ def scope_matches(pattern: str, target: str) -> bool:
         return False
     if pattern == "*":
         return True
-    if pattern.endswith("*"):
-        prefix = pattern.rstrip("*").rstrip(":")
-        return target.startswith(prefix)
+    if pattern.endswith(":*"):
+        prefix_parts = pattern.split(":")[:-1]
+        target_parts = target.split(":")
+        return len(target_parts) > len(prefix_parts) and target_parts[: len(prefix_parts)] == prefix_parts
     return pattern == target
--- a/roles.py
+++ b/roles.py
@@ -49,8 +49,8 @@ def collect_effective_rules(
     registry: RoleRegistry, role_names: Iterable[str]
 ) -> List[Tuple[str, str]]:
     """Collect effective (effect, pattern) rules across all expanded roles."""
-    merged: Dict[str, str] = {}
+    collected: List[Tuple[str, str]] = []
     for role in registry.expand_roles(role_names):
         for effect, pattern in role.rules:
-            merged[pattern] = effect
-    return [(effect, pattern) for pattern, effect in merged.items()]
+            collected.append((effect, pattern))
+    return collected
--- a/evaluator.py
+++ b/evaluator.py
@@ -9,12 +9,13 @@ def check_access(policy: AccessPolicy, user_id: str, target_scope: str) -> bool:
     role_names = policy.roles_for(user_id)
     rules = collect_effective_rules(policy.registry, role_names)
 
+    allowed = False
     for effect, pattern in rules:
         if not scope_matches(pattern, target_scope):
             continue
-        if effect == "allow":
-            return True
         if effect == "deny":
             return False
+        if effect == "allow":
+            allowed = True
 
-    return False
+    return allowed
```
