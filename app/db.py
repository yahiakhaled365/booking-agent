import os

import psycopg


def connect() -> psycopg.Connection:
    """Open a PostgreSQL connection using the API environment."""
    return psycopg.connect(
        host=os.environ["POSTGRES_HOST"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        dbname=os.environ["POSTGRES_DB"],
    )
