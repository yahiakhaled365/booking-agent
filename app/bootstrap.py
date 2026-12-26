"""One-shot owner job: migrate, seed and grant. Running services never hold these rights."""

import os
from pathlib import Path

from psycopg import Connection, sql

from app import usage
from app.db import connect
from app.memory import sessions, sync_faq
from app.memory.preferences import delete_expired
from app.seed import initialize, top_up_slots

ROLES = {"clinic_app": "APP_DB_PASSWORD", "clinic_schedule": "MCP_DB_PASSWORD",
         "clinic_coverage": "COVERAGE_DB_PASSWORD"}
LEDGER = """
    REVOKE ALL ON ALL TABLES IN SCHEMA accounting FROM clinic_app;
    GRANT USAGE ON SCHEMA accounting TO clinic_app;
    GRANT SELECT ON accounting.budget, accounting.campaigns, accounting.samples,
        accounting.attempts, accounting.balance TO clinic_app;
    GRANT INSERT ON accounting.attempts TO clinic_app;
    GRANT UPDATE (status, provider_model, prompt_tokens, completion_tokens, latency_ms, cost)
        ON accounting.attempts TO clinic_app;
    -- Row locks need an UPDATE privilege. The ceiling itself stays read-only.
    GRANT UPDATE (singleton) ON accounting.budget TO clinic_app;
"""


def grant(db: Connection) -> None:
    """Create missing roles, then reset their rights in the current schema."""
    db.execute("SELECT pg_advisory_xact_lock(90702)")
    for role in ROLES:
        if not db.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone():
            db.execute(sql.SQL("CREATE ROLE {} NOSUPERUSER NOCREATEDB NOCREATEROLE").format(sql.Identifier(role)))
    schema, = db.execute("SELECT current_schema()").fetchone()
    script = Path(__file__).with_name("roles.sql").read_text()
    db.execute(sql.SQL(script).format(schema=sql.Identifier(schema)))


def enable_logins(db: Connection) -> None:
    """Give each service its own password, refusing blanks and reuse."""
    secrets = {role: os.environ[name] for role, name in ROLES.items()}
    if not all(secrets.values()) or len({*secrets.values(), os.environ["POSTGRES_PASSWORD"]}) != 4:
        raise RuntimeError("Set a different password for every database role")
    for role, secret in secrets.items():
        db.execute(sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(secret)))


def main() -> None:
    """Prepare the clinic before any service starts."""
    with connect() as db:
        # Bootstrap accounting only for a brand-new clinic. Never recreate a missing ledger.
        fresh, = db.execute("""
            SELECT to_regclass('public.patients') IS NULL AND to_regnamespace('accounting') IS NULL
        """).fetchone()
        if fresh:
            with usage.ledger(initialize=True):
                pass
        initialize(db)
        delete_expired(db)
        sessions.cleanup(db)
        top_up_slots(db)
        sync_faq(db)
        grant(db)
        if db.execute("SELECT to_regnamespace('accounting') IS NOT NULL").fetchone()[0]:
            db.execute(LEDGER)
        enable_logins(db)
    print("Clinic ready")


if __name__ == "__main__":
    main()
