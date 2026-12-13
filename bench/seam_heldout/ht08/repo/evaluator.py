"""Access control evaluator enforcing default-deny and explicit deny-overrides."""
from policy import AccessPolicy
from roles import collect_effective_rules
from scopes import scope_matches


def check_access(policy: AccessPolicy, user_id: str, target_scope: str) -> bool:
    """Return True if user_id is allowed target_scope and not explicitly denied."""
    role_names = policy.roles_for(user_id)
    rules = collect_effective_rules(policy.registry, role_names)

    for effect, pattern in rules:
        if not scope_matches(pattern, target_scope):
            continue
        if effect == "allow":
            return True
        if effect == "deny":
            return False

    return False
