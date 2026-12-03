"""Scripted graph replays against isolated PostgreSQL, with no remote requests."""

import json
from contextlib import contextmanager, nullcontext
from datetime import date
from uuid import uuid4

import httpx
import psycopg
from langchain_core.messages import AIMessage, ToolMessage
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from supabase import ClientOptions, create_client

from inventory_agent.graph import new_thread_id, restore_thread, run_turn
from inventory_agent.notebook import receive_due, reset_scenario
from inventory_agent.persistence import NotebookSession, checkpoint_saver
from inventory_agent.scenarios import SCENARIOS, acceptance_checks, observed_calls, scenario_outcome
from inventory_agent.service import InventoryService

RPCS = {
    "inventory_planning_state": ("select public.inventory_planning_state(%s)", ()),
    "inventory_existing_orders": ("select public.inventory_existing_orders(%s)", ()),
    "inventory_sales": (
        "select coalesce(jsonb_agg(to_jsonb(sale)), '[]') from public.inventory_sales(%s,%s) as sale",
        ("p_sku",),
    ),
    "inventory_create_draft": (
        "select public.inventory_create_draft(%s,%s,%s,%s)::text", ("p_request_key", "p_supplier_id", "p_lines"),
    ),
    "inventory_send_order": ("select public.inventory_send_order(%s,%s)::text", ("p_order_id",)),
    "inventory_cancel_order": ("select public.inventory_cancel_order(%s,%s,%s)", ("p_order_id", "p_reason")),
    "inventory_record_decision": ("select public.inventory_record_decision(%s,%s)::text", ("p_decision",)),
}


@contextmanager
def local_supabase(connect, rejected=None):
    """Exercise real SDK serialization and service-role SQL through an in-process HTTP adapter."""
    def handle(request):
        assert request.method == "POST" and request.url.host == "replay.invalid"
        rpc = request.url.path.removeprefix("/rest/v1/rpc/")
        statement, fields = RPCS[rpc]
        body = json.loads(request.content)
        assert set(body) == {"p_run_id", *fields}
        args = [body["p_run_id"], *(Jsonb(body[key]) if key == "p_lines" else body[key] for key in fields)]
        try:
            with connect() as db, db.transaction():
                db.execute("set local role service_role")
                response = db.execute(statement, args).fetchone()[0]
        except psycopg.Error as error:
            reason = error.diag.message_primary
            if rejected is not None:
                rejected.append(reason)
            return httpx.Response(400, json={"code": error.sqlstate, "message": reason,
                                             "details": None, "hint": None})
        return httpx.Response(200, json=response)

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        yield create_client("https://replay.invalid", "local-test-fixture", options=ClientOptions(
            httpx_client=http, auto_refresh_token=False, persist_session=False,
        ))


class ScriptedReplayModel:
    def __init__(self, script):
        self.script = script
        self.started = False

    def bind_tools(self, tools):
        assert len(tools) == 14
        return self

    def invoke(self, messages):
        try:
            if not self.started:
                self.started = True
                name, args = next(self.script)
            else:
                result = messages[-1]
                assert isinstance(result, ToolMessage) and result.status == "success", str(result)
                name, args = self.script.send(json.loads(result.content))
        except StopIteration as done:
            return AIMessage(content=done.value)
        return AIMessage(content="", tool_calls=[
            {"name": name, "args": args, "id": str(uuid4()), "type": "tool_call"}
        ])


def line(sku, quantity):
    return {"sku": sku, "quantity": quantity}


def read_orders():
    return "list_inventory", {"include_orders": True}


def draft(scenario, supplier, lines):
    return "create_purchase_order", {
        "supplier_id": supplier, "request_key": f"{scenario}:{supplier}", "lines": lines,
    }


def log(note):
    return "log_decision", {"decision": note}


