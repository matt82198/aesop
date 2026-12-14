"""Trial-balance and account statement reporting."""
from typing import Dict

from ledger import Ledger
from money import format_cents


def trial_balance_discrepancy(ledger: Ledger) -> int:
    """Return the net sum of all ledger postings; zero indicates a balanced ledger."""
    return sum(delta for _, delta in ledger.entries)


def account_summary(ledger: Ledger, account: str) -> Dict[str, object]:
    """Return a structured summary for a single ledger account."""
    cents = ledger.balance(account)
    return {
        "account": account,
        "cents": cents,
        "formatted": format_cents(cents),
    }
