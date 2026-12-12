"""Basis-point fee calculation utilities."""
from typing import Tuple


def split_fee(gross_cents: int, fee_bps: int) -> Tuple[int, int]:
    """Split gross_cents into (net_cents, fee_cents).

    The platform fee is the integer floor of gross_cents * fee_bps / 10000,
    and net_cents receives the remaining cents so net_cents + fee_cents == gross_cents.
    """
    if gross_cents < 0:
        raise ValueError("gross_cents must be non-negative")
    if not 0 <= fee_bps <= 10000:
        raise ValueError("fee_bps must be between 0 and 10000")
    rate = fee_bps / 10000.0
    fee_cents = int(gross_cents * rate)
    net_cents = int(gross_cents * (1.0 - rate))
    return net_cents, fee_cents
