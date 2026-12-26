"""One short-lived, patient-owned conversation per session key."""

from contextlib import contextmanager
from datetime import timedelta
from typing import Any, Iterator, NamedTuple

from psycopg import Connection
from psycopg.types.json import Jsonb

from app import clock
from app.db import connect, scope

LIFETIME = timedelta(hours=24)
Message = dict[str, Any]


class State(NamedTuple):
    """Only routing hints and conversation evidence survive a turn."""

    messages: list[Message]
    specialist: str = ""
    workflow: str = ""


def recent(messages: list[Message], relevant: set[str] | None = None) -> list[Message]:
    """Keep complete assistant/tool groups, including multi-call responses."""
    tail = messages[-12:]
    current = max((i for i, item in enumerate(tail) if item["role"] == "user"), default=0)
    result = []
    for i, item in enumerate(tail):
        if item["role"] == "tool":
            continue
        calls = item.get("tool_calls", [])
        if relevant is not None and calls and i < current:
            if not any(call["function"]["name"] in relevant for call in calls):
                continue
        replies = tail[i + 1:i + 1 + len(calls)]
        if all(r["role"] == "tool" for r in replies) and (
            [r["tool_call_id"] for r in replies] == [c["id"] for c in calls]
        ):
            result.extend([item, *replies])
    return result


def cleanup(db: Connection) -> None:
    """Skip active sessions even when maintenance coincides with a slow turn."""
    db.execute("""
        DELETE FROM chat_sessions WHERE updated_at <= %s
        AND pg_try_advisory_xact_lock(hashtextextended(session_id, current_schema()::regnamespace::oid::bigint))
    """, (clock.clinic_now() - LIFETIME,))


def load(db: Connection, session: str, patient: int) -> State:
    """Start empty on expiry and reject reuse of an active key by another patient."""
    row = db.execute("""
        SELECT patient_id, messages, specialist, workflow FROM chat_sessions
        WHERE session_id=%s AND updated_at > %s
    """, (session, clock.clinic_now() - LIFETIME)).fetchone()
    if not row:
        return State([])
    if row[0] != patient:
        raise RuntimeError("Session belongs to another patient.")
    return State(*row[1:])


@contextmanager
def turn(session: str, patient: int) -> Iterator[tuple[Connection, State]]:
    """Fail fast on contention. Closing this unpooled connection releases its lock."""
    with connect() as db:
        db.autocommit = True
        locked, = db.execute("""
            SELECT pg_try_advisory_lock(hashtextextended(%s, current_schema()::regnamespace::oid::bigint))
        """, (session,)).fetchone()
        if not locked:
            raise RuntimeError("Session busy. Retry after the current turn.")
        # Refuse a foreign session before any paid call. Afterwards its row is invisible.
        scope(db, "session", transaction=False)
        owner = db.execute("SELECT patient_id FROM chat_sessions WHERE session_id=%s", (session,)).fetchone()
        if owner and owner[0] != patient:
            raise RuntimeError("Session belongs to another patient.")
        scope(db, patient, transaction=False)
        if not db.execute("SELECT 1 FROM patients WHERE id=%s", (patient,)).fetchone():
            raise RuntimeError("Patient not found.")
        yield db, load(db, session, patient)


def save(db: Connection, session: str, patient: int, state: State) -> None:
    """Write the bounded history alongside the proposal and turn audit."""
    now = clock.clinic_now()
    changed = db.execute("""
        INSERT INTO chat_sessions(session_id,patient_id,messages,specialist,workflow,updated_at)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (session_id) DO UPDATE SET
            patient_id=excluded.patient_id, messages=excluded.messages,
            specialist=excluded.specialist, workflow=excluded.workflow, updated_at=excluded.updated_at
        WHERE chat_sessions.patient_id=excluded.patient_id OR chat_sessions.updated_at <= %s
    """, (session, patient, Jsonb(recent(state.messages)), state.specialist, state.workflow,
          now, now - LIFETIME)).rowcount
    if not changed:
        raise RuntimeError("Session belongs to another patient.")
