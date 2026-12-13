"""Visible reproduction test for ledger rounding, fee conservation, and reversal."""
from ledger import Ledger
from statement import trial_balance_discrepancy


class TestLedgerRepro:
    """Reproduces cent loss on deposit, fee transfer imbalance, and reversal drift."""

    def test_deposit_transfer_and_reversal_conserve_cents(self) -> None:
        ledger = Ledger()
        ledger.deposit("alice", 19.99)
        tx_id = ledger.transfer("alice", "bob", 10.01, fee_bps=250)

        assert trial_balance_discrepancy(ledger) == 0

        ledger.reverse_transfer(tx_id)
        assert ledger.balance("alice") == 1999
        assert ledger.balance("bob") == 0
        assert ledger.balance("fees") == 0
        assert trial_balance_discrepancy(ledger) == 0
