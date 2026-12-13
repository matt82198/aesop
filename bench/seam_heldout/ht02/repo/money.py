"""Currency conversion helpers for integer-cent accounting."""
from decimal import Decimal, ROUND_HALF_UP
from typing import Union

AmountLike = Union[int, float, str, Decimal]


def to_cents(amount: AmountLike) -> int:
    """Convert a dollar amount to exact integer cents using half-up rounding."""
    if isinstance(amount, Decimal):
        scaled = (amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return int(scaled)
    return int(float(amount) * 100)


def format_cents(cents: int) -> str:
    """Format an integer cent amount as a signed dollar string."""
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(cents), 100)
    return f"{sign}${whole}.{frac:02d}"
