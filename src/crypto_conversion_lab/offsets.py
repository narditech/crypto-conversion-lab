"""Lazy global price/fee adjustments.

The desk occasionally needs to shift *every* quote at once: widen spreads
during volatility, pass through a fee change, apply a promotional discount.
Rewriting every stored quote/order to do that is O(n) and, worse, mutates
history that should stay auditable.

Instead we keep one integer offset (basis points) next to the base prices.
Adjusting the whole book is a single integer addition: O(1) time, O(1)
memory, zero rows rewritten. A price is only *materialized* when a new
quote is created, by folding the offset into the base price at that moment.
Quotes already issued keep the rate they were issued at — the offset never
reaches back into stored rows.

This is the same idea as lazy propagation in segment trees, reduced to the
one-dimensional case a pricing desk actually needs.
"""
from __future__ import annotations

from decimal import Decimal

BPS = Decimal(10_000)


class OffsetBook:
    """Base prices plus a lazy global offset, in basis points.

    >>> book = OffsetBook({"BTC": Decimal("97000"), "USDT": Decimal("1")})
    >>> book.materialize("BTC")
    Decimal('97000')
    >>> book.apply_global_adjustment(50)   # +0.50% on everything, O(1)
    >>> book.materialize("BTC")
    Decimal('97485.0000')
    """

    __slots__ = ("_base", "_offset_bps", "_fee_bps", "_fee_offset_bps", "adjustments")

    def __init__(self, base_prices: dict[str, Decimal], fee_bps: int = 25) -> None:
        self._base = dict(base_prices)
        self._offset_bps = 0
        self._fee_bps = fee_bps
        self._fee_offset_bps = 0
        # Counts adjustment operations so tests can prove no per-quote work
        # happens: one adjustment == one increment, regardless of book size.
        self.adjustments = 0

    # -- O(1) global adjustments -------------------------------------------
    def apply_global_adjustment(self, delta_bps: int) -> int:
        """Shift every materialized price by ``delta_bps``. O(1).

        A book at or below -100% has zero or negative prices, so it is refused.
        """
        if self._offset_bps + delta_bps <= -BPS:
            raise ValueError("price offset must stay above -10000 bps")
        self._offset_bps += delta_bps
        self.adjustments += 1
        return self._offset_bps

    def apply_fee_adjustment(self, delta_bps: int) -> int:
        """Shift the desk fee for every future quote. O(1).

        A fee of 100% or more would quote a zero or negative payout, so it is
        refused. Below zero the effective fee is floored, not refused.
        """
        if self._fee_bps + self._fee_offset_bps + delta_bps >= BPS:
            raise ValueError("fee must stay below 10000 bps")
        self._fee_offset_bps += delta_bps
        self.adjustments += 1
        return self.effective_fee_bps

    # -- materialization (only when a quote is created) ---------------------
    @property
    def offset_bps(self) -> int:
        return self._offset_bps

    @property
    def effective_fee_bps(self) -> int:
        return max(0, self._fee_bps + self._fee_offset_bps)

    def base_price(self, asset: str) -> Decimal:
        return self._base[asset]

    def materialize(self, asset: str) -> Decimal:
        """Current price of one unit of ``asset`` in USD, offset applied."""
        factor = Decimal(1) + Decimal(self._offset_bps) / BPS
        return self._base[asset] * factor

    def rate(self, from_asset: str, to_asset: str) -> Decimal:
        """Units of ``to_asset`` per unit of ``from_asset``, before fees.

        Note the offset cancels in a same-book ratio — by design: a global
        shift moves the whole book against the outside world (fiat on/off
        ramps, reporting), it does not distort internal crosses. The fee
        offset is what changes what the client actually receives.
        """
        return self.materialize(from_asset) / self.materialize(to_asset)
