import os
from contextlib import contextmanager
from typing import Iterator

import psycopg


def connect() -> psycopg.Connection:
    """Open a PostgreSQL connection using the API environment."""
    return psycopg.connect(
        host=os.environ["POSTGRES_HOST"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        dbname=os.environ["POSTGRES_DB"],
    )


def scope(db: psycopg.Connection, who: int | str, transaction: bool = True) -> None:
    """Tell row-level security whose rows to show: a patient ID, or queue, staff, roster or session."""
    db.execute("SELECT set_config('app.patient', %s, %s)", (str(who), transaction))


@contextmanager
def queue(db: psycopg.Connection) -> Iterator[None]:
    """Let a freed slot reach other waiting patients. A rollback also restores the earlier scope."""
    earlier, = db.execute("SELECT coalesce(current_setting('app.patient', true), '')").fetchone()
    scope(db, "queue")
    yield
    scope(db, earlier)
