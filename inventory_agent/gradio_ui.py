"""Single-operator Gradio interface for the existing inventory graph."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from threading import RLock
from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage

from .graph import compile_inventory_graph, new_thread_id, run_turn, thread_config, verify_thread_run
from .notebook import advance_clock, reset_scenario
from .persistence import open_inventory_session
from .scenarios import SCENARIOS
from .service import secret

ORDER_HEADERS = ["Supplier", "Status", "Items", "Total (USD)", "Due date"]


@dataclass
class InventoryView:
    browser: dict
    chat: list
    scenario: str
    simulated_date: str
    remaining_budget: str
    orders: list


class InventoryUI:
    def __init__(self, session):
        self.session = session
        self.lock = RLock()

    @staticmethod
    def thread_for(state, browser):
        scenario = state["scenario"]
        run = str(state["run_id"])
        if isinstance(browser, dict) and browser.get("run_id") == run:
            try:
                prefix, suffix = browser["thread_id"].split(":", 1)
                if prefix == scenario and str(UUID(suffix)) == suffix:
                    return {"run_id": run, "thread_id": browser["thread_id"]}
            except (AttributeError, KeyError, ValueError):
                pass
        return {"run_id": run, "thread_id": new_thread_id(scenario)}

    def view(self, browser=None, *, state=None, history=None):
        with self.lock:
            state = state if state is not None else self.session.current_run()
            token = self.thread_for(state, browser)
            service = self.session.service(state["run_id"])
            orders = service.list_existing_orders()
            budget = Decimal(str(state["budget"])) - sum(
                (Decimal(str(order["total"])) for order in orders if order["status"] != "cancelled"), Decimal(0)
            )
            if history is None and token == browser:
                graph = compile_inventory_graph(service, self.session.model, self.session.checkpointer, state["scenario"])
                checkpoint = graph.get_state(thread_config(token["thread_id"]))
                verify_thread_run(checkpoint.values, token["run_id"], state["scenario"])
                history = checkpoint.values.get("messages", [])
            messages = []
            for message in history or []:
                if isinstance(message, (AIMessage, HumanMessage)):
                    content = message.text
                    if content:
                        messages.append({"role": "assistant" if isinstance(message, AIMessage) else "user",
                                         "content": content})
            return InventoryView(
                token, messages, state["scenario"], str(state["simulated_date"]), f"${budget:,.2f}",
                [[order["supplier_id"], order["status"],
                  ", ".join(f"{line['sku']} × {line['quantity']}" for line in order["lines"]),
                  order["total"], order["due_on"] or ""] for order in orders],
            )

    def send(self, browser, prompt, replenish, cancel=False):
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Enter a message first.")
        with self.lock:
            state = self.session.current_run()
            token = self.thread_for(state, browser)
            if token != browser:
                raise ValueError("The run changed or the page is still loading. Refresh before sending.")
            history = run_turn(
                self.session.service(state["run_id"]), self.session.model, self.session.checkpointer,
                run_id=state["run_id"], scenario=state["scenario"], thread_id=token["thread_id"],
                prompt=prompt.strip(), allow_order_writes=replenish is True,
                allow_order_cancellations=cancel is True, emit=lambda _: None,
            )
            return self.view(token, history=history)

    def reset(self, browser, scenario):
        if scenario not in SCENARIOS:
            raise ValueError("Select a scenario.")
        with self.lock:
            state = self.session.current_run()
            if self.thread_for(state, browser) != browser:
                raise ValueError("The run changed. Refresh before resetting.")
            reset_scenario(scenario, connection=self.session.connection)
            return self.view()

    def advance(self, browser, requested_date):
        try:
            target = date.fromisoformat(requested_date.strip())
        except (AttributeError, ValueError):
            raise ValueError("Enter the simulated date as YYYY-MM-DD.") from None
        with self.lock:
            state = self.session.current_run()
            if self.thread_for(state, browser) != browser:
                raise ValueError("The run changed. Refresh before advancing the clock.")
            if target < state["simulated_date"]:
                raise ValueError("The simulated clock cannot move backward.")
            advance_clock(state["run_id"], target, connection=self.session.connection)
            return self.view(browser)


def build_gradio_ui(session):
    import gradio as gr

    ui = InventoryUI(session)
    with gr.Blocks(title="Inventory Agent") as demo:
        browser = gr.BrowserState()
        gr.Markdown("# Inventory Agent")
        with gr.Row():
            scenario = gr.Dropdown(list(SCENARIOS), label="Scenario")
            reset = gr.Button("Reset scenario")
            simulated_date = gr.Textbox(label="Simulated date", interactive=False)
            remaining_budget = gr.Textbox(label="Remaining budget", interactive=False)
        orders = gr.Dataframe(headers=ORDER_HEADERS, datatype=["str"] * len(ORDER_HEADERS),
                              label="Current orders", interactive=False)
        with gr.Row():
            requested_date = gr.Textbox(label="New simulated date", placeholder="YYYY-MM-DD")
            advance = gr.Button("Advance clock")
        chat = gr.Chatbot(label="Conversation", height=440)
        prompt = gr.Textbox(label="Message", placeholder="Ask about inventory or request simulated replenishment")
        replenish = gr.Checkbox(label="This message requests simulated replenishment", value=False)
        cancel = gr.Checkbox(label="This message authorizes simulated cancellation", value=False)
        send = gr.Button("Send", variant="primary")
        status = gr.Textbox(label="Status", interactive=False)

        outputs = [browser, chat, scenario, simulated_date, remaining_budget, orders, status]
        event = {"concurrency_id": "inventory-run", "concurrency_limit": 1, "api_visibility": "private"}

        def render(view, notice=""):
            return (view.browser, view.chat, view.scenario, view.simulated_date, view.remaining_budget,
                    view.orders, notice)

        def handle(action, token, *args, notice=""):
            try:
                return render(action(token, *args), notice)
            except Exception as error:
                if isinstance(error, ValueError):
                    message = str(error)
                else:
                    message = ("The action did not return a confirmed result. "
                               "Check current orders before retrying any write.")
                try:
                    return render(ui.view(token), message)
                except Exception:
                    return (*[gr.skip() for _ in outputs[:-1]], message)

        def send_message(token, text, write, cancellation):
            try:
                return (*render(ui.send(token, text, write, cancellation)), "", False, False)
            except Exception as error:
                def failed(*_):
                    raise error

                return (*handle(failed, token), gr.skip(), False, False)

        demo.load(lambda token: handle(ui.view, token), browser, outputs, **event)
        reset.click(lambda token, name: handle(ui.reset, token, name, notice="Scenario reset."),
                    [browser, scenario], outputs, **event)
        advance.click(lambda token, day: handle(
            ui.advance, token, day, notice="Clock advanced. Sales and due receipts updated."
        ),
                      [browser, requested_date], outputs, **event)
        gr.on([send.click, prompt.submit], send_message, [browser, prompt, replenish, cancel],
              [*outputs, prompt, replenish, cancel], **event)
    return demo.queue()


def launch_gradio(*, share=False):
    auth = ("inventory", secret("GRADIO_PASSWORD")) if share else None
    session = open_inventory_session()
    try:
        demo = build_gradio_ui(session)
        demo.launch(server_name="127.0.0.1", share=share, auth=auth, prevent_thread_lock=share)
    except BaseException:
        session.close()
        raise
    if share:
        return demo, session
    session.close()
