"""Visible reproduction test for RBAC explicit deny and wildcard boundaries."""
from evaluator import check_access
from policy import AccessPolicy
from roles import Role, RoleRegistry


class TestRBACRepro:
    """Reproduces allow short-circuiting over deny and wildcard namespace leakage."""

    def test_explicit_deny_and_namespace_boundary(self) -> None:
        registry = RoleRegistry()
        registry.register(Role("billing_user", rules=[("allow", "billing:*")]))
        registry.register(Role("payout_blocked", rules=[("deny", "billing:payouts:*")]))

        policy = AccessPolicy(registry)
        policy.assign_roles("u1", ["billing_user", "payout_blocked"])

        assert check_access(policy, "u1", "billing:invoices:read") is True
        assert check_access(policy, "u1", "billing:payouts:send") is False
        assert check_access(policy, "u1", "billing_audit:view") is False
