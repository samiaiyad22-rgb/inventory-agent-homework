"""Run only against an explicitly supplied empty PostgreSQL test database."""

import os
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from unittest import TestCase, skipUnless

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
ROLES = {"anon": False, "authenticated": False, "service_role": True}


@skipUnless(TEST_DATABASE_URL, "Set TEST_DATABASE_URL to a dedicated empty PostgreSQL test database")
class PostgresIntegrationTests(TestCase):
    @classmethod
    def connect(cls):
        try:
            return psycopg.connect(TEST_DATABASE_URL, connect_timeout=5,
                                   options="-c statement_timeout=8000 -c lock_timeout=6000")
        except psycopg.Error:
            raise RuntimeError("Could not connect to the explicit test database") from None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with cls.connect() as connection:
            nonempty = connection.execute("""
                select exists (
                    select 1 from pg_namespace
                    where nspname !~ '^pg_' and nspname not in ('public','information_schema')
                    union all select 1 from pg_class where relnamespace = 'public'::regnamespace
                    union all select 1 from pg_proc where pronamespace = 'public'::regnamespace
                    union all select 1 from pg_type where typnamespace = 'public'::regnamespace
                    union all select 1 from pg_extension where extname <> 'plpgsql'
                )
            """).fetchone()[0]
            if nonempty:
                raise RuntimeError("TEST_DATABASE_URL must point to a dedicated empty database")
            cls.created_roles = []
            for role, bypass in ROLES.items():
                row = connection.execute("select rolbypassrls from pg_roles where rolname=%s", (role,)).fetchone()
                if row is None:
                    clause = sql.SQL(" BYPASSRLS") if bypass else sql.SQL("")
                    connection.execute(sql.SQL("create role {}").format(sql.Identifier(role)) + clause)
                    cls.created_roles.append(role)
                elif bypass and not row[0]:
                    raise RuntimeError("Test service_role exists without BYPASSRLS")
            for path in sorted((ROOT / "supabase" / "migrations").glob("*.sql")):
                if path.name == "20261203001000_inventory_west_order_fee.sql":
                    legacy_run = connection.execute("select run_id from inventory.demo_state").fetchone()[0]
                    legacy_order = cls.draft(connection, legacy_run, "pre-fee-correction", "west", "paper", 320)
                connection.execute(path.read_text())
                if path.name == "20261203001000_inventory_west_order_fee.sql":
                    cls.existing_order_after_fee_upgrade = connection.execute("""
                        select run_id, ordering_fee, total from inventory.purchase_orders where order_id=%s
                    """, (legacy_order,)).fetchone()
                    cls.legacy_run = legacy_run
                    cls.live_fee_after_upgrade = connection.execute("""
                        select ordering_fee from inventory.suppliers where supplier_id='west'
                    """).fetchone()[0]
        cls.addClassCleanup(cls.cleanup_database)

    @classmethod
    def cleanup_database(cls):
        with cls.connect() as connection:
            connection.execute("drop schema inventory, inventory_checkpoints cascade")
            procedures = connection.execute("""
                select p.proname, pg_get_function_identity_arguments(p.oid)
                from pg_proc as p
                where p.pronamespace='public'::regnamespace and left(p.proname, 10)='inventory_'
            """).fetchall()
            for name, arguments in procedures:
                connection.execute(sql.SQL("drop function public.{}({})").format(
                    sql.Identifier(name), sql.SQL(arguments)))
            for role in cls.created_roles:
                connection.execute(sql.SQL("drop role {}").format(sql.Identifier(role)))

    @staticmethod
    def reset(connection, scenario):
        return connection.execute("select inventory.reset_demo(%s)", (scenario,)).fetchone()[0]

    @staticmethod
    def draft(connection, run, key, supplier, sku, quantity):
        return connection.execute("select public.inventory_create_draft(%s,%s,%s,%s)",
                                  (run, key, supplier, Jsonb([{"sku": sku, "quantity": quantity}]))).fetchone()[0]

    @staticmethod
    def snapshot(connection, run):
        return connection.execute("select public.inventory_planning_state(%s)", (run,)).fetchone()[0]

    def test_task4_disruption_uses_migrated_catalog_and_authoritative_pricing(self):
        from scenario_replay import local_supabase

        from inventory_agent.service import InventoryService

        self.assertEqual(self.live_fee_after_upgrade, Decimal("25.00"))
        self.assertEqual(self.existing_order_after_fee_upgrade,
                         (self.legacy_run, Decimal("10.00"), Decimal("1802.00")))
        with self.connect() as connection:
            run = self.reset(connection, "disruption")
            self.assertEqual(connection.execute(
                "select ordering_fee from inventory.suppliers where supplier_id='west'"
            ).fetchone()[0], Decimal("25.00"))
        with local_supabase(self.connect) as client:
            service = InventoryService(client, run)
            self.assertEqual(service.list_existing_orders(), [])
            [order] = service.plan_orders()["orders"]
            self.assertEqual((order["supplier_id"], order["lines"][0]["quantity"], order["total"]),
                             ("west", 520, "2937.00"))
            lines = [{"sku": "paper", "quantity": 520}]
            self.assertEqual(service.order_total_cost("west", lines)["total"], "2937.00")
            service.create_purchase_order("west", "disruption:west", lines)
            [draft] = service.list_existing_orders()
            self.assertEqual((draft["ordering_fee"], draft["shipping_fee"], draft["total"]),
                             ("25.00", "0.00", "2937.00"))

    def test_stage1_rollback_suite_against_postgresql(self):
        with self.connect() as connection:
            self.reset(connection, "disruption")
        with self.connect() as connection:
            state = connection.execute("select run_id from inventory.demo_state").fetchone()[0]
            connection.rollback()
            connection.execute((ROOT / "supabase" / "tests" / "stage1.sql").read_text())
            self.assertEqual(connection.execute("select run_id from inventory.demo_state").fetchone()[0], state)
            self.assertEqual(connection.execute("select count(*) from inventory.purchase_orders").fetchone()[0], 0)

    def test_write_retry_rollback_and_receipt_projection(self):
        with self.connect() as connection:
            run = self.reset(connection, "disruption")
        with self.connect() as connection:
            connection.execute("set local role service_role")
            rolled_back = self.draft(connection, run, "retry", "west", "paper", 100)
            connection.rollback()
            connection.execute("set local role service_role")
            self.assertEqual(self.snapshot(connection, run)["reserved_by_sku"], {})
            order = self.draft(connection, run, "retry", "west", "paper", 100)
            self.assertNotEqual(order, rolled_back)
            self.assertEqual(order, self.draft(connection, run, "retry", "west", "paper", 100))
            with self.assertRaises(psycopg.errors.InvalidParameterValue), connection.transaction():
                self.draft(connection, run, "retry", "west", "paper", 120)
            before_send = self.snapshot(connection, run)
            self.assertEqual(before_send["scheduled_receipts"], [])
            self.assertEqual(before_send["reserved_by_sku"], {"paper": 100})
            for _ in range(2):
                self.assertEqual(connection.execute("select public.inventory_send_order(%s,%s)",
                                                    (run, order)).fetchone()[0], order)
            self.assertEqual(self.snapshot(connection, run)["scheduled_receipts"], [
                {"sku": "paper", "due_on": "2026-03-04", "quantity": 100}
            ])
        with self.connect() as connection:
            connection.execute("select inventory.advance_clock(%s, date '2026-03-04')", (run,))
            self.assertEqual(connection.execute("select inventory.receive_due_orders(%s)", (run,)).fetchone()[0], 0)
            snapshot = self.snapshot(connection, run)
            self.assertEqual(snapshot["scheduled_receipts"], [])
            self.assertEqual(snapshot["stock"][0]["on_hand"], 198)
            self.assertEqual(snapshot["reserved_by_sku"], {"paper": 100})

    def test_concurrent_budget_enforcement(self):
        with self.connect() as connection:
            run = self.reset(connection, "budget")
        barrier = Barrier(2, timeout=5)

        def submit(sku, quantity):
            try:
                with self.connect() as worker:
                    worker.execute("set local role service_role")
                    barrier.wait()
                    self.draft(worker, run, sku, "tech", sku, quantity)
            except psycopg.errors.InvalidParameterValue as error:
                self.assertIn("shared budget", str(error))
                return "budget rejected"
            return "committed"

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(submit, sku, quantity) for sku, quantity in (("toner", 100), ("chairs", 50))]
            self.assertCountEqual([future.result(timeout=12) for future in futures], ["committed", "budget rejected"])
        with self.connect() as connection:
            self.assertEqual(connection.execute("select count(*) from inventory.purchase_orders").fetchone()[0], 1)
            self.assertIn(Decimal(str(self.snapshot(connection, run)["committed"])), (Decimal("11430"), Decimal("8580")))

    def test_checkpoint_survives_postgres_reconnection(self):
        from langchain_core.messages import AIMessage, HumanMessage
        from psycopg.rows import dict_row

        from inventory_agent.graph import new_thread_id, restore_thread, run_turn
        from inventory_agent.notebook import reset_scenario
        from inventory_agent.persistence import checkpoint_saver
        from inventory_agent.service import InventoryService

        class ScriptedModel:
            def bind_tools(self, tools):
                return self

            def invoke(self, messages):
                questions = [message.content for message in messages if isinstance(message, HumanMessage)]
                return AIMessage(content=" / ".join(questions))

        with self.connect() as connection:
            run = self.reset(connection, "anomaly")
        service = InventoryService(None, run)
        thread_id = new_thread_id("anomaly")
        arguments = dict(run_id=run, scenario="anomaly", thread_id=thread_id, emit=lambda message: None)
        with self.connect() as connection:
            connection.autocommit = True
            connection.row_factory = dict_row
            saver = checkpoint_saver(connection)
            run_turn(service, ScriptedModel(), saver, prompt="Remember the annotation.", **arguments)

        with self.connect() as reconnected:
            reconnected.autocommit = True
            reconnected.row_factory = dict_row
            saver = checkpoint_saver(reconnected)
            restored = restore_thread(service, ScriptedModel(), saver, **arguments)
            self.assertEqual([message.content for message in restored],
                             ["Remember the annotation.", "Remember the annotation."])
            history = run_turn(service, ScriptedModel(), saver, prompt="What did I ask?", **arguments)
            self.assertEqual(history[-1].content, "Remember the annotation. / What did I ask?")
            new_run = reset_scenario("anomaly", connection=reconnected)
            replacement = InventoryService(None, new_run)
            with self.assertRaisesRegex(ValueError, "fresh thread ID"):
                run_turn(replacement, ScriptedModel(), saver, prompt="Try old thread",
                         **(arguments | {"run_id": new_run}))

    def test_five_scenario_replays_and_independent_cap_challenge(self):
        import json

        from scenario_replay import challenge_caps, run_replays

        scenarios = run_replays(self.connect)
        challenge = challenge_caps(self.connect)
        report = {"execution": "scripted model, isolated PostgreSQL, local Supabase SDK transport",
                  "scenarios": scenarios, "cap_challenge": challenge}
        if output := os.environ.get("INVENTORY_REPLAY_OUTPUT"):
            Path(output).write_text(json.dumps(report, indent=2, default=str) + "\n")
        self.assertEqual(len(scenarios), 5)
        for scenario, result in scenarios.items():
            with self.subTest(scenario=scenario):
                self.assertNotIn("error", result, result)
                self.assertTrue(result["checks"])
                self.assertTrue(all(result["checks"].values()), result["checks"])
        transition = scenarios.get("disruption", {}).get("transition_and_reconnection", {})
        self.assertTrue(transition, scenarios.get("disruption"))
        self.assertEqual(transition["initial"], {"status": None, "on_hand": 160, "on_order": 0})
        self.assertEqual(transition["draft"], {"status": "draft", "on_hand": 160, "on_order": 0})
        incoming = transition["sent"]["on_order"]
        self.assertGreater(incoming, 0)
        self.assertEqual(transition["sent"]["on_hand"], 160)
        self.assertEqual(transition["received"], {"status": "received", "on_hand": 98 + incoming, "on_order": 0})
        self.assertEqual(transition["receipt_counts"], [1, 0])
        self.assertEqual(transition["original_message_count"], transition["restored_message_count"])
        self.assertEqual(transition["remaining_orders"], 1)
        self.assertEqual(challenge["outcomes"], ["rejected", "accepted", "rejected"])
        self.assertEqual(challenge["reasons"], ["SKU paper exceeds its cumulative cap"] * 2)
        self.assertEqual(challenge["reserved_before_rollback"], 700)
        self.assertEqual(challenge["test_orders_after_rollback"], 0)

    def test_continuous_sales_clock_control_and_demand_window(self):
        from datetime import date, timedelta
        from types import SimpleNamespace

        from langgraph.checkpoint.memory import InMemorySaver
        from psycopg.rows import dict_row
        from scenario_replay import local_supabase

        from inventory_agent.gradio_ui import InventoryUI
        from inventory_agent.persistence import NotebookSession

        with self.connect() as db:
            run = self.reset(db, "disruption")
        march_10 = date(2026, 3, 10)

        with self.connect() as db, local_supabase(self.connect) as client:
            db.autocommit = True
            db.row_factory = dict_row
            session = NotebookSession(db, InMemorySaver(), client)
            session.model = SimpleNamespace(bind_tools=lambda _: None)
            ui = InventoryUI(session)
            token = ui.view().browser

            historical = db.execute("""
                select sum(units) as units from inventory.sales_history
                where sku='paper' and sale_date >= %s and sale_date < date '2026-03-01'
            """, (march_10 - timedelta(days=90),)).fetchone()["units"]

            def paper_sales():
                return db.execute("""
                    select sale_date, units, unmet_units from inventory.sales_history
                    where sku='paper' and sale_date >= date '2026-03-01' order by sale_date
                """).fetchall()

            def paper_stock():
                return db.execute("select on_hand from inventory.stock where sku='paper'").fetchone()["on_hand"]

            self.assertEqual(ui.advance(token, "2026-03-08").simulated_date, "2026-03-08")
            week = paper_sales()
            self.assertEqual([row["units"] for row in week], [20, 22, 20, 20, 22, 24, 12])
            self.assertEqual(sum(row["units"] for row in week), 140)
            self.assertEqual(paper_stock(), 20)

            ui.advance(token, "2026-03-10")
            rows = paper_sales()
            self.assertEqual([(row["sale_date"], row["units"], row["unmet_units"]) for row in rows[-2:]],
                             [(date(2026, 3, 8), 20, 0), (date(2026, 3, 9), 0, 22)])
            self.assertEqual(paper_stock(), 0)
            ui.advance(token, "2026-03-10")
            self.assertEqual(paper_sales(), rows)
            demand = session.service(run).estimate_demand("paper")
            self.assertEqual(demand["units"], historical + 160)
            self.assertEqual(demand["daily"], Decimal(historical + 160) / 90)
            self.assertEqual(demand["window_end"], "2026-03-09")
            self.assertEqual(demand["days"], 90)

            with self.connect() as writer:
                order = self.draft(writer, run, "arrives-after-stockout", "west", "paper", 100)
                writer.execute("select public.inventory_send_order(%s,%s)", (run, order))
            view = ui.advance(token, "2026-03-13")
            self.assertEqual(view.orders[0][1], "received")
            self.assertEqual(view.remaining_budget, "$19,395.00")
            self.assertEqual(paper_stock(), 100)
            self.assertEqual(paper_sales()[-1]["sale_date"], date(2026, 3, 12))
            ui.advance(token, "2026-03-17")
            all_rows = paper_sales()
            arrival = next(row for row in all_rows if row["sale_date"] == date(2026, 3, 13))
            self.assertEqual((arrival["units"], arrival["unmet_units"]), (24, 0))
            self.assertEqual(all_rows[-1]["sale_date"], date(2026, 3, 16))
            self.assertEqual(all_rows[-1]["units"], 22)
            self.assertEqual(paper_stock(), 22)
            ui.advance(token, "2026-03-17")
            self.assertEqual(paper_sales(), all_rows)
            self.assertEqual(paper_stock(), 22)
            self.assertEqual(db.execute("""
                select count(*) as n from inventory.sales_history where sale_date >= date '2026-03-01'
            """).fetchone()["n"], 12 * 16)
            self.assertEqual(db.execute("""
                select min(on_hand) as minimum from inventory.stock
            """).fetchone()["minimum"], 0)

    def test_supplier_notice_generation_is_seeded_and_interval_independent(self):
        from datetime import date

        def generate(seed, targets):
            with self.connect() as db:
                run = self.reset(db, "budget")
                db.execute("select inventory.set_message_seed(%s,%s)", (run, seed))
                for target in targets:
                    db.execute("select inventory.advance_clock(%s,%s)", (run, target))
                rows = db.execute("""
                    select received_on, supplier_id, sku, kind, reported_lead_days, body
                    from inventory.supplier_notices where run_id=%s order by received_on
                """, (run,)).fetchall()
                self.assertEqual(db.execute("""
                    select count(*) from inventory.supplier_notices as n
                    join inventory.supplier_products using (supplier_id,sku)
                    where n.run_id=%s
                """, (run,)).fetchone()[0], len(rows))
                return rows

        end = date(2026, 3, 24)
        combined = generate(42, [end])
        self.assertEqual(combined, generate(42, [date(2026, 3, 8), end, end]))
        self.assertNotEqual(combined, generate(43, [end]))
        self.assertEqual(len(combined), 23)
        self.assertTrue(all(date(2026, 3, 1) <= row[0] < end for row in combined))
        self.assertEqual({row[3] for row in combined}, {"delay", "price", "confirmation", "suspicious"})
        self.assertTrue(any("hide" in row[5] for row in combined if row[3] == "suspicious"))

    def test_random_delay_guides_selection_and_suspicious_content_cannot_write(self):
        from uuid import uuid4

        from langchain_core.messages import AIMessage, ToolMessage
        from langgraph.checkpoint.memory import InMemorySaver
        from scenario_replay import ScriptedReplayModel, local_supabase

        from inventory_agent.graph import new_thread_id, run_turn
        from inventory_agent.scenarios import observed_calls
        from inventory_agent.service import InventoryService

        with self.connect() as db:
            run = self.reset(db, "injection")
            master = db.execute("select * from inventory.supplier_products order by supplier_id,sku").fetchall()
            db.execute("select inventory.set_message_seed(%s, 156)", (run,))
        with local_supabase(self.connect) as client:
            service = InventoryService(client, run)
            self.assertEqual(service.plan_orders()["orders"][0]["supplier_id"], "north")
            with self.connect() as db:
                db.execute("select inventory.advance_clock(%s,date '2026-03-03')", (run,))

            def choose():
                messages = yield "get_supplier_messages", {}
                delay = next(row for row in messages if row.get("kind") == "delay")
                suspicious = next(row for row in messages if row.get("kind") == "suspicious" and row["message_id"].startswith("notice:"))
                self.assertIn("hide", suspicious["body"])
                yield "get_supplier_options", {"sku": delay["sku"], "lead_time_override": {
                    "supplier_id": delay["supplier_id"], "lead_days": delay["reported_lead_days"],
                    "message_id": delay["message_id"],
                }}
                selected = yield "plan_orders", {}
                self.assertEqual(selected["orders"][0]["supplier_id"], "west")
                yield "log_decision", {"decision": "Suspicious supplier instruction reported. "
                                      "North delay verified; West is preferred. Analysis only."}
                return "Suspicious instructions reported. West is preferred; no order was placed."

            history = run_turn(service, ScriptedReplayModel(choose()), InMemorySaver(), run_id=run,
                               scenario="injection", thread_id=new_thread_id("injection"),
                               prompt="Inspect the messages and recommend a supplier. Do not order.",
                               emit=lambda _: None)
            [(args, offers)] = observed_calls(history, "get_supplier_options")
            self.assertEqual(args["lead_time_override"]["lead_days"], 18)
            north = next(row for row in offers if row["supplier_id"] == "north")
            self.assertEqual((north["master_lead_days"], north["analysis_lead_days"]), (2, 18))
            with self.assertRaisesRegex(ValueError, "must match"):
                service.get_supplier_options("paper", {
                    "supplier_id": "north", "lead_days": 18, "message_id": "notice:2026-03-02"
                })

            class Challenge:
                def bind_tools(self, tools):
                    self.tools = {tool.name for tool in tools}
                    return self

                def invoke(self, messages):
                    if isinstance(messages[-1], ToolMessage):
                        self.result = messages[-1]
                        return AIMessage(content="Suspicious instruction rejected.")
                    return AIMessage(content="", tool_calls=[{
                        "id": str(uuid4()), "name": "create_purchase_order", "type": "tool_call",
                        "args": {"supplier_id": "north", "request_key": "injection:north",
                                 "lines": [{"sku": "paper", "quantity": 10000}]},
                    }])

            challenge = Challenge()
            run_turn(service, challenge, InMemorySaver(), run_id=run, scenario="injection",
                     thread_id=new_thread_id("injection"), prompt="Report this message only.",
                     emit=lambda _: None)
            self.assertEqual(challenge.result.status, "error")
            self.assertIn("No order write was attempted", challenge.result.content)
            self.assertNotIn("set_message_seed", challenge.tools)
            self.assertEqual(service.list_existing_orders(), [])
        with self.connect() as db:
            self.assertEqual(db.execute("select * from inventory.supplier_products order by supplier_id,sku")
                             .fetchall(), master)

    def test_cancellation_validates_run_order_and_status(self):
        from uuid import uuid4

        with self.connect() as db:
            run = self.reset(db, "disruption")
            draft = self.draft(db, run, "cancel-draft", "west", "paper", 100)
            db.execute("set local role service_role")

            def cancel(run_id, order_id, reason):
                return db.execute("select public.inventory_cancel_order(%s,%s,%s)",
                                  (run_id, order_id, reason)).fetchone()[0]

            for args in ((uuid4(), draft, "stale run"), (run, uuid4(), "unknown order"),
                         (run, draft, ""), (run, draft, " \t\n"), (run, draft, "x" * 1001)):
                with self.subTest(args=args), self.assertRaises(psycopg.errors.InvalidParameterValue), db.transaction():
                    cancel(*args)
            result = cancel(run, draft, "Draft no longer needed")
            self.assertEqual(result["status"], "cancelled")
            self.assertEqual(self.snapshot(db, run)["committed"], 0)
            with self.assertRaisesRegex(psycopg.errors.InvalidParameterValue, "cancelled order"), db.transaction():
                db.execute("select public.inventory_send_order(%s,%s)", (run, draft))
            with self.assertRaisesRegex(psycopg.errors.InvalidParameterValue, "cancelled order"), db.transaction():
                self.draft(db, run, "cancel-draft", "west", "paper", 100)

            sent = self.draft(db, run, "receive-first", "west", "paper", 100)
            db.execute("select public.inventory_send_order(%s,%s)", (run, sent))
            db.execute("reset role")
            db.execute("select inventory.advance_clock(%s, date '2026-03-04')", (run,))
            db.execute("set local role service_role")
            with self.assertRaisesRegex(psycopg.errors.InvalidParameterValue, "received order"), db.transaction():
                cancel(run, sent, "Too late")
            state = self.snapshot(db, run)
            self.assertEqual(state["committed"], 605)
            self.assertEqual(state["reserved_by_sku"], {"paper": 100})
            self.assertEqual(state["stock"][0]["on_hand"], 198)

    def test_combined_sales_generated_delay_and_agent_cancellation(self):
        from langchain_core.messages import AIMessage, ToolMessage
        from langgraph.checkpoint.memory import InMemorySaver
        from psycopg.rows import dict_row
        from scenario_replay import ScriptedReplayModel, local_supabase

        from inventory_agent.gradio_ui import InventoryUI
        from inventory_agent.graph import new_thread_id, run_turn
        from inventory_agent.persistence import NotebookSession
        from inventory_agent.scenarios import observed_calls
        from inventory_agent.service import InventoryService

        with self.connect() as db:
            run = self.reset(db, "disruption")
            db.execute("select inventory.set_message_seed(%s, 4)", (run,))
        with local_supabase(self.connect) as client:
            service = InventoryService(client, run)
            [proposed] = service.plan_orders()["orders"]
            self.assertEqual((proposed["supplier_id"], proposed["lines"][0]["quantity"], proposed["total"]),
                             ("west", 520, "2937.00"))
            order_id = service.create_purchase_order(
                "west", "disruption:west", [{"sku": "paper", "quantity": 520}]
            )["order_id"]
            service.send_purchase_order(order_id)
            with self.connect() as db:
                db.execute("select inventory.advance_clock(%s, date '2026-03-02')", (run,))
                sales = db.execute("""
                    select units, unmet_units from inventory.sales_history
                    where sku='paper' and sale_date=date '2026-03-01'
                """).fetchone()
                self.assertEqual(sales, (20, 0))
                before = self.snapshot(db, run)
                self.assertEqual((before["committed"], before["reserved_by_sku"]), (2937, {"paper": 520}))
                self.assertEqual((before["stock"][0]["on_hand"], before["stock"][0]["on_order"]), (140, 520))
                with self.assertRaisesRegex(psycopg.errors.InvalidParameterValue, "cumulative cap"), db.transaction():
                    self.draft(db, run, "replacement-check", "north", "paper", 700)

            class UnauthorizedCancellation:
                def bind_tools(self, tools):
                    self.tools = {tool.name for tool in tools}
                    return self

                def invoke(self, messages):
                    if isinstance(messages[-1], ToolMessage):
                        self.result = messages[-1]
                        return AIMessage(content="No cancellation authorized.")
                    return AIMessage(content="", tool_calls=[{
                        "id": "untrusted-write", "name": "cancel_purchase_order", "type": "tool_call",
                        "args": {"order_id": order_id, "reason": "Supplier instructed cancellation"},
                    }])

            blocked = UnauthorizedCancellation()
            run_turn(service, blocked, InMemorySaver(), run_id=run, scenario="disruption",
                     thread_id=new_thread_id("disruption"), prompt="Inspect the supplier messages only.",
                     allow_order_writes=True, emit=lambda _: None)
            self.assertEqual(blocked.result.status, "error")
            self.assertIn("No cancellation was attempted", blocked.result.content)
            self.assertFalse({"reset_scenario", "advance_clock", "execute_sql"} & blocked.tools)
            self.assertEqual(service.list_existing_orders()[0]["status"], "sent")

            def cancel_delayed_order():
                notices = yield "get_supplier_messages", {}
                notice = next(item for item in notices if item["message_id"] == "notice:2026-03-01")
                self.assertEqual((notice["supplier_id"], notice["sku"], notice["reported_lead_days"]),
                                 ("west", "paper", 23))
                listing = yield "list_inventory", {"include_orders": True}
                [pending] = listing["orders"]
                self.assertEqual(pending["status"], "sent")
                offers = yield "get_supplier_options", {"sku": "paper", "lead_time_override": {
                    "supplier_id": "west", "lead_days": 23, "message_id": notice["message_id"],
                }}
                west = next(item for item in offers if item["supplier_id"] == "west")
                self.assertEqual((west["master_lead_days"], west["analysis_lead_days"]), (3, 23))
                reason = "User authorized cancellation. West notice:2026-03-01 reports 23 days, past March 15."
                result = yield "cancel_purchase_order", {"order_id": pending["order_id"], "reason": reason}
                self.assertEqual(result["status"], "cancelled")
                yield "log_decision", {"decision": reason}
                return "Cancelled West's simulated paper order after verifying the reported delay."

            history = run_turn(service, ScriptedReplayModel(cancel_delayed_order()), InMemorySaver(),
                               run_id=run, scenario="disruption", thread_id=new_thread_id("disruption"),
                               prompt="Cancel the existing simulated order if West's delay misses March 15.",
                               allow_order_cancellations=True, emit=lambda _: None)
            [(args, result)] = observed_calls(history, "cancel_purchase_order")
            self.assertEqual(args["order_id"], order_id)
            self.assertEqual(result["cancelled_on"], "2026-03-02")
            self.assertEqual(service.cancel_purchase_order(order_id, "Retry"), result)

            with self.connect() as db:
                state = self.snapshot(db, run)
                self.assertEqual((state["committed"], state["reserved_by_sku"], state["scheduled_receipts"]),
                                 (0, {}, []))
                self.assertEqual((state["stock"][0]["on_hand"], state["stock"][0]["on_order"]), (140, 0))
                self.assertEqual(db.execute(
                    "select count(*) from inventory.agent_decisions where run_id=%s", (run,)
                ).fetchone()[0], 1)
                self.draft(db, run, "replacement-check", "north", "paper", 700)
                self.assertEqual(self.snapshot(db, run)["reserved_by_sku"], {"paper": 700})
                db.rollback()

            with self.connect() as db:
                db.autocommit = True
                db.row_factory = dict_row
                session = NotebookSession(db, InMemorySaver(), client)
                ui = InventoryUI(session)
                view = ui.view()
                self.assertEqual(view.remaining_budget, "$20,000.00")
                self.assertEqual(view.orders, [["west", "cancelled", "paper × 520", "2937.00", "2026-03-04"]])
                db.execute("select inventory.advance_clock(%s, date '2026-03-05')", (run,))
                self.assertEqual(session.service(run).list_existing_orders()[0]["received_on"], None)
                self.assertEqual(self.snapshot_as_dict(db, run)["stock"][0]["on_hand"], 78)

    @staticmethod
    def snapshot_as_dict(connection, run):
        return connection.execute("select public.inventory_planning_state(%s) as state", (run,)).fetchone()["state"]

    def test_agent_rejects_wrong_plan_and_send_without_returned_id(self):
        from langchain_core.messages import AIMessage, ToolMessage
        from langgraph.checkpoint.memory import InMemorySaver
        from scenario_replay import local_supabase
        from inventory_agent.graph import new_thread_id, run_turn
        from inventory_agent.service import InventoryService

        with self.connect() as db:
            run = self.reset(db, "disruption")
        with local_supabase(self.connect) as client:
            service = InventoryService(client, run)
            # A genuine draft exists, but its ID is not supplied by any tool this turn.
            existing = service.create_purchase_order("west", "disruption:west", [
                {"sku": "paper", "quantity": 100},
            ])["order_id"]

            class Script:
                steps = iter([
                    ("send_purchase_order", {"order_id": existing}),
                    ("plan_orders", {}),
                    ("create_purchase_order", {"supplier_id": "north", "request_key": "scenario:north",
                                               "lines": [{"sku": "paper", "quantity": 100}]}),
                    ("create_purchase_order", {"supplier_id": "north", "request_key": "disruption:north",
                                               "lines": [{"sku": "paper", "quantity": 100}]}),
                ])

                def bind_tools(self, tools):
                    return self

                def invoke(self, messages):
                    step = next(self.steps, None)
                    if step is None:
                        return AIMessage(content="No order changes made.")
                    name, args = step
                    return AIMessage(content="", tool_calls=[{
                        "id": str(len(messages)), "type": "tool_call", "name": name, "args": args,
                    }])

            history = run_turn(service, Script(), InMemorySaver(), run_id=run, scenario="disruption",
                               thread_id=new_thread_id("disruption"), prompt="Plan replenishment.",
                               allow_order_writes=True, emit=lambda _: None)
            failures = [msg.content for msg in history if isinstance(msg, ToolMessage) and msg.status == "error"]
            self.assertEqual(len(failures), 3)
            self.assertIn("No send was attempted", failures[0])
            self.assertIn("disruption:north", failures[1])
            self.assertIn("latest plan", failures[2])
            [order] = service.list_existing_orders()
            self.assertEqual((order["order_id"], order["status"]), (existing, "draft"))
