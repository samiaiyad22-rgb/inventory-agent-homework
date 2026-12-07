import json
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase
from uuid import uuid4

import httpx
from inventory_agent.calculations import Offer, eoq, quantity_candidates, stockout_gaps
from inventory_agent.service import InventoryService
from inventory_agent.tools import build_tools
from pydantic import ValidationError
from supabase import ClientOptions, create_client

D = Decimal


def offer(sku, price, *, supplier="desk", pack=10, moq=50, lead=4, effective=None,
          fee="20", shipping="30", free="600", minimum="100", breaks=()):
    return {
        "sku": sku, "unit_price": price, "pack": pack, "moq": moq, "lead_days": lead,
        "effective_lead_days": lead if effective is None else effective,
        "supplier": {
            "supplier_id": supplier, "name": supplier.title(), "ordering_fee": fee, "shipping_fee": shipping,
            "free_shipping_at": free, "minimum_merchandise": minimum,
        },
        "price_breaks": [{"minimum_quantity": quantity, "unit_price": unit_price}
                         for quantity, unit_price in breaks],
    }


class FakeClient:
    def __init__(self):
        self.run = str(uuid4())
        self.order = str(uuid4())
        self.calls = []
        self.sales = {}
        self.snapshot = {
            "state": {"simulated_date": "2026-03-01", "deadline": "2026-03-15", "budget": "20000.00",
                      "scenario": "consolidation"},
            "committed": "0.00", "reserved_by_sku": {}, "scheduled_receipts": [],
            "supplier_message": {"scenario": "consolidation", "body": "Combine lines to reduce fees."},
            "stock": [], "offers": [],
        }

    def set_stock(self, *items):
        self.snapshot["stock"] = [
            {"sku": sku, "on_hand": on_hand, "on_order": 0, "safety_stock": 0, "cumulative_cap": cap}
            for sku, on_hand, cap in items
        ]

    def constant_sales(self, sku, units):
        self.sales[sku] = [{"sale_date": (date(2026, 3, 1) - timedelta(days=offset)).isoformat(),
                            "units": units, "annotation": None}
                           for offset in range(1, 91)]

    def rpc(self, name, params):
        self.calls.append((name, params))
        data = {
            "inventory_planning_state": self.snapshot,
            "inventory_sales": self.sales.get(params.get("p_sku"), []),
            "inventory_create_draft": self.order,
            "inventory_send_order": self.order,
            "inventory_record_decision": self.order,
        }[name]
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=data))


