"""Operator-only controls for notebook cells, separate from the model tool registry."""

from contextlib import nullcontext
from datetime import date
from typing import Literal
from uuid import UUID

from .service import secret

Scenario = Literal["disruption", "anomaly", "consolidation", "budget", "injection"]


def _operator_connection():
    import psycopg

    dsn = secret("INVENTORY_OPERATOR_DATABASE_URL")
    try:
        return psycopg.connect(dsn, connect_timeout=10)
    except psycopg.Error:
        raise RuntimeError("Could not connect to the operator database") from None


def reset_scenario(scenario: Scenario, *, message_seed: int | None = None, connection=None) -> UUID:
    """Reset the demo fixtures and return a new run UUID using the operator's database role."""
    scope = nullcontext(connection) if connection is not None else _operator_connection()
    with scope as db, db.transaction():
        row = db.execute("select inventory.reset_demo(%s) as run_id", (scenario,)).fetchone()
        run_id = row["run_id"] if isinstance(row, dict) else row[0]
        if message_seed is not None:
            db.execute("select inventory.set_message_seed(%s, %s)", (run_id, message_seed))
        return run_id


def advance_clock(run_id: UUID | str, advance_to: date, *, connection) -> None:
    """Simulate intervening sales and post receipts through the destination day."""
    connection.execute("select inventory.advance_clock(%s, %s)", (UUID(str(run_id)), advance_to))


def receive_due(run_id: UUID | str, advance_to: date | None = None, *, connection=None) -> int:
    """Post due receipts and count all receipts posted during an optional advance."""
    run = UUID(str(run_id))
    scope = nullcontext(connection) if connection is not None else _operator_connection()
    with scope as db, db.transaction():
        if advance_to is not None:
            db.execute("select inventory.lock_run(%s)", (run,))
            sql = "select count(*) as received from inventory.purchase_orders where run_id=%s and status='received'"
            before = db.execute(sql, (run,)).fetchone()
            advance_clock(run, advance_to, connection=db)
        row = db.execute("select inventory.receive_due_orders(%s) as received", (run,)).fetchone()
        if advance_to is not None:
            after = db.execute(sql, (run,)).fetchone()
            return after["received"] - before["received"] if isinstance(after, dict) else after[0] - before[0]
        return row["received"] if isinstance(row, dict) else row[0]
