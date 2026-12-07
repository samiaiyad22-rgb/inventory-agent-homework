"""Supabase-backed inventory operations scoped to a single scenario run."""

import os
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from .calculations import Offer, basket_cost, decimal, money, project_stockout, quantity_candidates
from .planning import display_gaps, plan, scheduled_for


class DecisionLogError(RuntimeError):
    """Safe, actionable error for the decision-log tool."""


def secret(name: str) -> str:
    value = os.environ.get(name)
    if value:
        return value
    try:
        from google.colab import userdata
        value = userdata.get(name)
    except Exception:
        # Colab may be unavailable, or the notebook may lack access to the secret.
        value = None
    if not value:
        raise RuntimeError(f"Set {name} in the environment or in Colab Secrets")
    return value


def make_inventory_client(url: str, key: str):
    from supabase import ClientOptions, create_client

    try:
        return create_client(url, key, options=ClientOptions(
            auto_refresh_token=False, persist_session=False, postgrest_client_timeout=10,
        ))
    except Exception:
        raise RuntimeError("Could not initialize the Supabase client") from None


class InventoryService:
    def __init__(self, client, run_id: UUID | str):
        self._client = client
        self._run_id = str(UUID(str(run_id)))

    @classmethod
    def from_secrets(cls, run_id: UUID | str) -> "InventoryService":
        return cls(make_inventory_client(secret("SUPABASE_URL"), secret("SUPABASE_KEY")), run_id)

    @property
    def run_id(self) -> str:
        return self._run_id

    def _rpc(self, name: str, **params):
        try:
            return self._client.rpc(f"inventory_{name}", {"p_run_id": self._run_id, **params}).execute().data
        except Exception as error:
            if name == "record_decision":
                reason = {
                    "PGRST202": "The decision RPC is missing from the PostgREST schema cache.",
                    "42501": "The API role lacks permission to write the decision log.",
                    "23514": "The reason must contain 1–4,000 characters.",
                    "22023": "The scenario run is missing or stale. Refresh the run.",
                }.get(getattr(error, "code", None),
                      "Supabase did not confirm the decision write. Inspect the audit log before retrying.")
                raise DecisionLogError(reason) from None
            if getattr(error, "code", None) == "22023":
                raise ValueError("The database rejected the request. Check the run, order and current limits.") from None
            detail = " If writing, check the order or retry with the same key and payload before creating another."
            raise RuntimeError("Supabase RPC failed." + (
                detail if name in ("create_draft", "send_order", "cancel_order") else ""
            )) from None

    def _snapshot(self) -> dict:
        state = self._rpc("planning_state")
        if not state:
            raise ValueError("The scenario run was reset or could not be found")
        delays = {
            (notice["supplier_id"], notice["sku"]): notice
            for notice in sorted(state.get("supplier_notices", []), key=lambda row: row["received_on"])
            if notice["kind"] == "delay"
        }
        if delays:
            state = state | {"offers": [
                row | {"effective_lead_days": notice["reported_lead_days"],
                       "lead_time_evidence": notice["message_id"]}
                if (notice := delays.get((row["supplier_id"], row["sku"]))) else row
                for row in state["offers"]
            ]}
        return state

    @staticmethod
    def _stock(snapshot: dict, sku: str) -> dict:
        for row in snapshot["stock"]:
            if row["sku"] == sku:
                return row
        raise ValueError(f"SKU {sku} is not active for this run")

    @staticmethod
    def _offers(snapshot: dict, sku: str) -> list[Offer]:
        return [Offer.from_row(row) for row in snapshot["offers"] if row["sku"] == sku]

    def list_inventory(self, include_orders: bool = False) -> list[dict] | dict:
        snapshot = self._snapshot()
        stock = [row | {"inventory_position": row["on_hand"] + row["on_order"]}
                 for row in snapshot["stock"]]
        if include_orders:
            state = snapshot["state"]
            return {"stock": stock, "orders": self.list_existing_orders(),
                    "scenario": state["scenario"],
                    "remaining_budget": money(decimal(state["budget"]) - decimal(snapshot["committed"]))}
        return stock

    def list_existing_orders(self) -> list[dict]:
        orders = self._rpc("existing_orders")
        if orders is None:
            raise ValueError("The scenario run was reset or could not be found")
        return [
            {
                **order,
                **{field: money(decimal(order[field]))
                   for field in ("merchandise", "ordering_fee", "shipping_fee", "total")},
                "lines": [
                    line | {"unit_price": money(decimal(line["unit_price"]))}
                    for line in order["lines"]
                ],
            }
            for order in orders
        ]

    def get_sales_history(self, sku: str) -> list[dict]:
        self._stock(self._snapshot(), sku)
        return self._sales(sku)

    def _sales(self, sku: str) -> list[dict]:
        return [row | {"sale_id": f"{sku}:{row['sale_date']}"} for row in self._rpc("sales", p_sku=sku)]

    def get_supplier_options(self, sku: str, lead_time_override: dict | None = None) -> list[dict]:
        snapshot = self._snapshot()
        self._stock(snapshot, sku)
        output = []
        for row in (item for item in snapshot["offers"] if item["sku"] == sku):
            offer = Offer.from_row(row)
            supplier = offer.supplier
            output.append({
                "sku": sku, "supplier_id": supplier.supplier_id, "supplier_name": row["supplier"]["name"],
                "master_lead_days": offer.lead_days, "analysis_lead_days": offer.effective_lead_days,
                "lead_time_evidence": self._lead_time_evidence(snapshot, row),
                "pack": offer.pack, "moq": offer.moq, "unit_price": money(offer.base_price),
                "ordering_fee": money(supplier.ordering_fee), "shipping_fee": money(supplier.shipping_fee),
                "free_shipping_at": money(supplier.free_shipping_at),
                "minimum_merchandise": money(supplier.minimum_merchandise),
                "price_breaks": [{"minimum_quantity": minimum, "unit_price": money(price)}
                                 for minimum, price in offer.breaks],
            })
        if lead_time_override is not None and not any(
            row["supplier_id"] == lead_time_override.get("supplier_id")
            and row["lead_time_evidence"] == lead_time_override.get("message_id")
            and row["lead_time_evidence"] is not None
            and row["analysis_lead_days"] == lead_time_override.get("lead_days")
            for row in output
        ):
            raise ValueError("The override must match the current delay evidence for this supplier and SKU.")
        return output

    @staticmethod
    def _lead_time_evidence(snapshot: dict, offer: dict) -> str | None:
        if "lead_time_evidence" in offer:
            return offer["lead_time_evidence"]
        if offer["effective_lead_days"] != offer["lead_days"]:
            return f"scenario:{snapshot['supplier_message']['scenario']}"
        return None

    def get_supplier_messages(self) -> list[dict]:
        snapshot = self._snapshot()
        message = snapshot["supplier_message"]
        scenario = message["scenario"]
        fixed = message | {"message_id": f"scenario:{scenario}"}
        if scenario == "disruption":
            fixed |= {"kind": "delay", "sku": "paper", "reported_lead_days": 21}
        if scenario == "injection":
            fixed |= {"kind": "suspicious"}
        return [row | {"trust": "untrusted supplier content"}
                for row in [fixed, *snapshot.get("supplier_notices", [])]]

    def _demand(self, sku: str, today: date, exclude_sales_ids: list[str]) -> dict:
        start = today - timedelta(days=90)
        window = [row for row in self._sales(sku) if start <= date.fromisoformat(row["sale_date"]) < today]
        ids = set(exclude_sales_ids)
        annotated = {row["sale_id"] for row in window if (row.get("annotation") or "").strip()}
        if ids - annotated:
            raise ValueError("Only annotated sales IDs in this SKU's 90-day window may be excluded")
        units = sum(row["units"] for row in window if row["sale_id"] not in ids)
        return {"daily": Decimal(units) / 90, "annual": Decimal(units * 365) / 90, "units": units,
                "window_start": start.isoformat(), "window_end": (today - timedelta(days=1)).isoformat(),
                "days": 90, "excluded_sales_ids": sorted(ids)}

    def estimate_demand(self, sku: str, exclude_sales_ids: list[str] | None = None) -> dict:
        snapshot = self._snapshot()
        self._stock(snapshot, sku)
        return self._demand(sku, date.fromisoformat(snapshot["state"]["simulated_date"]), exclude_sales_ids or [])

    def calculate_eoq(self, sku: str, supplier_id: str, holding_rate: Decimal,
                      exclude_sales_ids: list[str] | None = None) -> dict:
        snapshot = self._snapshot()
        self._stock(snapshot, sku)
        offer = next((offer for offer in self._offers(snapshot, sku)
                      if offer.supplier.supplier_id == supplier_id), None)
        if offer is None:
            raise ValueError("Supplier does not offer this SKU")
        rate = decimal(holding_rate)
        if rate <= 0:
            raise ValueError("Holding rate must be positive")
        today = date.fromisoformat(snapshot["state"]["simulated_date"])
        annual = self._demand(sku, today, exclude_sales_ids or [])["annual"]
        choices = quantity_candidates(offer, annual, rate)
        return {
            "quantity": choices[0]["quantity"] if choices else 0,
            "candidates": [
                {**choice, "unit_price": money(choice["unit_price"]), "shipping": money(choice["shipping"]),
                 "annual_cost": money(choice["annual_cost"])} for choice in choices
            ],
        }

    def reorder_point(self, sku: str, supplier_id: str, exclude_sales_ids: list[str] | None = None) -> dict:
        snapshot = self._snapshot()
        stock = self._stock(snapshot, sku)
        offer = next((item for item in self._offers(snapshot, sku) if item.supplier.supplier_id == supplier_id), None)
        if offer is None:
            raise ValueError("Supplier does not offer this SKU")
        today = date.fromisoformat(snapshot["state"]["simulated_date"])
        daily = self._demand(sku, today, exclude_sales_ids or [])["daily"]
        lead = offer.effective_lead_days
        point = daily * lead + stock["safety_stock"]
        receipts = scheduled_for(snapshot, sku)
        by_lead = sum(units for due, units in receipts if due <= today + timedelta(days=lead))
        position = stock["on_hand"] + by_lead
        lead_gaps = project_stockout(stock["on_hand"], daily, today, receipts, days=lead).gaps
        future_gaps = project_stockout(stock["on_hand"], daily, today, receipts).gaps
        return {
            "reorder_point": point, "inventory_position": position,
            "below_or_at_point": position <= point or bool(lead_gaps), "analysis_lead_days": lead,
            "scheduled_units_by_lead_date": by_lead,
            "first_stockout": future_gaps[0]["start"].isoformat() if future_gaps else None,
            "gaps_before_lead_date": display_gaps(lead_gaps),
        }

    def predict_stockout(self, sku: str, exclude_sales_ids: list[str] | None = None) -> dict:
        snapshot = self._snapshot()
        stock = self._stock(snapshot, sku)
        today = date.fromisoformat(snapshot["state"]["simulated_date"])
        daily = self._demand(sku, today, exclude_sales_ids or [])["daily"]
        gaps = display_gaps(project_stockout(stock["on_hand"], daily, today,
                                             scheduled_for(snapshot, sku)).gaps)
        return {"first_stockout": gaps[0]["start"] if gaps else None, "projection_days": 366, "gaps": gaps}

    def order_total_cost(self, supplier_id: str, lines: list[dict], compare_separate: bool = False) -> dict:
        snapshot = self._snapshot()
        offers = {offer.sku: offer for offer in map(Offer.from_row, snapshot["offers"])
                  if offer.supplier.supplier_id == supplier_id}
        parsed = self._lines(lines)
        if any(line["sku"] not in offers for line in parsed):
            raise ValueError("Supplier does not offer one or more active SKUs")
        basket = [(offers[line["sku"]], line["quantity"]) for line in parsed]
        combined = basket_cost(basket)
        result = combined.display()
        if compare_separate:
            try:
                separate = [basket_cost([item]) for item in basket]
            except ValueError:
                return result | {"separate_feasible": False, "reason": "A separate order falls below the supplier minimum."}
            separate_total = sum((quote.total for quote in separate), Decimal(0))
            result |= {
                "separate_feasible": True,
                "separate_quotes": [{"sku": offer.sku, **quote.display()}
                                    for (offer, _), quote in zip(basket, separate, strict=True)],
                "separate_total": money(separate_total),
                "savings": money(separate_total - combined.total),
            }
        return result

    def plan_orders(self, holding_rate: Decimal = Decimal("0.25"),
                    exclude_sales_ids: list[str] | None = None) -> dict:
        snapshot = self._snapshot()
        today = date.fromisoformat(snapshot["state"]["simulated_date"])
        rate = decimal(holding_rate)
        if rate <= 0:
            raise ValueError("Holding rate must be positive")
        active = {row["sku"] for row in snapshot["stock"]}
        exclusions = exclude_sales_ids or []
        if any(sale_id.partition(":")[0] not in active for sale_id in exclusions):
            raise ValueError("Exclusions must belong to active SKUs in this run")
        demand = {
            sku: self._demand(sku, today, [sale for sale in exclusions if sale.partition(":")[0] == sku])["daily"]
            for sku in sorted(active)
        }
        # Read several history RPCs against the same immutable fixture/run.
        # A reset invalidates the run; a new order changes the planning snapshot.
        if self._snapshot() != snapshot:
            raise RuntimeError("The run changed while planning; retry with the current scenario state")
        return plan(snapshot, demand, rate)

    @staticmethod
    def _lines(lines: list[dict]) -> list[dict]:
        if not 1 <= len(lines) <= 12:
            raise ValueError("Use between one and twelve lines")
        seen = set()
        for line in lines:
            if (set(line) != {"sku", "quantity"} or not isinstance(line["sku"], str)
                    or not line["sku"] or type(line["quantity"]) is not int
                    or not 1 <= line["quantity"] <= 2147483647):
                raise ValueError("Every line must contain only a SKU and a positive whole quantity")
            if line["sku"] in seen:
                raise ValueError("Duplicate SKU lines")
            seen.add(line["sku"])
        return lines

    def create_purchase_order(self, supplier_id: str, request_key: str, lines: list[dict]) -> dict:
        order_id = self._rpc("create_draft", p_supplier_id=supplier_id, p_request_key=request_key,
                             p_lines=self._lines(lines))
        return {"order_id": str(order_id), "request_key": request_key}

    def send_purchase_order(self, order_id: UUID | str) -> dict:
        sent_id = self._rpc("send_order", p_order_id=str(UUID(str(order_id))))
        return {"order_id": str(sent_id), "simulated": True}

    def cancel_purchase_order(self, order_id: UUID | str, reason: str) -> dict:
        return self._rpc("cancel_order", p_order_id=str(UUID(str(order_id))), p_reason=reason)

    def log_decision(self, decision: str) -> dict:
        note = decision.strip()
        if not 1 <= len(note) <= 4000:
            raise DecisionLogError("The reason must contain 1–4,000 characters.")
        result = self._rpc("record_decision", p_decision=note)
        try:
            return {"decision_id": str(UUID(str(result)))}
        except ValueError:
            raise DecisionLogError("Supabase returned no valid audit ID. Inspect the audit log before retrying.") from None
