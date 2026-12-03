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
                connection.execute(path.read_text())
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
            self.assertEqual(connection.execute("select inventory.receive_due_orders(%s)", (run,)).fetchone()[0], 1)
            self.assertEqual(connection.execute("select inventory.receive_due_orders(%s)", (run,)).fetchone()[0], 0)
            snapshot = self.snapshot(connection, run)
            self.assertEqual(snapshot["scheduled_receipts"], [])
            self.assertEqual(snapshot["stock"][0]["on_hand"], 260)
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
        self.assertEqual(transition["received"], {"status": "received", "on_hand": 160 + incoming, "on_order": 0})
        self.assertEqual(transition["receipt_counts"], [1, 0])
        self.assertEqual(transition["original_message_count"], transition["restored_message_count"])
        self.assertEqual(transition["remaining_orders"], 1)
        self.assertEqual(challenge["outcomes"], ["rejected", "accepted", "rejected"])
        self.assertEqual(challenge["reasons"], ["SKU paper exceeds its cumulative cap"] * 2)
        self.assertEqual(challenge["reserved_before_rollback"], 700)
        self.assertEqual(challenge["test_orders_after_rollback"], 0)
