"""Oracle tests for double-entry ledger accuracy and conservation."""
import pytest

from fees import split_fee
from ledger import Ledger
from money import to_cents
from statement import account_summary, trial_balance_discrepancy


class TestLedgerOracle:
    """Verifies exact cent conversion, fee conservation, and reversals."""

    def test_float_and_string_to_cents_exact(self) -> None:
        assert to_cents(19.99) == 1999
        assert to_cents(0.29) == 29
        assert to_cents("4.10") == 410
        assert to_cents(1.005) == 101

    def test_fee_split_conserves_cents_across_odd_amounts(self) -> None:
        for gross in (1, 7, 333, 1001, 9999):
            for bps in (0, 15, 250, 333, 1250, 10000):
                net, fee = split_fee(gross, bps)
                assert fee == (gross * bps) // 10000
                assert net + fee == gross

    def test_multiple_transfers_keep_zero_trial_balance(self) -> None:
        ledger = Ledger()
        ledger.deposit("alice", 19.99)
        ledger.deposit("carol", 0.29)
        ledger.transfer("alice", "bob", 3.33, fee_bps=275)
        ledger.transfer("alice", "carol", 5.55, fee_bps=125)
        assert trial_balance_discrepancy(ledger) == 0
        assert account_summary(ledger, "alice")["formatted"] == "$11.11"

    def test_reversal_restores_exact_balances(self) -> None:
        ledger = Ledger()
        ledger.deposit("alice", 19.99)
        tx_id = ledger.transfer("alice", "bob", 10.01, fee_bps=250)
        assert ledger.balance("fees") == 25
        assert ledger.balance("bob") == 976
        assert trial_balance_discrepancy(ledger) == 0

        ledger.reverse_transfer(tx_id)
        assert ledger.balance("alice") == 1999
        assert ledger.balance("bob") == 0
        assert ledger.balance("fees") == 0
        assert trial_balance_discrepancy(ledger) == 0

    def test_double_reversal_rejected(self) -> None:
        ledger = Ledger()
        ledger.deposit("alice", 5.00)
        tx_id = ledger.transfer("alice", "bob", 2.00, fee_bps=500)
        ledger.reverse_transfer(tx_id)
        with pytest.raises(ValueError):
            ledger.reverse_transfer(tx_id)

    def test_insufficient_funds_rejected(self) -> None:
        ledger = Ledger()
        ledger.deposit("alice", 1.00)
        with pytest.raises(ValueError):
            ledger.transfer("alice", "bob", 1.01, fee_bps=100)
