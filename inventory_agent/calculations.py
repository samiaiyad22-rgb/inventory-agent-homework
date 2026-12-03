"""Decimal demand, replenishment and delivered-cost calculations."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP

ZERO = Decimal(0)
CENT = Decimal("0.01")


def decimal(value: object) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Expected a finite, nonnegative number") from None
    if not number.is_finite() or number < 0:
        raise ValueError("Expected a finite, nonnegative number")
    return number


def money(value: Decimal) -> str:
    return format(value.quantize(CENT, rounding=ROUND_HALF_UP), ".2f")


def pack_up(units: Decimal | int, pack: int) -> int:
    return int((Decimal(units) / pack).to_integral_value(rounding=ROUND_CEILING)) * pack


def pack_down(units: Decimal | int, pack: int) -> int:
    return int((Decimal(units) / pack).to_integral_value(rounding=ROUND_FLOOR)) * pack


def eoq(annual_demand: Decimal, order_cost: Decimal, holding_cost: Decimal) -> Decimal:
    if annual_demand == 0:
        return ZERO
    if holding_cost <= 0:
        raise ValueError("Unit holding cost must be positive when demand is positive")
    return (2 * annual_demand * order_cost / holding_cost).sqrt()


@dataclass(frozen=True)
class Supplier:
    supplier_id: str
    ordering_fee: Decimal
    shipping_fee: Decimal
    free_shipping_at: Decimal
    minimum_merchandise: Decimal

    @classmethod
    def from_row(cls, row: dict) -> "Supplier":
        return cls(
            row["supplier_id"], decimal(row["ordering_fee"]), decimal(row["shipping_fee"]),
            decimal(row["free_shipping_at"]), decimal(row["minimum_merchandise"]),
        )

    def shipping(self, merchandise: Decimal) -> Decimal:
        return self.shipping_fee if merchandise < self.free_shipping_at else ZERO


@dataclass(frozen=True)
class Offer:
    sku: str
    supplier: Supplier
    base_price: Decimal
    pack: int
    moq: int
    lead_days: int
    effective_lead_days: int
    breaks: tuple[tuple[int, Decimal], ...]

    @classmethod
    def from_row(cls, row: dict) -> "Offer":
        return cls(
            row["sku"], Supplier.from_row(row["supplier"]), decimal(row["unit_price"]),
            row["pack"], row["moq"], row["lead_days"], row["effective_lead_days"],
            tuple(sorted((item["minimum_quantity"], decimal(item["unit_price"]))
                         for item in row["price_breaks"])),
        )

    def price(self, quantity: int) -> Decimal:
        return next((price for threshold, price in reversed(self.breaks) if quantity >= threshold),
                    self.base_price)

    def validate(self, quantity: int) -> None:
        if type(quantity) is not int or quantity < self.moq or quantity % self.pack:
            raise ValueError(f"{self.sku} requires whole quantities in packs of {self.pack}, MOQ {self.moq}")


@dataclass(frozen=True)
class Basket:
    merchandise: Decimal
    ordering_fee: Decimal
    shipping: Decimal

    @property
    def total(self) -> Decimal:
        return self.merchandise + self.ordering_fee + self.shipping

    def display(self) -> dict[str, str]:
        return {name: money(getattr(self, name))
                for name in ("merchandise", "ordering_fee", "shipping", "total")}


def basket_cost(lines: list[tuple[Offer, int]]) -> Basket:
    if not lines:
        raise ValueError("A basket needs at least one line")
    supplier = lines[0][0].supplier
    seen = set()
    merchandise = ZERO
    for offer, quantity in lines:
        if offer.supplier.supplier_id != supplier.supplier_id or offer.sku in seen:
            raise ValueError("Use one supplier and one line per SKU")
        offer.validate(quantity)
        seen.add(offer.sku)
        merchandise += quantity * offer.price(quantity)
    if merchandise < supplier.minimum_merchandise:
        raise ValueError("Supplier merchandise minimum is unmet")
    return Basket(merchandise, supplier.ordering_fee, supplier.shipping(merchandise))


def quantity_candidates(offer: Offer, annual: Decimal, holding_rate: Decimal,
                        cap: int | None = None) -> list[dict]:
    """Evaluate both sides of EOQs and cost discontinuities in every price band."""
    if not annual:
        return []
    if holding_rate <= 0:
        raise ValueError("Holding rate must be positive")
    supplier = offer.supplier
    tiers = [(1, offer.base_price), *offer.breaks]
    candidates: dict[int, dict] = {}
    for index, (threshold, price) in enumerate(tiers):
        if price <= 0:
            raise ValueError("EOQ needs a positive applicable price")
        lower = pack_up(max(offer.moq, threshold, supplier.minimum_merchandise / price), offer.pack)
        upper = pack_down(tiers[index + 1][0] - 1, offer.pack) if index + 1 < len(tiers) else None
        if cap is not None:
            upper = min(upper, pack_down(cap, offer.pack)) if upper is not None else pack_down(cap, offer.pack)
        if upper is not None and upper < lower:
            continue

        free_at = pack_up(supplier.free_shipping_at / price, offer.pack)
        for shipping, band_lower, band_upper in (
            (supplier.shipping_fee, lower, min(upper, free_at - offer.pack)
             if upper is not None else free_at - offer.pack),
            (ZERO, max(lower, free_at), upper),
        ):
            if band_upper is not None and band_upper < band_lower:
                continue
            raw = eoq(annual, supplier.ordering_fee + shipping, price * holding_rate)
            quantities = {band_lower, pack_down(raw, offer.pack), pack_up(raw, offer.pack)}
            if band_upper is not None:
                quantities.add(band_upper)
            for quantity in sorted(quantities):
                if quantity < band_lower or (band_upper is not None and quantity > band_upper):
                    continue
                annual_cost = (annual * price + annual / quantity * (supplier.ordering_fee + shipping)
                               + Decimal(quantity) / 2 * price * holding_rate)
                candidates[quantity] = {
                    "quantity": quantity, "unit_price": price, "shipping": shipping,
                    "annual_cost": annual_cost, "unrounded_eoq": raw,
                }
    return sorted(candidates.values(), key=lambda item: (item["annual_cost"], item["quantity"]))


@dataclass(frozen=True)
class StockProjection:
    gaps: list[dict]
    ending_stock: Decimal

    @property
    def unmet_units(self) -> Decimal:
        return sum((gap["unmet_units"] for gap in self.gaps), ZERO)


def project_stockout(on_hand: int, daily: Decimal, start: date,
                     receipts: list[tuple[date, int]], days: int = 366) -> StockProjection:
    """Project lost sales and ending stock, crediting receipts before demand on their due day."""
    incoming: defaultdict[date, int] = defaultdict(int)
    for due, units in receipts:
        # An unposted, overdue receipt is forecast at the start of the current day.
        incoming[max(start, due)] += units
    balance = Decimal(on_hand)
    gaps = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        balance += incoming[day]
        unmet = max(ZERO, daily - balance)
        balance = max(ZERO, balance - daily)
        if unmet:
            if gaps and gaps[-1]["end"] == day - timedelta(days=1):
                gaps[-1]["end"] = day
                gaps[-1]["unmet_units"] += unmet
            else:
                gaps.append({"start": day, "end": day, "unmet_units": unmet})
    return StockProjection(gaps, balance)


def stockout_gaps(on_hand: int, daily: Decimal, start: date,
                  receipts: list[tuple[date, int]], days: int = 366) -> list[dict]:
    return project_stockout(on_hand, daily, start, receipts, days).gaps
