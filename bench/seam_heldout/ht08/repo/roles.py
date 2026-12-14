"""Role definitions, inheritance expansion, and effective rule collection."""
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Set, Tuple


@dataclass
class Role:
    """Named RBAC role with allow/deny rules and optional parent roles."""

    name: str
    rules: List[Tuple[str, str]] = field(default_factory=list)
    parents: List[str] = field(default_factory=list)


class RoleRegistry:
    """Stores RBAC roles and resolves inherited role chains."""

    def __init__(self) -> None:
        self._roles: Dict[str, Role] = {}

    def register(self, role: Role) -> None:
        """Register or replace a role definition."""
        self._roles[role.name] = role

    def get(self, name: str) -> Role:
        """Return a registered role by name."""
        return self._roles[name]

    def expand_roles(self, role_names: Iterable[str]) -> List[Role]:
        """Return all assigned and ancestor roles without infinite loops on cycles."""
        resolved: List[Role] = []
        visited: Set[str] = set()

        def _visit(name: str) -> None:
            if name in visited or name not in self._roles:
                return
            visited.add(name)
            role = self._roles[name]
            for parent_name in role.parents:
                _visit(parent_name)
            resolved.append(role)

        for role_name in role_names:
            _visit(role_name)
        return resolved


def collect_effective_rules(
    registry: RoleRegistry, role_names: Iterable[str]
) -> List[Tuple[str, str]]:
    """Collect effective (effect, pattern) rules across all expanded roles."""
    merged: Dict[str, str] = {}
    for role in registry.expand_roles(role_names):
        for effect, pattern in role.rules:
            merged[pattern] = effect
    return [(effect, pattern) for pattern, effect in merged.items()]
