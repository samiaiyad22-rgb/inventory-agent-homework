"""Urgency-first planning against the current run's trusted limits."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from .calculations import (
    ZERO, Basket, Offer, basket_cost, decimal, money, pack_down, pack_up,
    quantity_candidates, stockout_gaps,
)


@dataclass(frozen=True)
class PlannedOrder:
    lines: list[tuple[Offer, int]]
    cost: Basket
    arrival: date


def scheduled_for(snapshot: dict, sku: str) -> list[tuple[date, int]]:
    return [(date.fromisoformat(row["due_on"]), row["quantity"])
            for row in snapshot["scheduled_receipts"] if row["sku"] == sku]


def display_gaps(gaps: list[dict]) -> list[dict]:
    return [{"start": item["start"].isoformat(), "end": item["end"].isoformat(),
             "unmet_units": str(item["unmet_units"])} for item in gaps]


def plan(snapshot: dict, demand: dict[str, Decimal], holding_rate: Decimal) -> dict:
    state = snapshot["state"]
    today = date.fromisoformat(state["simulated_date"])
    deadline = date.fromisoformat(state["deadline"])
    horizon = min(366, max(0, (deadline - today).days + 1))
    available = decimal(state["budget"]) - decimal(snapshot["committed"])
    orders: dict[str, PlannedOrder] = {}
    stock = {row["sku"]: row for row in snapshot["stock"]}
    offers = [Offer.from_row(row) for row in snapshot["offers"]]
    receipts = {sku: scheduled_for(snapshot, sku) for sku in demand}

    def gaps(sku: str, proposed: PlannedOrder | None = None) -> list[dict]:
        extra = [(proposed.arrival, quantity) for offer, quantity in proposed.lines
                 if offer.sku == sku] if proposed else []
        return stockout_gaps(stock[sku]["on_hand"], demand[sku], today, receipts[sku] + extra, horizon)

    def shortage(items: list[dict]) -> Decimal:
        return sum((item["unmet_units"] for item in items), ZERO)

    baseline = {sku: gaps(sku) for sku in demand}
    urgent = sorted(
        (sku for sku, items in baseline.items() if items),
        key=lambda sku: (baseline[sku][0]["start"], Decimal(stock[sku]["on_hand"]) / demand[sku], sku),
    )
    dispositions = {}
    for sku in urgent:
        cap = stock[sku]["cumulative_cap"] - snapshot["reserved_by_sku"].get(sku, 0)
        candidates = []
        reasons = set()
        for offer in (item for item in offers if item.sku == sku):
            supplier_id = offer.supplier.supplier_id
            existing = orders.get(supplier_id)
            prior_lines = existing.lines if existing else []
            lead = max(line.effective_lead_days for line, _ in [*prior_lines, (offer, 0)])
            arrival = today + timedelta(days=lead)
            if arrival > deadline or (arrival - today).days >= horizon:
                reasons.add("arrival after planning window")
                continue
            choices = quantity_candidates(offer, demand[sku] * 365, holding_rate, cap)
            if not choices and not existing:
                reasons.add("remaining cap below a feasible order")
                continue
            receipts_by_deadline = sum(units for due, units in receipts[sku] if due <= deadline)
            target = max(
                choices[0]["quantity"] if choices else offer.moq,
                pack_up(shortage(baseline[sku]), offer.pack),
                pack_up(demand[sku] * horizon + stock[sku]["safety_stock"]
                        - stock[sku]["on_hand"] - receipts_by_deadline, offer.pack),
            )
            largest = min(target, pack_down(cap, offer.pack))
            intermediate_budget = available - sum(
                (order.cost.total for key, order in orders.items() if key != supplier_id), ZERO
            )
            if largest < offer.moq:
                reasons.add("remaining cap below MOQ")
            for quantity in range(largest, offer.moq - 1, -offer.pack):
                lines = [*prior_lines, (offer, quantity)]
                try:
                    cost = basket_cost(lines)
                except ValueError:
                    reasons.add("supplier merchandise minimum")
                    continue
                if cost.total > intermediate_budget:
                    reasons.add("remaining budget")
                    continue
                candidate = PlannedOrder(lines, cost, arrival)
                after = gaps(sku, candidate)
                if shortage(after) >= shortage(baseline[sku]):
                    reasons.add("delivery would not reduce unmet demand within the window")
                    continue
                if existing and any(
                    shortage(gaps(line.sku, candidate)) > shortage(gaps(line.sku, existing))
                    for line, _ in prior_lines
                ):
                    reasons.add("grouping would worsen an earlier priority")
                    continue
                incremental = cost.total - (existing.cost.total if existing else ZERO)
                candidates.append((shortage(after), incremental, arrival, supplier_id, candidate))
                # Shrink from the target only as needed for feasibility.
                break

        if candidates:
            _, _, _, supplier_id, order = min(candidates, key=lambda item: item[:4])
            orders[supplier_id] = order
            dispositions[sku] = {"supplier_id": supplier_id, "reason": "Reduced unmet demand within the window"}
        else:
            dispositions[sku] = {"supplier_id": None, "reason": "; ".join(sorted(reasons)) or "No supplier offer"}

    total = sum((order.cost.total for order in orders.values()), ZERO)
    return {
        "method": "Urgency-first heuristic; no global optimum claimed.",
        "as_of": today.isoformat(),
        "deadline": deadline.isoformat(),
        "budget_available": money(available),
        "planned_total": money(total),
        "budget_after_plan": money(available - total),
        "orders": [
            {"supplier_id": supplier_id, "arrival": order.arrival.isoformat(),
             "lines": [{"sku": offer.sku, "quantity": quantity, "unit_price": money(offer.price(quantity)),
                        "master_lead_days": offer.lead_days, "analysis_lead_days": offer.effective_lead_days}
                       for offer, quantity in order.lines], **order.cost.display()}
            for supplier_id, order in sorted(orders.items())
        ],
        "priorities": [
            {"sku": sku, **dispositions[sku], "baseline_gaps": display_gaps(baseline[sku]),
             "remaining_gaps": display_gaps(gaps(sku, orders.get(dispositions[sku]["supplier_id"])))}
            for sku in urgent
        ],
    }