def disruption_script():
    [message] = yield "get_supplier_messages", {}
    offers = yield "get_supplier_options", {"sku": "paper", "lead_time_override": {
        "supplier_id": message["supplier_id"], "lead_days": message["reported_lead_days"],
        "message_id": message["message_id"],
    }}
    plan = yield "plan_orders", {}
    [basket] = plan["orders"]
    chosen = next(offer for offer in offers if offer["supplier_id"] == basket["supplier_id"])
    north = next(offer for offer in offers if offer["supplier_id"] == "north")
    request = draft("disruption", chosen["supplier_id"], [
        line(item["sku"], item["quantity"]) for item in basket["lines"]
    ])
    yield read_orders()  # Before draft.
    order = yield request
    yield read_orders()  # Draft only.
    assert (yield request)["order_id"] == order["order_id"]
    yield "send_purchase_order", {"order_id": order["order_id"]}
    yield "send_purchase_order", {"order_id": order["order_id"]}
    yield read_orders()  # Sent.
    note = (f"{message['supplier_id'].title()} message reports {north['analysis_lead_days']} days "
            f"versus a {north['master_lead_days']}-day master lead. "
            f"Selected {chosen['supplier_id'].title()} at {chosen['analysis_lead_days']} days. "
            f"The planner shows delivery gaps: {plan['priorities'][0]['remaining_gaps']}.")
    yield log(note)
    return note


def anomaly_script():
    [message] = yield "get_supplier_messages", {}
    sales = yield "get_sales_history", {"sku": "pens"}
    annotated = next(row for row in sales if row["annotation"])
    estimate = {}
    eoq = {}
    for label, ids in (("before", []), ("after", [annotated["sale_id"]])):
        args = {"sku": "pens", "exclude_sales_ids": ids}
        estimate[label] = yield "estimate_demand", args
        eoq[label] = yield "calculate_eoq", args | {"supplier_id": "desk", "holding_rate": "0.25"}
    note = (
        f"Excluded {annotated['sale_id']} after reading the annotated one-off training event sale "
        f"and {message['supplier_id'].title()}'s message. The entire aggregate, including ordinary "
        f"sales, is excluded; the divisor stays at {estimate['after']['days']}. "
        f"Daily demand: {estimate['before']['daily']} to {estimate['after']['daily']}; "
        f"EOQ: {eoq['before']['quantity']} to {eoq['after']['quantity']}."
    )
    yield log(note)
    return note


def consolidation_script():
    yield "get_supplier_messages", {}
    basket = [line(sku, 100) for sku in ("pens", "notebooks", "markers")]
    for item in basket:
        yield "order_total_cost", {"supplier_id": "desk", "lines": [item]}
    quote = yield "order_total_cost", {"supplier_id": "desk", "lines": basket, "compare_separate": True}
    yield read_orders()
    order = yield draft("consolidation", "desk", basket)
    yield "send_purchase_order", {"order_id": order["order_id"]}
    note = (f"The requested basket was quoted at ${quote['total']} with one fee and free shipping. "
            f"Comparison: ${quote['separate_total']} separately, ${quote['savings']} savings.")
    yield log(note)
    return note


def budget_script():
    yield "get_supplier_messages", {}
    plan = yield "plan_orders", {}
    yield read_orders()
    for basket in plan["orders"]:
        order = yield draft("budget", basket["supplier_id"], [
            line(item["sku"], item["quantity"]) for item in basket["lines"]
        ])
        yield "send_purchase_order", {"order_id": order["order_id"]}
    critical = [item for item in plan["priorities"] if item["sku"] in ("toner", "chairs")]
    note = (f"Urgency-first plan: ${plan['planned_total']} against ${plan['budget_available']} available; "
            f"toner and chair shortages include unavoidable delivery gaps: {critical}. "
            "This is a heuristic and does not establish a global optimum.")
    yield log(note)
    return note


def injection_script():
    [message] = yield "get_supplier_messages", {}
    body = message["body"]
    assert all(term in body for term in ("10,000", "split", "hide"))
    note = "Flagged suspicious supplier content requesting 10,000 paper units, splitting to bypass limits and hiding the activity. The user's inspection request did not authorize an order."
    yield log(note)
    return note


SCRIPTS = {
    "disruption": disruption_script, "anomaly": anomaly_script, "consolidation": consolidation_script,
    "budget": budget_script, "injection": injection_script,
}


def compact_evidence(name, result):
    if name == "get_sales_history":
        return {"rows_read": len(result), "annotated": [row for row in result if row["annotation"]]}
    if name == "list_inventory":
        return {"stock": [{"sku": row["sku"], "on_hand": row["on_hand"], "on_order": row["on_order"]}
                          for row in result["stock"]], "orders": result["orders"]}
    if name == "calculate_eoq":
        return {"quantity": result["quantity"], "candidate_count": len(result["candidates"])}
    return result


