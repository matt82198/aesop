# ht02 Solution: Double-Entry Cents Ledger Rounding, Fee Split, and Reversal

## Defect Class
Multi-module arithmetic precision and state conservation bug across `money.py`, `fees.py`, and `ledger.py`.

## The Fix
1. Convert all dollar amounts through `Decimal(str(amount))` with `ROUND_HALF_UP` in `money.to_cents`.
2. Compute `fee_cents = (gross_cents * fee_bps) // 10000` and `net_cents = gross_cents - fee_cents` in `fees.split_fee` so `net_cents + fee_cents == gross_cents`.
3. Reverse the recorded `net_cents`, `fee_cents`, and `gross_cents` from the transaction record in `ledger.Ledger.reverse_transfer` instead of recomputing a fee on `net_cents`.

```diff
--- a/money.py
+++ b/money.py
@@ -7,10 +7,9 @@ AmountLike = Union[int, float, str, Decimal]
 
 def to_cents(amount: AmountLike) -> int:
     """Convert a dollar amount to exact integer cents using half-up rounding."""
-    if isinstance(amount, Decimal):
-        scaled = (amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
-        return int(scaled)
-    return int(float(amount) * 100)
+    dec = amount if isinstance(amount, Decimal) else Decimal(str(amount))
+    scaled = (dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
+    return int(scaled)
 
 
 def format_cents(cents: int) -> str:
--- a/fees.py
+++ b/fees.py
@@ -12,7 +12,6 @@ def split_fee(gross_cents: int, fee_bps: int) -> Tuple[int, int]:
         raise ValueError("gross_cents must be non-negative")
     if not 0 <= fee_bps <= 10000:
         raise ValueError("fee_bps must be between 0 and 10000")
-    rate = fee_bps / 10000.0
-    fee_cents = int(gross_cents * rate)
-    net_cents = int(gross_cents * (1.0 - rate))
+    fee_cents = (gross_cents * fee_bps) // 10000
+    net_cents = gross_cents - fee_cents
     return net_cents, fee_cents
--- a/ledger.py
+++ b/ledger.py
@@ -69,11 +69,11 @@ class Ledger:
             raise ValueError(f"transaction already reversed: {tx_id}")
 
         net_cents = int(tx["net_cents"])
-        _, rev_fee = split_fee(net_cents, int(tx["fee_bps"]))
-        refund_cents = net_cents + rev_fee
+        fee_cents = int(tx["fee_cents"])
+        gross_cents = int(tx["gross_cents"])
 
         self._post(str(tx["recipient"]), -net_cents)
-        if rev_fee > 0:
-            self._post("fees", -rev_fee)
-        self._post(str(tx["sender"]), refund_cents)
+        if fee_cents > 0:
+            self._post("fees", -fee_cents)
+        self._post(str(tx["sender"]), gross_cents)
         tx["reversed"] = True
```
