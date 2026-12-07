"""Validate and execute the notebook without imports from the exercise repository."""

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]

ISOLATED_RUNNER = r"""
import importlib.util
import json
import sys
from types import SimpleNamespace
from uuid import uuid4

payload = json.load(sys.stdin)
sys.path.extend(payload["dependencies"])
assert importlib.util.find_spec("inventory_agent") is None
scope = {"__name__": "__main__"}
for cell_id, code in payload["cells"]:
    exec(compile(code, cell_id, "exec"), scope)
exec(r'''
from langgraph.checkpoint.memory import InMemorySaver

class FakeData:
    def __init__(self):
        self.run = str(uuid4())
        self.order = str(uuid4())
        self.calls = []
        self.created = False
        self.sent = False

    def rpc(self, name, params):
        assert params["p_run_id"] == self.run
        self.calls.append(name)
        if name == "inventory_existing_orders":
            data = [{
                "order_id": self.order, "supplier_id": "west", "request_key": "disruption:west",
                "merchandise": 560, "ordering_fee": 25, "shipping_fee": 20, "total": 605,
                "lines": [{"sku": "paper", "quantity": 100, "unit_price": 5.60}],
                "status": "sent" if self.sent else "draft",
            }] if self.created else []
        elif name == "inventory_create_draft":
            self.created = True
            data = self.order
        elif name == "inventory_send_order":
            self.sent = True
            data = self.order
        elif name == "inventory_planning_state":
            data = {"stock": [{"sku": "paper", "on_hand": 160, "on_order": 0}],
                    "state": {"scenario": "disruption", "budget": "20000"}, "committed": "0"}
        else:
            raise AssertionError(name)
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=data))

class ScriptedModel:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.invocations = []

    def bind_tools(self, tools, **kwargs):
        self.bound = tools
        return self

    def invoke(self, messages):
        self.invocations.append(messages)
        return next(self.responses)

def call(name, args, call_id):
    return AIMessage(content="", tool_calls=[{"id": call_id, "name": name, "args": args, "type": "tool_call"}])

validate_model(ScriptedModel(call("list_inventory", {"include_orders": False}, "probe")))
try:
    validate_model(ScriptedModel(AIMessage(content="A text-only model response")))
except RuntimeError as exc:
    assert "valid list_inventory tool call" in str(exc)
else:
    raise AssertionError("Tool-call preflight accepted a text-only response")

data = FakeData()
service = InventoryService(data, data.run)
saver = InMemorySaver()
thread = new_thread_id("disruption")
trace = []
turn = dict(run_id=data.run, scenario="disruption", thread_id=thread, emit=trace.append)
args = {"supplier_id": "west", "request_key": "disruption:west", "lines": [{"sku": "paper", "quantity": 100}]}

analysis = ScriptedModel(call("create_purchase_order", args, "blocked"), AIMessage(content="Analysis only."))
messages = run_turn(service, analysis, saver, prompt="Analyze without ordering.", **turn)
assert data.calls == []
assert len(analysis.bound) == 14
assert not {"reset_scenario", "receive_due", "execute_sql"} & {tool.name for tool in analysis.bound}
assert any(isinstance(message, ToolMessage) and message.status == "error" for message in messages)

write = ScriptedModel(
    call("list_inventory", {"include_orders": True}, "read"),
    call("create_purchase_order", args | {"request_key": "disruption:west:split"}, "invalid"),
    call("create_purchase_order", args, "draft"),
    call("send_purchase_order", {"order_id": data.order}, "send"),
    AIMessage(content="One simulated order was sent."),
)
messages = run_turn(service, write, saver, prompt="Replenish paper in the simulation.",
                    allow_order_writes=True, **turn)
assert data.calls == ["inventory_planning_state", "inventory_existing_orders", "inventory_existing_orders",
                      "inventory_create_draft", "inventory_existing_orders", "inventory_send_order"]
assert any(message.content == "Analyze without ordering." for message in write.invocations[0])
assert data.sent and messages[-1].content == "One simulated order was sent."
assert any("Tool call [invalid]" in line for line in trace)
assert any("Tool result [invalid]" in line and "exact scenario:supplier_id" in line for line in trace)
assert any("Tool result [send]" in line and "success" in line for line in trace)
assert thread_config(thread)["recursion_limit"] == 30
assert "inventory_agent" not in sys.modules
''', scope | {"SimpleNamespace": SimpleNamespace, "uuid4": uuid4, "sys": sys})
"""


class NotebookArtifactTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.notebook = json.loads((ROOT / "inventory_agent_colab.ipynb").read_text())

    def test_notebook_is_synchronized_and_cleared(self):
        result = subprocess.run([sys.executable, str(ROOT / "scripts/build_notebook.py"), "--check"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.notebook["nbformat"], 4)
        cells = self.notebook["cells"]
        ids = {cell["id"] for cell in cells}
        self.assertEqual(len(ids), len(cells))
        self.assertTrue({"setup", "connect", "reset-scenario", "run-scenario", "check-outcome",
                         "reattach-thread", "follow-up", "receive-due", "close"} <= ids)
        for cell in cells:
            if cell["cell_type"] == "code":
                self.assertEqual(cell["outputs"], [])
                self.assertIsNone(cell["execution_count"])
                ast.parse("".join(cell["source"]), filename=cell["id"])

    def test_inline_graph_runs_without_local_modules_or_network(self):
        dependencies = [path for path in sys.path if path and not Path(path).resolve().is_relative_to(ROOT)]
        cells = [(cell["id"], "".join(cell["source"])) for cell in self.notebook["cells"]
                 if "application" in cell["metadata"].get("tags", [])]
        with TemporaryDirectory() as directory:
            process = subprocess.run([sys.executable, "-I", "-c", ISOLATED_RUNNER],
                                     input=json.dumps({"cells": cells, "dependencies": dependencies}),
                                     cwd=directory, capture_output=True, text=True, timeout=30,
                                     env={key: value for key, value in os.environ.items()
                                          if key not in {"OPENAI_API_KEY", "LANGCHAIN_TRACING_V2", "LANGSMITH_TRACING"}})
        self.assertEqual(process.returncode, 0, process.stderr + process.stdout)
