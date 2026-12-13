"""Double-entry account ledger supporting deposits, fee transfers, and reversals."""
from typing import Any, Dict, List, Tuple

from fees import split_fee
from money import AmountLike, to_cents


class Ledger:
    """Tracks account balances and immutable double-entry postings in integer cents."""

    def __init__(self) -> None:
        self._balances: Dict[str, int] = {}
        self.entries: List[Tuple[str, int]] = []
        self._transactions: Dict[str, Dict[str, Any]] = {}
        self._next_id = 1

    def balance(self, account: str) -> int:
        """Return current balance in cents for account."""
        return self._balances.get(account, 0)

    def _post(self, account: str, delta_cents: int) -> None:
        self._balances[account] = self._balances.get(account, 0) + delta_cents
        self.entries.append((account, delta_cents))

    def deposit(self, account: str, dollars: AmountLike) -> int:
        """Deposit dollars from external funding into account and return cents credited."""
        cents = to_cents(dollars)
        if cents <= 0:
            raise ValueError("deposit amount must be positive")
        self._post("external", -cents)
        self._post(account, cents)
        return cents

    def transfer(
        self, sender: str, recipient: str, dollars: AmountLike, fee_bps: int = 0
    ) -> str:
        """Transfer dollars from sender to recipient with a basis-point platform fee."""
        gross_cents = to_cents(dollars)
        if gross_cents <= 0:
            raise ValueError("transfer amount must be positive")
        if self.balance(sender) < gross_cents:
            raise ValueError(f"insufficient funds in {sender}")

        net_cents, fee_cents = split_fee(gross_cents, fee_bps)
        self._post(sender, -gross_cents)
        self._post(recipient, net_cents)
        if fee_cents > 0:
            self._post("fees", fee_cents)

        tx_id = f"tx-{self._next_id:04d}"
        self._next_id += 1
        self._transactions[tx_id] = {
            "sender": sender,
            "recipient": recipient,
            "gross_cents": gross_cents,
            "net_cents": net_cents,
            "fee_cents": fee_cents,
            "fee_bps": fee_bps,
            "reversed": False,
        }
        return tx_id

    def reverse_transfer(self, tx_id: str) -> None:
        """Reverse a previously posted transfer, restoring all affected accounts."""
        if tx_id not in self._transactions:
            raise KeyError(f"unknown transaction: {tx_id}")
        tx = self._transactions[tx_id]
        if tx["reversed"]:
            raise ValueError(f"transaction already reversed: {tx_id}")

        net_cents = int(tx["net_cents"])
        _, rev_fee = split_fee(net_cents, int(tx["fee_bps"]))
        refund_cents = net_cents + rev_fee

        self._post(str(tx["recipient"]), -net_cents)
        if rev_fee > 0:
            self._post("fees", -rev_fee)
        self._post(str(tx["sender"]), refund_cents)
        tx["reversed"] = True
