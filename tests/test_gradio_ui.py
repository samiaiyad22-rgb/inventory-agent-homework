from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

from inventory_agent import gradio_ui
from inventory_agent.service import InventoryService


class DemoSession:
    def __init__(self):
        self.model = self
        self.connection = self
        self.checkpointer = InMemorySaver()
        self.calls = []
        self.reset("disruption")

    def reset(self, scenario):
        self.state = {"run_id": uuid4(), "scenario": scenario, "simulated_date": date(2026, 3, 1),
                      "budget": Decimal("20000")}
        self.orders = []

    def current_run(self):
        return self.state.copy()

    def service(self, run_id):
        return InventoryService(self, run_id)

    def bind_tools(self, tools):
        assert len(tools) == 14
        assert not {"reset_scenario", "advance_clock", "receive_due"} & {tool.name for tool in tools}
        return self

    def invoke(self, messages):
        if isinstance(messages[-1], ToolMessage):
            return AIMessage(content="Draft created." if messages[-1].status == "success" else "No order written.")
        if messages[-1].content == "Replenish paper":
            return AIMessage(content="", tool_calls=[{
                "name": "create_purchase_order", "id": str(uuid4()), "type": "tool_call",
                "args": {"supplier_id": "west", "request_key": "disruption:west",
                         "lines": [{"sku": "paper", "quantity": 100}]},
            }])
        return AIMessage(content=f"Messages seen: {sum(isinstance(msg, HumanMessage) for msg in messages)}")

    def rpc(self, name, params):
        self.calls.append(name)
        assert params["p_run_id"] == str(self.state["run_id"])
        if name == "inventory_existing_orders":
            data = self.orders.copy()
        elif name == "inventory_create_draft":
            data = str(uuid4())
            self.orders.append({"order_id": data, "supplier_id": "west", "status": "draft", "due_on": None,
                                "total": "605.00", "merchandise": "560.00", "shipping_fee": "20.00",
                                "ordering_fee": "25.00", "request_key": params["p_request_key"],
                                "lines": [{"sku": "paper", "quantity": 100, "unit_price": "5.60"}]})
        else:
            raise AssertionError(name)
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=data))

    def execute(self, sql, args):
        assert sql == "select inventory.advance_clock(%s, %s)"
        assert args[0] == self.state["run_id"]
        self.state["simulated_date"] = args[1]


def test_refresh_reloads_graph_conversation_and_follow_up():
    session = DemoSession()
    first = gradio_ui.InventoryUI(session)
    started = first.view()
    sent = first.send(started.browser, "Inspect the demo", False)
    reloaded = gradio_ui.InventoryUI(session).view(dict(sent.browser))
    assert reloaded.chat == sent.chat == [
        {"role": "user", "content": "Inspect the demo"},
        {"role": "assistant", "content": "Messages seen: 1"},
    ]
    assert reloaded.browser == sent.browser
    next_view = first.send(reloaded.browser, "What did I ask?", False)
    assert next_view.chat[-1]["content"] == "Messages seen: 2"


def test_dashboard_refreshes_after_a_draft_and_analysis_blocks_writes():
    session = DemoSession()
    ui = gradio_ui.InventoryUI(session)
    before = ui.view()
    blocked = ui.send(before.browser, "Replenish paper", False)
    assert blocked.chat[-1]["content"] == "No order written."
    assert blocked.orders == []
    assert blocked.remaining_budget == "$20,000.00"
    assert "inventory_create_draft" not in session.calls

    drafted = ui.send(before.browser, "Replenish paper", True)
    assert drafted.remaining_budget == "$19,395.00"
    assert drafted.orders == [["west", "draft", "paper × 100", "605.00", ""]]
    assert drafted.chat[-1]["content"] == "Draft created."


def test_clock_and_reset_are_explicit_and_reset_invalidates_old_thread(monkeypatch):
    session = DemoSession()
    ui = gradio_ui.InventoryUI(session)
    before = ui.send(ui.view().browser, "Inspect", False)
    advanced = ui.advance(before.browser, "2026-03-05")
    assert advanced.simulated_date == "2026-03-05"
    assert advanced.chat == before.chat
    with pytest.raises(ValueError, match="backward"):
        ui.advance(before.browser, "2026-03-04")

    def reset(name, *, connection):
        assert connection is session
        session.reset(name)

    monkeypatch.setattr(gradio_ui, "reset_scenario", reset)
    reset_view = ui.reset(before.browser, "anomaly")
    assert reset_view.scenario == "anomaly"
    assert reset_view.simulated_date == "2026-03-01"
    assert reset_view.chat == []
    assert reset_view.browser != before.browser
    with pytest.raises(ValueError, match="run changed"):
        ui.send(before.browser, "Inspect", False)


def test_gradio_wires_shared_browser_state_and_serial_events():
    demo = gradio_ui.build_gradio_ui(DemoSession())
    config = demo.config
    browser = next(item["id"] for item in config["components"] if item["type"] == "browserstate")
    assert len(config["dependencies"]) == 4
    for event in config["dependencies"]:
        assert browser in event["inputs"] and browser in event["outputs"]
        assert event["api_visibility"] == "private"
