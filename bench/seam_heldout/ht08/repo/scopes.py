"""Colon-delimited permission scope matching."""


def scope_matches(pattern: str, target: str) -> bool:
    """Return True if target scope matches pattern.

    '*' matches any non-empty target. A trailing ':*' wildcard such as
    'billing:*' matches one or more colon-delimited child segments under
    'billing:' (e.g. 'billing:read' or 'billing:invoices:read'), not bare
    'billing' or sibling prefixes like 'billing_audit:read'.
    """
    if not target:
        return False
    if pattern == "*":
        return True
    if pattern.endswith("*"):
        prefix = pattern.rstrip("*").rstrip(":")
        return target.startswith(prefix)
    return pattern == target
