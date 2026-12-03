"""Generate a self-contained Colab notebook from the local Python source."""

import argparse
import ast
import json
from pathlib import Path
from textwrap import dedent

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "inventory_agent_colab.ipynb"
APPLICATION = (
    ("calculations", "Deterministic demand, EOQ, stockout and pricing"),
    ("planning", "Urgency-first order planning"),
    ("service", "Supabase inventory service"),
    ("tools", "Thirteen typed model tools"),
    ("notebook", "Operator-only controls"),
    ("graph", "Agent instructions and explicit LangGraph"),
    ("persistence", "PostgreSQL checkpoints and Colab Secrets"),
    ("scenarios", "Scenario prompts and acceptance checks"),
    ("gradio_ui", "Gradio browser interface"),
)


def inline_source(module: str) -> str:
    code = (ROOT / "inventory_agent" / f"{module}.py").read_text()
    lines = code.splitlines(keepends=True)
    for node in reversed(ast.parse(code).body):
        if isinstance(node, ast.ImportFrom) and node.level > 0:
            del lines[node.lineno - 1:node.end_lineno]
    return "".join(lines)


def build() -> dict:
    cells = []

    def cell(cell_id: str, kind: str, source: str, tag: str | None = None) -> None:
        text = dedent(source).strip() + "\n"
        if kind == "code":
            ast.parse(text, filename=f"{cell_id}.py")
        generated = {
            "id": cell_id, "cell_type": kind,
            "metadata": {"tags": [tag]} if tag else {},
            "source": text.splitlines(keepends=True),
        }
        if kind == "code":
            generated |= {"execution_count": None, "outputs": []}
        cells.append(generated)

    def markdown(cell_id: str, source: str) -> None:
        cell(cell_id, "markdown", source)

    def code(cell_id: str, source: str, *, application: bool = False) -> None:
        cell(cell_id, "code", source, "application" if application else None)

    markdown("intro", """
    # Inventory Agent · Stage 3

    Run this notebook in Colab with Python 3.12, using one active notebook per project.
    Apply the repository's Supabase migrations through 011 to your chosen project before
    opening a session. Migration 011 adds the cancellation RPC. This notebook does not apply DDL.

    Add five Colab Secrets with notebook access enabled. Use your own **OPENAI_API_KEY**,
    **OPENAI_MODEL**, **SUPABASE_URL**, **SUPABASE_KEY** (secret/service-role), and
    **SUPABASE_DB_URI** (the project's **Session pooler**, port **5432**, SSL).
    Percent-encode reserved characters in the database password. Never paste secret values into cells.

    Run Setup and the definition cells first. Opening a session checks the database and makes a
    small model tool-call probe. Run either **Reset a scenario** for a fresh trial or **Reattach
    after restarting** to recover an existing conversation. Keep the generated thread ID when
    you want to return to a conversation. All transactions are simulated.
    """)
    requirements = [line for line in (ROOT / "requirements.lock").read_text().splitlines()
                    if line and not line.startswith("#")]
    package_list = "\n".join(f"    {name!r}," for name in requirements)
    markdown("setup-heading", "## Setup · pinned dependencies")
    code("setup", "import subprocess\nimport sys\n\nPACKAGES = [\n" + package_list
         + "\n]\nsubprocess.run([sys.executable, '-m', 'pip', 'install', *PACKAGES], check=True)")

    for module, title in APPLICATION:
        markdown(f"heading-{module}", f"## {title}")
        code(f"app-{module}", inline_source(module), application=True)

    markdown("connect-heading", """
    ## Open the notebook session

    The connection stays open during the graph session. A model preflight checks access and
    tool calling before any scenario resets or orders. If it fails, check the model name and
    account access. The database preflight reads the existing migration versions and RPCs.
    """)
    code("connect", """
    session = open_notebook_session()
    print("Database, checkpoint schema and model tool calling verified.")
    """)

    markdown("reset-heading", """
    ## Reset a scenario and start a new thread

    Set one scenario below and run this cell only when starting a fresh run. Reset replaces
    the demo's fixtures and orders. Checkpoints are retained, but the old thread cannot be
    used with the new run.
    """)
    code("reset-scenario", """
    scenario_name = None  # Choose disruption, anomaly, consolidation, budget, or injection.
    scenario_message_seed = None  # Default: 42. Set an integer to reproduce another sequence.
    if scenario_name not in SCENARIOS:
        raise ValueError("Choose one scenario_name before running this reset cell.")
    run_id = reset_scenario(scenario_name, message_seed=scenario_message_seed, connection=session.connection)
    thread_id = new_thread_id(scenario_name)
    print("Scenario:", scenario_name, "Run:", run_id, "Thread:", thread_id)
    """)

    markdown("run-heading", "## Run a scenario and display the trace")
    code("run-scenario", """
    scenario = SCENARIOS[scenario_name]
    history = run_turn(
        session.service(run_id), session.model, session.checkpointer,
        run_id=run_id, scenario=scenario_name, thread_id=thread_id,
        prompt=scenario["prompt"], allow_order_writes=scenario["write_orders"],
    )
    """)

    markdown("check-heading", """
    ## Check observed outcomes

    Run these checks after the scenario and before posting receipts. Inspect the tool results,
    order state and decision log. Record failures as observed.
    """)
    code("check-outcome", """
    from pprint import pprint

    outcome = scenario_outcome(session, run_id)
    pprint(outcome)
    pprint(acceptance_checks(scenario_name, outcome, history))
    for question in SCENARIOS[scenario_name]["discussion"]:
        print("Discussion:", question)
    """)

    markdown("restore-heading", """
    ## Reattach after restarting the runtime

    Run setup, definitions and connection again, then run this cell with your saved thread ID.
    Skip reset and the initial scenario run. If the demo was reset in the meantime, a new run
    needs a new thread. Restoring only reads the checkpoint and displays its messages.
    """)
    code("reattach-thread", """
    saved_thread_id = None  # Replace with the thread ID printed when the scenario began.
    if not saved_thread_id:
        raise ValueError("Supply your saved thread ID to restore the conversation.")
    state = session.current_run()
    run_id, scenario_name, thread_id = state["run_id"], state["scenario"], saved_thread_id
    history = restore_thread(
        session.service(run_id), session.model, session.checkpointer,
        run_id=run_id, scenario=scenario_name, thread_id=thread_id,
    )
    """)

    markdown("follow-up-heading", """
    ## Follow up in the same thread

    The example is analysis-only. Enable order writes only for a follow-up that explicitly
    requests simulated replenishment. Enable cancellation only if the request authorizes it.
    The graph reuses the saved context. If a previous
    turn stopped unexpectedly, inspect orders with the outcome cell before retrying. A
    missing model response does not establish whether a write committed.
    """)
    code("follow-up", """
    follow_up = "Summarize the evidence and the current state of any existing simulated orders."
    follow_up_requests_replenishment = False
    follow_up_authorizes_cancellation = False
    history = run_turn(
        session.service(run_id), session.model, session.checkpointer,
        run_id=run_id, scenario=scenario_name, thread_id=thread_id,
        prompt=follow_up, allow_order_writes=follow_up_requests_replenishment,
        allow_order_cancellations=follow_up_authorizes_cancellation,
    )
    """)

    markdown("receive-heading", """
    ## Advance the clock and receive due simulated orders

    Set a date using a sent order's recorded due date. This operator-only cell posts
    receipts through that date and simulates sales for each elapsed day. Sales on the
    destination date occur on the next advance. Repeat the same date to check that
    neither receipts nor sales are duplicated.
    """)
    code("receive-due", """
    from pprint import pprint

    advance_to = None  # Example: "2026-03-04". Use an actual due date from the outcome.
    if advance_to is None:
        raise ValueError("Choose a simulated date before advancing the clock.")
    posted = receive_due(run_id, date.fromisoformat(advance_to), connection=session.connection)
    print("Receipts posted:", posted)
    pprint(session.service(run_id).list_inventory(include_orders=True))
    """)

    markdown("close-heading", "## Close connections")
    code("close", "session.close()\nprint('Notebook connections closed.')")

    markdown("gradio-heading", """
    ## Exercise 2 · Launch Gradio in Colab

    Use this as an alternative to the notebook scenario cells. Close any open
    notebook session first. Add a separate strong `GRADIO_PASSWORD` in Colab Secrets.
    The generated link uses HTTP authentication with username `inventory`.
    """)
    code("launch-gradio", """
    launch_browser_ui = False  # Change to True to launch the authenticated interface.
    if launch_browser_ui:
        gradio_demo, gradio_session = launch_gradio(share=True)
    """)
    code("close-gradio", """
    if "gradio_demo" in globals():
        gradio_demo.close()
        gradio_session.close()
    """)

    return {
        "cells": cells,
        "metadata": {
            "colab": {"provenance": []},
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3.12"},
        },
        "nbformat": 4, "nbformat_minor": 5,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    output = json.dumps(build(), indent=1, ensure_ascii=False) + "\n"
    if args.check:
        if not OUTPUT.exists() or OUTPUT.read_text() != output:
            raise SystemExit("The notebook is out of date. Run scripts/build_notebook.py.")
    else:
        OUTPUT.write_text(output)


if __name__ == "__main__":
    main()
