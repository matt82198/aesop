"""Oracle tests for hierarchical RBAC evaluation and scope matching."""
from evaluator import check_access
from policy import AccessPolicy
from roles import Role, RoleRegistry
from scopes import scope_matches


class TestRBACOracle:
    """Comprehensive verification for scopes, role inheritance, and deny-overrides."""

    def test_deny_overrides_allow_in_either_role_order(self) -> None:
        registry = RoleRegistry()
        registry.register(Role("allow_all_billing", rules=[("allow", "billing:*")]))
        registry.register(Role("deny_payouts", rules=[("deny", "billing:payouts:*")]))

        policy = AccessPolicy(registry)
        policy.assign_roles("u1", ["allow_all_billing", "deny_payouts"])
        policy.assign_roles("u2", ["deny_payouts", "allow_all_billing"])

        assert check_access(policy, "u1", "billing:payouts:create") is False
        assert check_access(policy, "u2", "billing:payouts:create") is False
        assert check_access(policy, "u1", "billing:invoices:read") is True

    def test_same_pattern_inherited_deny_not_overwritten_by_later_allow(self) -> None:
        registry = RoleRegistry()
        registry.register(Role("base_restricted", rules=[("deny", "billing:export")]))
        registry.register(Role("contractor", parents=["base_restricted"]))
        registry.register(Role("analyst", rules=[("allow", "billing:export")]))

        policy = AccessPolicy(registry)
        policy.assign_roles("u1", ["contractor", "analyst"])
        assert check_access(policy, "u1", "billing:export") is False

    def test_segment_wildcard_boundaries(self) -> None:
        assert scope_matches("billing:*", "billing:read") is True
        assert scope_matches("billing:*", "billing:invoices:read") is True
        assert scope_matches("billing:*", "billing_audit:read") is False
        assert scope_matches("billing:*", "billing") is False

    def test_global_wildcard_with_specific_deny(self) -> None:
        registry = RoleRegistry()
        registry.register(Role("super", rules=[("allow", "*")]))
        registry.register(Role("no_secrets", rules=[("deny", "vault:secrets:*")]))

        policy = AccessPolicy(registry)
        policy.assign_roles("admin", ["super", "no_secrets"])
        assert check_access(policy, "admin", "compute:instances:list") is True
        assert check_access(policy, "admin", "vault:secrets:read") is False

    def test_default_deny_and_cyclic_role_inheritance(self) -> None:
        registry = RoleRegistry()
        registry.register(Role("r1", rules=[("allow", "docs:read")], parents=["r2"]))
        registry.register(Role("r2", parents=["r1"]))

        policy = AccessPolicy(registry)
        policy.assign_roles("u1", ["r1"])
        assert check_access(policy, "u1", "docs:read") is True
        assert check_access(policy, "u1", "docs:write") is False
        assert check_access(policy, "unknown_user", "docs:read") is False
