"""User-to-role policy bindings."""
from typing import Dict, Iterable, List

from roles import RoleRegistry


class AccessPolicy:
    """Combines a RoleRegistry with user role assignments."""

    def __init__(self, registry: RoleRegistry) -> None:
        self.registry = registry
        self._user_roles: Dict[str, List[str]] = {}

    def assign_roles(self, user_id: str, role_names: Iterable[str]) -> None:
        """Assign roles to user_id."""
        self._user_roles[user_id] = list(role_names)

    def roles_for(self, user_id: str) -> List[str]:
        """Return the assigned role names for user_id."""
        return list(self._user_roles.get(user_id, []))
