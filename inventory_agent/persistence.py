"""Checkpoint connection and Colab session lifecycle."""

from urllib.parse import urlsplit
from uuid import UUID

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from .graph import initialize_model
from .service import InventoryService, make_inventory_client, secret

CHECKPOINT_VERSIONS = tuple(range(10))


def session_pooler_parameters(uri: str, supabase_url: str) -> dict:
    try:
        if urlsplit(uri).scheme not in ("postgresql", "postgres"):
            raise ValueError
        params = conninfo_to_dict(uri)
        host = params.get("host", "")
        api = urlsplit(supabase_url)
        api_host = api.hostname or ""
        reference, dot, domain = api_host.partition(".")
        if (not host.endswith(".pooler.supabase.com") or "," in host or params.get("port") != "5432"
                or params.get("hostaddr") or not dot or domain != "supabase.co"
                or api.scheme != "https" or not params.get("user", "").endswith(f".{reference}")):
            raise ValueError
        params.setdefault("sslmode", "require")
        if params["sslmode"] not in ("require", "verify-ca", "verify-full"):
            raise ValueError
    except (ValueError, psycopg.Error):
        raise ValueError("SUPABASE_DB_URI must be the selected SUPABASE_URL project's SSL Session pooler URI on port 5432.") from None
    return params


def checkpoint_saver(connection) -> PostgresSaver:
    """Use the pre-applied checkpoint migration. Never create or upgrade tables here."""
    try:
        connection.execute("set search_path to inventory_checkpoints, pg_catalog")
        connection.execute("set statement_timeout to '15s'")
        schema = connection.execute("select current_schema() as name").fetchone()["name"]
        if schema != "inventory_checkpoints":
            raise RuntimeError("Apply the inventory_checkpoints migration before opening the notebook.")
        rows = connection.execute("select v from inventory_checkpoints.checkpoint_migrations order by v").fetchall()
        tables = connection.execute("""
            select count(*) as count from information_schema.tables
            where table_schema='inventory_checkpoints'
            and table_name in ('checkpoints','checkpoint_blobs','checkpoint_writes')
        """).fetchone()["count"]
    except psycopg.Error:
        raise RuntimeError("Cannot read the checkpoint schema. Verify the migration and database role.") from None
    if (tuple(row["v"] for row in rows) != CHECKPOINT_VERSIONS
            or len(PostgresSaver.MIGRATIONS) != len(CHECKPOINT_VERSIONS) or tables != 3):
        raise RuntimeError("Expected the pre-applied PostgresSaver 3.2.1 checkpoint schema at versions 0–9.")
    return PostgresSaver(connection)


def connect_checkpoint(uri: str, supabase_url: str):
    parameters = session_pooler_parameters(uri, supabase_url)
    parameters["connect_timeout"] = 10
    try:
        connection = psycopg.connect(**parameters, autocommit=True, prepare_threshold=0, row_factory=dict_row)
    except (psycopg.Error, TypeError):
        raise RuntimeError("Cannot connect to the Supabase session pooler. Check the URI, password and SSL settings.") from None
    try:
        return connection, checkpoint_saver(connection)
    except Exception:
        connection.close()
        raise


def colab_secret(name: str) -> str:
    try:
        from google.colab import userdata
        value = userdata.get(name)
    except Exception:
        value = None
    if not value:
        raise RuntimeError(f"Set {name} in Colab Secrets and enable notebook access.")
    return value


class NotebookSession:
    def __init__(self, connection, checkpointer, client):
        self.connection = connection
        self.checkpointer = checkpointer
        self._client = client
        self.model = None

    def service(self, run_id: UUID | str) -> InventoryService:
        return InventoryService(self._client, run_id)

    def current_run(self) -> dict:
        try:
            state = self.connection.execute(
                "select run_id, scenario, simulated_date, deadline, budget from inventory.demo_state where singleton"
            ).fetchone()
        except psycopg.Error:
            raise RuntimeError("Cannot read the active demo run. Check the inventory migrations and operator role.") from None
        if state is None:
            raise RuntimeError("No active inventory demo run. Check the Stage 1 seed migration.")
        return state

    def close(self) -> None:
        self.connection.close()
        try:
            self._client.postgrest.session.close()
        finally:
            if self.model is not None:
                self.model.root_client.close()


def open_notebook_session() -> NotebookSession:
    return open_inventory_session(colab_secret)


def open_inventory_session(read_secret=secret) -> NotebookSession:
    api_key = read_secret("OPENAI_API_KEY")
    model_name = read_secret("OPENAI_MODEL")
    api_url = read_secret("SUPABASE_URL")
    supabase_key = read_secret("SUPABASE_KEY")
    connection, checkpointer = connect_checkpoint(read_secret("SUPABASE_DB_URI"), api_url)
    try:
        client = make_inventory_client(api_url, supabase_key)
    except RuntimeError:
        connection.close()
        raise
    session = NotebookSession(connection, checkpointer, client)
    try:
        # Verify the live Supabase RPCs before the model preflight, without writing or resetting.
        session.service(session.current_run()["run_id"]).list_inventory(include_orders=True)
        session.model = initialize_model(model_name, api_key)
    except Exception:
        session.close()
        raise
    return session