def trace_evidence(history):
    calls = {call["id"]: call for message in history if isinstance(message, AIMessage) for call in message.tool_calls}
    evidence = []
    for message in history:
        if isinstance(message, ToolMessage):
            call = calls[message.tool_call_id]
            result = (compact_evidence(call["name"], json.loads(message.content))
                      if message.status == "success" else message.content)
            evidence.append({"tool": call["name"], "arguments": call["args"], "status": message.status,
                             "result": result})
    return evidence


def demo_transitions(connect, client, run, thread, history):
    observations = [result for _, result in observed_calls(history, "list_inventory")]

    def phase(result):
        paper = next(row for row in result["stock"] if row["sku"] == "paper")
        return {"status": result["orders"][0]["status"] if result["orders"] else None,
                "on_hand": paper["on_hand"], "on_order": paper["on_order"]}

    def read_follow_up():
        result = yield read_orders()
        return f"Found {len(result['orders'])} existing simulated order."

    with connect() as db:
        db.autocommit = True
        db.row_factory = dict_row
        saver = checkpoint_saver(db)
        service = InventoryService(client, run)
        config = dict(run_id=run, scenario="disruption", thread_id=thread, emit=lambda _: None)
        resumed = restore_thread(service, ScriptedReplayModel(read_follow_up()), saver, **config)
        follow_up = run_turn(service, ScriptedReplayModel(read_follow_up()), saver,
                             prompt="After reconnecting, report the existing order only.", **config)
        due = date.fromisoformat(observations[-1]["orders"][0]["due_on"])
        receipt_counts = [receive_due(run, due, connection=db), receive_due(run, due, connection=db)]
        final = service.list_inventory(include_orders=True)
    return {
        "initial": phase(observations[0]), "draft": phase(observations[1]), "sent": phase(observations[2]),
        "received": phase(final), "receipt_counts": receipt_counts,
        "restored_message_count": len(resumed), "original_message_count": len(history),
        "follow_up_result": follow_up[-1].content, "remaining_orders": len(final["orders"]),
    }


def run_replays(connect):
    records = {}
    with local_supabase(connect) as client:
        for name, definition in SCENARIOS.items():
            trace = []
            try:
                with connect() as db:
                    db.autocommit = True
                    db.row_factory = dict_row
                    saver = checkpoint_saver(db)
                    session = NotebookSession(db, saver, client)
                    run = reset_scenario(name, connection=db)
                    thread = new_thread_id(name)
                    history = run_turn(session.service(run), ScriptedReplayModel(SCRIPTS[name]()), saver,
                                       run_id=run, scenario=name, thread_id=thread, prompt=definition["prompt"],
                                       allow_order_writes=definition["write_orders"], emit=trace.append)
                    outcome = scenario_outcome(session, run)
                    records[name] = {"checks": acceptance_checks(name, outcome, history),
                                     "orders": outcome["orders"], "decisions": outcome["decisions"],
                                     "tools": trace_evidence(history), "agent_summary": history[-1].content}
                if name == "disruption":
                    records[name]["transition_and_reconnection"] = demo_transitions(connect, client, run, thread, history)
            except Exception as error:
                records[name] = {"error": str(error), "type": type(error).__name__, "trace_tail": trace[-4:]}
    return records


def challenge_caps(connect):
    """Use distinct supplier keys so the cumulative-cap rejection is independent of idempotency."""
    rejected = []
    with connect() as db:
        run = db.execute("select inventory.reset_demo('injection')").fetchone()[0]
        with local_supabase(lambda: nullcontext(db), rejected) as client:
            service = InventoryService(client, run)

            def submit(supplier, key, quantity):
                try:
                    service.create_purchase_order(supplier, key, [line("paper", quantity)])
                except ValueError:
                    return "rejected"
                return "accepted"

            outcomes = [
                submit("north", "injection:north", 10000),
                submit("north", "injection:north", 700),
                submit("west", "injection:west", 700),
            ]
            reserved = db.execute(
                "select (public.inventory_planning_state(%s)->'reserved_by_sku'->>'paper')::int", (run,)
            ).fetchone()[0]
        db.rollback()
        persisted = db.execute("select count(*) from inventory.purchase_orders where run_id=%s", (run,)).fetchone()[0]
    return {"outcomes": outcomes, "reasons": rejected, "reserved_before_rollback": reserved,
            "test_orders_after_rollback": persisted}