class InventoryServiceTests(TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.service = InventoryService(self.client, self.client.run)
        self.client.set_stock(("pens", 160, 1000), ("notebooks", 80, 700), ("markers", 60, 600))
        self.client.snapshot["offers"] = [
            offer("pens", "1", breaks=((500, ".95"),)), offer("notebooks", "3"), offer("markers", "2")
        ]

    def test_eoq_formula(self):
        self.assertEqual(eoq(D("1000"), D("10"), D("2")), D("100"))

    def test_rounded_eoq_evaluates_both_pack_neighbors(self):
        item = Offer.from_row(offer("pens", "2", fee="10.8", shipping="0", free="0", minimum="0"))
        candidates = quantity_candidates(item, D(1000), D(1))
        self.assertEqual(candidates[0]["quantity"], 100)
        self.assertIn(110, {row["quantity"] for row in candidates})

    def test_candidates_include_break_shipping_and_supplier_minimum(self):
        item = Offer.from_row(self.client.snapshot["offers"][0])
        candidates = {row["quantity"]: row for row in quantity_candidates(item, D("10000"), D(".25"))}
        self.assertEqual(candidates[100]["unit_price"], D("1"))
        self.assertEqual(candidates[500]["unit_price"], D(".95"))
        self.assertEqual(candidates[630]["shipping"], D("30"))
        self.assertEqual(candidates[640]["shipping"], D("0"))
        self.assertNotIn(50, candidates)

    def test_zero_demand(self):
        self.assertEqual(eoq(D(0), D(10), D(0)), 0)
        self.assertEqual(self.service.calculate_eoq("pens", "desk", D(".25"))["quantity"], 0)
        self.assertIsNone(self.service.predict_stockout("pens")["first_stockout"])

    def test_annotated_exclusion_removes_daily_aggregate_with_unchanged_denominator(self):
        self.client.sales["pens"] = [
            {"sale_date": "2026-02-14", "units": 990, "annotation": "900 extra"},
            {"sale_date": "2026-02-13", "units": 90, "annotation": None},
            {"sale_date": "2025-12-01", "units": 90, "annotation": "boundary"},
            {"sale_date": "2025-11-30", "units": 900, "annotation": "old"},
            {"sale_date": "2026-03-01", "units": 900, "annotation": "today"},
        ]
        excluded = self.service.estimate_demand("pens", ["pens:2026-02-14"])
        self.assertEqual((excluded["daily"], excluded["annual"], excluded["days"]), (D("2"), D("730"), 90))
        self.assertEqual(self.service.estimate_demand("pens")["daily"], 13)
        for bad in ("pens:2026-02-13", "pens:2025-11-30", "pens:2026-03-01", "markers:2026-02-14"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "annotated"):
                self.service.estimate_demand("pens", [bad])

    def test_consolidated_cost_and_invalid_quantities(self):
        lines = [{"sku": sku, "quantity": 100} for sku in ("pens", "notebooks", "markers")]
        combined = self.service.order_total_cost("desk", lines)
        self.assertEqual(combined["total"], "620.00")
        separate = sum(D(self.service.order_total_cost("desk", [line])["total"]) for line in lines)
        self.assertEqual(separate, D("750.00"))
        for invalid in (100.5, 100.0, True, "100", -1, 0, 99, 40, 50, 2147483648):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.service.order_total_cost("desk", [{"sku": "pens", "quantity": invalid}])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.service.order_total_cost("desk", [lines[0], lines[0]])

    def test_scheduled_receipts_and_reorder_position(self):
        self.client.constant_sales("pens", 20)
        self.client.set_stock(("pens", 40, 1000))
        self.client.snapshot["stock"][0]["on_order"] = 60
        self.client.snapshot["scheduled_receipts"] = [{"sku": "pens", "due_on": "2026-03-03", "quantity": 60}]
        self.assertEqual(self.service.reorder_point("pens", "desk")["inventory_position"], 100)
        self.assertEqual(self.service.reorder_point("pens", "desk")["reorder_point"], D(80))
        self.assertEqual(self.service.predict_stockout("pens")["first_stockout"], "2026-03-06")
        self.assertEqual(stockout_gaps(0, D(0), date(2026, 3, 1), []), [])

    def test_disruption_switches_supplier_preserving_master_lead(self):
        self.client.set_stock(("paper", 160, 1200))
        self.client.constant_sales("paper", 20)
        self.client.snapshot["offers"] = [
            offer("paper", "5", supplier="north", lead=2, effective=21, minimum="0"),
            offer("paper", "5.60", supplier="west", lead=3, minimum="0"),
        ]
        self.client.snapshot["supplier_message"]["scenario"] = "disruption"
        plan = self.service.plan_orders()
        self.assertEqual(plan["orders"][0]["supplier_id"], "west")
        self.assertEqual(self.service.get_supplier_options("paper")[0]["master_lead_days"], 2)
        self.assertEqual(self.service.get_supplier_options("paper")[0]["analysis_lead_days"], 21)

    def test_planner_reports_gap_and_respects_cumulative_reservations(self):
        self.client.set_stock(("paper", 20, 1200))
        self.client.constant_sales("paper", 20)
        self.client.snapshot["offers"] = [offer("paper", "5", lead=3, minimum="0")]
        self.client.snapshot["reserved_by_sku"] = {"paper": 1100}
        plan = self.service.plan_orders()
        self.assertLessEqual(plan["orders"][0]["lines"][0]["quantity"], 100)
        self.assertEqual(plan["priorities"][0]["remaining_gaps"][0]["start"], "2026-03-02")
        self.assertEqual(plan["priorities"][0]["remaining_gaps"][0]["end"], "2026-03-03")
        self.client.snapshot["reserved_by_sku"]["paper"] = 1200
        self.assertEqual(self.service.plan_orders()["orders"], [])

    def test_budget_plan_can_shrink_in_whole_packs(self):
        self.client.set_stock(("toner", 12, 100), ("chairs", 5, 50))
        self.client.constant_sales("toner", 8)
        self.client.constant_sales("chairs", 4)
        self.client.snapshot["committed"] = "1000.00"
        tech = {"supplier": "tech", "pack": 5, "fee": "30", "shipping": "60", "free": "5000", "minimum": "200"}
        self.client.snapshot["offers"] = [
            offer("toner", "120", moq=20, lead=5, breaks=((100, "114"),), **tech),
            offer("chairs", "180", moq=10, lead=6, breaks=((50, "171"),), **tech),
        ]
        plan = self.service.plan_orders()
        self.assertGreater(D(plan["planned_total"]), 0)
        self.assertLessEqual(D(plan["planned_total"]), D("19000.00"))
        self.assertEqual(plan["priorities"][0]["sku"], "chairs")
        lines = {line["sku"]: line["quantity"] for order in plan["orders"] for line in order["lines"]}
        self.assertEqual(lines["chairs"], 50)
        self.assertLess(lines["toner"], 100)
        self.assertEqual(lines["toner"] % 5, 0)
        self.assertEqual(len(plan["orders"]), 1)

    def test_structured_tools_bind_run_and_only_call_narrow_writes(self):
        tools = {item.name: item for item in build_tools(self.service)}
        self.assertEqual(len(tools), 14)
        self.assertFalse({"receive_due", "reset_scenario"} & tools.keys())
        draft = tools["create_purchase_order"]
        arguments = {"supplier_id": "desk", "request_key": "stable", "lines": [{"sku": "pens", "quantity": 100}]}
        for forbidden in ("sql", "client_key", "budget", "quantity_cap", "run_id"):
            with self.subTest(forbidden=forbidden), self.assertRaises(ValidationError):
                draft.invoke(arguments | {forbidden: "ignored"})
        with self.assertRaises(ValidationError):
            draft.invoke(arguments | {"lines": [{"sku": "pens", "quantity": 100.5}]})
        self.assertEqual(draft.invoke(arguments)["order_id"], self.client.order)
        tools["send_purchase_order"].invoke({"order_id": self.client.order})
        tools["log_decision"].invoke({"decision": "Replenish only the requested SKU."})
        self.assertEqual([name for name, _ in self.client.calls],
                         ["inventory_create_draft", "inventory_send_order", "inventory_record_decision"])
        self.assertEqual(self.client.calls[0][1]["p_run_id"], self.client.run)
        self.assertEqual(self.client.calls[0][1]["p_lines"], arguments["lines"])

    def test_supabase_client_serializes_rpc_requests_and_scalar_results(self):
        def respond(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/rest/v1/rpc/inventory_create_draft")
            self.assertEqual(json.loads(request.content), {
                "p_run_id": self.client.run, "p_supplier_id": "desk", "p_request_key": "stable",
                "p_lines": [{"sku": "pens", "quantity": 100}],
            })
            return httpx.Response(200, json=self.client.order)

        with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
            client = create_client("https://test.invalid", "fixture-key", options=ClientOptions(
                httpx_client=transport, auto_refresh_token=False, persist_session=False,
            ))
            service = InventoryService(client, self.client.run)
            self.assertEqual(
                service.create_purchase_order("desk", "stable", [{"sku": "pens", "quantity": 100}]),
                {"order_id": self.client.order, "request_key": "stable"},
            )

    def paper_deadline_fixture(self, on_hand, moq=100):
        self.client.set_stock(("paper", on_hand, 1200))
        self.client.snapshot["stock"][0]["safety_stock"] = 40
        self.client.constant_sales("paper", 20)
        self.client.snapshot["offers"] = [
            offer("paper", "5", supplier="north", lead=2, effective=21, pack=20, moq=100,
                  fee="15", shipping="25", free="1000", minimum="50", breaks=((500, "4.80"),)),
            offer("paper", "5.60", supplier="west", lead=3, pack=20, moq=moq,
                  fee="25", shipping="20", free="800", minimum="50"),
        ]
        self.client.snapshot["supplier_message"]["scenario"] = "disruption"

    def schedule_paper(self, due_date):
        self.client.snapshot["stock"][0]["on_order"] = 200
        self.client.snapshot["scheduled_receipts"] = [{"sku": "paper", "due_on": due_date, "quantity": 200}]

    def test_late_paper_receipt_does_not_hide_reorder_point(self):
        self.paper_deadline_fixture(80)
        self.schedule_paper("2026-03-12")
        result = self.service.reorder_point("paper", "west")
        self.assertEqual(result["first_stockout"], "2026-03-05")
        self.assertEqual(result["inventory_position"], 80)
        self.assertEqual(result["reorder_point"], 100)
        self.assertTrue(result["below_or_at_point"])
        self.assertEqual(result["scheduled_units_by_lead_date"], 0)

    def test_reorder_flags_shortage_even_when_receipt_arrives_by_lead_date(self):
        self.paper_deadline_fixture(20)
        self.schedule_paper("2026-03-04")
        result = self.service.reorder_point("paper", "west")
        self.assertEqual(result["inventory_position"], 220)
        self.assertTrue(result["below_or_at_point"])
        self.assertEqual(result["gaps_before_lead_date"], [
            {"start": "2026-03-02", "end": "2026-03-03", "unmet_units": "40"}
        ])

    def test_deadline_warning_with_march_12_or_post_deadline_receipt(self):
        self.paper_deadline_fixture(160)
        self.client.snapshot["committed"] = "19700.00"
        for due, scheduled, unmet in (("2026-03-12", 200, "60"), ("2026-03-16", 0, "140")):
            with self.subTest(due=due):
                self.schedule_paper(due)
                result = self.service.plan_orders()
                [paper] = result["priorities"]
                self.assertEqual(result["budget_available"], "300.00")
                self.assertEqual(paper["scheduled_units_by_deadline"], scheduled)
                self.assertEqual(paper["deadline_unmet_units"], unmet)
                self.assertEqual(paper["remaining_gaps"][0]["start"], "2026-03-09")
                self.assertIn("covers less than deadline needs", result["warnings"][0])

    def test_budget_limited_quantity_does_not_retroactively_cover_deadline(self):
        self.paper_deadline_fixture(160, moq=20)
        self.schedule_paper("2026-03-12")
        self.client.snapshot["committed"] = "19700.00"
        result = self.service.plan_orders()
        [paper] = result["priorities"]
        self.assertEqual(paper["planned_quantity"], 40)
        self.assertEqual(paper["deadline_unmet_units"], "20")
        self.assertIn("covers less than deadline needs", result["warnings"][0])

    def test_order_listing_exposes_current_remaining_budget(self):
        self.client.snapshot["committed"] = "2937.00"
        self.client.rpc = lambda name, params: SimpleNamespace(execute=lambda: SimpleNamespace(
            data=self.client.snapshot if name == "inventory_planning_state" else []
        ))
        tool = next(tool for tool in build_tools(self.service) if tool.name == "list_inventory")
        result = tool.invoke({"include_orders": True})
        self.assertEqual(result["remaining_budget"], "17063.00")
        self.assertEqual(result["scenario"], "consolidation")

    def test_decision_logging_requires_valid_audit_id_and_surfaces_safe_error(self):
        from inventory_agent.service import DecisionLogError

        with self.assertRaisesRegex(DecisionLogError, "1–4,000"):
            self.service.log_decision("   ")
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.service.log_decision("  Authorized decision  "), {"decision_id": self.client.order})
        self.assertEqual(self.client.calls[-1][1]["p_decision"], "Authorized decision")
        self.client.order = None
        with self.assertRaisesRegex(DecisionLogError, "no valid audit ID"):
            self.service.log_decision("Unconfirmed response")

        class ApiError(Exception):
            code = "PGRST202"

        def fail(*_):
            raise ApiError("raw provider detail")

        self.client.rpc = fail
        with self.assertRaisesRegex(DecisionLogError, "schema cache") as error:
            self.service.log_decision("Record decision")
        self.assertNotIn("raw provider detail", str(error.exception))
