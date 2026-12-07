"""Urgency-first planning against the current run's trusted limits."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from .calculations import (
    ZERO, Basket, Offer, basket_cost, decimal, money, pack_down, pack_up,
    quantity_candidates, project_stockout,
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

    def projection(sku: str, proposed: PlannedOrder | None = None, days: int = horizon):
        extra = [(proposed.arrival, quantity) for offer, quantity in proposed.lines
                 if offer.sku == sku] if proposed else []
        return project_stockout(stock[sku]["on_hand"], demand[sku], today, receipts[sku] + extra, days)

    baseline = {sku: projection(sku) for sku in demand}
    urgent = sorted(
        (sku for sku, result in baseline.items() if result.gaps),
        key=lambda sku: (baseline[sku].gaps[0]["start"], Decimal(stock[sku]["on_hand"]) / demand[sku], sku),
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
            coverage = baseline[sku]
            target = max(
                choices[0]["quantity"] if choices else offer.moq,
                pack_up(coverage.unmet_units + max(ZERO, stock[sku]["safety_stock"] - coverage.ending_stock),
                        offer.pack),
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
                after = projection(sku, candidate)
                if after.unmet_units >= baseline[sku].unmet_units:
                    reasons.add("delivery would not reduce unmet demand within the window")
                    continue
                if existing and any(
                    projection(line.sku, candidate).unmet_units > projection(line.sku, existing).unmet_units
                    for line, _ in prior_lines
                ):
                    reasons.add("grouping would worsen an earlier priority")
                    continue
                incremental = cost.total - (existing.cost.total if existing else ZERO)
                candidates.append((after.unmet_units, incremental, arrival, supplier_id, candidate))
                # Shrink from the target only as needed for feasibility.
                break

        if candidates:
            _, _, _, supplier_id, order = min(candidates, key=lambda item: item[:4])
            orders[supplier_id] = order
            dispositions[sku] = {"supplier_id": supplier_id, "reason": "Reduced unmet demand within the window"}
        else:
            dispositions[sku] = {"supplier_id": None, "reason": "; ".join(sorted(reasons)) or "No supplier offer"}

    total = sum((order.cost.total for order in orders.values()), ZERO)
    priorities = []
    warnings = []
    for sku in urgent:
        disposition = dispositions[sku]
        proposed = orders.get(disposition["supplier_id"])
        after = projection(sku, proposed)
        quantity = next((units for offer, units in proposed.lines if offer.sku == sku), 0) if proposed else 0
        before_proposal = (proposed.arrival - today).days if proposed else horizon
        if after.unmet_units:
            warnings.append(
                f"{sku}: Planned quantity ({quantity}) covers less than deadline needs; "
                f"{after.unmet_units.normalize():f} units of demand are projected unmet by {deadline.isoformat()}."
            )
        priorities.append({
            "sku": sku, **disposition, "planned_quantity": quantity,
            "baseline_gaps": display_gaps(baseline[sku].gaps),
            "remaining_gaps": display_gaps(after.gaps),
            "gaps_before_planned_arrival": display_gaps(projection(sku, days=before_proposal).gaps),
            "deadline_unmet_units": str(after.unmet_units),
            "scheduled_units_by_deadline": sum(units for due, units in receipts[sku] if due <= deadline),
        })
    return {
        "method": "Urgency-first heuristic; no global optimum claimed.",
        "as_of": today.isoformat(),
        "deadline": deadline.isoformat(),
        "budget_available": money(available),
        "planned_total": money(total),
        "budget_after_plan": money(available - total),
        "orders": [
            {"supplier_id": supplier_id, "request_key": f"{state['scenario']}:{supplier_id}",
             "arrival": order.arrival.isoformat(),
             "lines": [{"sku": offer.sku, "quantity": quantity, "unit_price": money(offer.price(quantity)),
                        "master_lead_days": offer.lead_days, "analysis_lead_days": offer.effective_lead_days}
                       for offer, quantity in order.lines], **order.cost.display()}
            for supplier_id, order in sorted(orders.items())
        ],
        "priorities": priorities,
        "warnings": warnings,
    }
