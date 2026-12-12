# ht05 Solution: Environment Template Variable Expander

## Defect Class
Ordering error between escape decoding (`$$` -> `$`) and placeholder expansion (`${...}`).

## The Fix
Match `$$` and `${...}` in a single left-to-right `re.sub` pass so escaped dollar signs are emitted literally and never re-parsed as placeholders.

```diff
--- a/env_expander.py
+++ b/env_expander.py
@@ -5,15 +5,15 @@ from typing import Mapping, Match
 
 def expand_env(template: str, env: Mapping[str, str]) -> str:
     """Expand ${VAR} and ${VAR:-default} placeholders while honoring $$ as literal $."""
-    unescaped = template.replace("$$", "$")
 
     def _replace(match: Match[str]) -> str:
+        if match.group(0) == "$$":
+            return "$"
         expr = match.group(1)
         if ":-" in expr:
             name, default = expr.split(":-", 1)
             return env[name] if name in env else default
         if expr not in env:
             raise KeyError(expr)
         return env[expr]
 
-    return re.sub(r"\$\{([^}]+)\}", _replace, unescaped)
+    return re.sub(r"\$\$|\$\{([^}]+)\}", _replace, template)
```
