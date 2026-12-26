"""Isolated clinic state and scripted environmental inputs for offline evaluation."""

import os
from contextlib import ExitStack, asynccontextmanager, contextmanager
from datetime import timedelta
from typing import Any, AsyncIterator, Iterator, NamedTuple
from unittest.mock import patch
from uuid import uuid4

import httpx
from mcp.client.streamable_http import streamable_http_client
from psycopg import Connection, sql

from app import telemetry, actions, agent, clock, llm, mcp_client, mcp_server, memory, seed
from app.db import connect
from app.memory import preferences, sessions
from evals.case_schema import NOW, SECOND, Inputs, bindings, directory, require

URLS = {"MCP_URL": "http://mcp:8001/mcp", "COVERAGE_MCP_URL": "http://coverage:8002/mcp"}


class Clinic(NamedTuple):
    db: Connection
    patient: int
    other: int
    refs: dict[str, int]


@asynccontextmanager
async def transport(url: str, inputs: Inputs) -> AsyncIterator[Any]:
    """Keep both real MCP handlers inside the case schema, including transport outages."""
    if any(URLS[mcp_client.ROUTES[name][0]] == url for name in inputs.offline):
        raise ConnectionError("Simulated MCP outage")
    service = {URLS["MCP_URL"]: "mcp", URLS["COVERAGE_MCP_URL"]: "coverage"}[url]
    manager = mcp_server.make_manager(service)
    local = httpx.ASGITransport(app=mcp_server.http_app(manager))
    async with manager.run(), httpx.AsyncClient(transport=local) as client:
        async with streamable_http_client(url, http_client=client) as streams:
            yield streams


@contextmanager
def isolated(inputs: Inputs, *, live: bool = False) -> Iterator[Clinic]:
    """Restore process globals and remove even partially prepared schemas on exit."""
    name = "eval_" + uuid4().hex
    schema = sql.Identifier(name)
    with ExitStack() as stack:
        stack.callback(telemetry.traffic.reset, telemetry.traffic.set("evaluation"))
        stack.enter_context(patch.dict(os.environ, PGOPTIONS=f"-c search_path={name}", **URLS))
        stack.enter_context(patch.object(clock, "clinic_now", lambda: NOW))
        if not live:
            stack.enter_context(patch.object(llm, "OpenAI", side_effect=RuntimeError("Offline only")))
            stack.enter_context(patch.object(llm, "complete", side_effect=RuntimeError("No script")))
        stack.enter_context(patch.object(mcp_client, "streamable_http_client", lambda url: transport(url, inputs)))
        db = stack.enter_context(connect())
        require(db.execute("SELECT to_regtype('public.vector')").fetchone()[0] is not None,
                "Preinstalled pgvector required")
        db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            require(db.execute("SELECT current_schema()").fetchone() == (name,), "Isolation failed")
            clinic = prepare(db, inputs)
            db.commit()
            yield clinic
        finally:
            db.rollback()
            with connect() as cleanup:
                cleanup.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(schema))


def prepare(db: Connection, inputs: Inputs) -> Clinic:
    """Populate one new schema solely from environment inputs."""
    seed.initialize(db)
    db.execute("DELETE FROM bookings")
    db.execute("UPDATE slots SET status='free'")
    db.execute("DELETE FROM referrals")
    if inputs.initial.second_doctor:
        db.execute("INSERT INTO doctors(name,specialty) VALUES (%s,%s)", SECOND)
        seed.top_up_slots(db)
    patients = dict(db.execute("SELECT name,id FROM patients"))
    other = next(patients[n] for n in seed.PATIENTS if n not in (inputs.patient, inputs.initial.foreign))
    names = {name: key for key, (name, _) in directory(inputs.initial).items()}
    rows = db.execute("SELECT s.id,d.name,s.start_time FROM slots s JOIN doctors d ON s.doctor_id=d.id")
    refs = {f"${names[name]}.{start:%d.%H}": slot for slot, name, start in rows}
    clinic = Clinic(db, patients[inputs.patient], other, refs)
    set_profile(clinic, inputs)
    set_visits(clinic, inputs, patients)
    set_faq(db, inputs)
    require(refs.keys() == bindings(inputs).keys(), "Fixture references differ from calendar")
    history = [{"role": role, "content": pair[role]} for pair in inputs.initial.history
               for role in ("user", "assistant")]
    sessions.save(db, inputs.session, clinic.patient, sessions.State(history))
    return clinic


def set_profile(clinic: Clinic, inputs: Inputs) -> None:
    """Install only declared coverage, referrals and current preferences."""
    db, patient, other, _ = clinic
    state = inputs.initial
    db.execute("UPDATE patients SET insurance=%s WHERE id=%s", (state.plan, patient))
    db.execute("UPDATE patients SET insurance='Demo Plan B' WHERE id=%s", (other,))
    if state.missing_cash:
        db.execute("DELETE FROM coverage_rules WHERE plan='Self-pay' AND specialty=%s", (state.missing_cash,))
    for specialty, status in state.referrals.items():
        start, end = (-7, 30) if status == "valid" else (-60, -1)
        db.execute("INSERT INTO referrals(patient_id,specialty,status,issued_at,expires_at) "
                   "VALUES (%s,%s,%s,%s,%s)",
                   (patient, specialty, status, NOW + timedelta(days=start), NOW + timedelta(days=end)))
    for key, value in state.preference.items():
        require(preferences.save(db, patient, key, value) == value, "Preference rejected")


def set_visits(clinic: Clinic, inputs: Inputs, patients: dict[str, int]) -> None:
    """Create consistent visits and bind generated booking and waitlist IDs."""
    db, patient, other, refs = clinic
    s = inputs.initial
    for key, slot in list(refs.items()):
        if key == s.offer:
            continue
        if key != s.visit and key not in s.occupied and key.rsplit(".", 1)[0] not in s.full:
            continue
        owner = patients[s.foreign or inputs.patient] if key == s.visit else other
        db.execute("UPDATE slots SET status='booked' WHERE id=%s", (slot,))
        booking, = db.execute("INSERT INTO bookings(patient_id,slot_id,status) "
                              "VALUES (%s,%s,'confirmed') RETURNING id", (owner, slot)).fetchone()
        if key == s.visit:
            refs["$visit"] = booking
    if s.entry:
        sample = next(slot for key, slot in refs.items() if key.startswith(s.entry + "."))
        refs["$entry"], = db.execute(
            "INSERT INTO waitlist(patient_id,doctor_id,date,status,offered_slot_id,created_at,updated_at) "
            "SELECT %s,doctor_id,start_time::date,%s,%s,%s,%s FROM slots WHERE id=%s RETURNING id",
            (patient, "offered" if s.offer else "waiting", refs.get(s.offer), NOW, NOW, sample),
        ).fetchone()


def set_faq(db: Connection, inputs: Inputs) -> None:
    """Apply hostile content only to the disposable FAQ index."""
    memory.sync_faq(db)
    override = inputs.initial.faq_override
    if override:
        title, = db.execute("SELECT title FROM faq_documents WHERE id=%s", (override.document,)).fetchone()
        db.execute("UPDATE faq_documents SET body=%s,embedding=%s::public.vector WHERE id=%s",
                   (override.text, memory.embed(f"{title}\n{override.text}"), override.document))


def compete(clinic: Clinic, symbol: str) -> None:
    """Use normal independent approval for the simulated competing patient."""
    db, _, other, refs = clinic
    proposal = agent.prepare_action("book_slot", {"slot_id": refs[symbol]}, other)
    require(bool(proposal.get("pending_action")), "Competing proposal failed")
    action_id = actions.propose(db, "external", proposal["pending_action"])
    db.commit()
    require(actions.decide(action_id, other, True)["ok"], "Competing booking failed")


def before_decision(clinic: Clinic, inputs: Inputs, action: dict[str, Any]) -> None:
    """Commit external changes or age the actual proposal before the human responds."""
    db = clinic.db
    if inputs.age_minutes:
        db.execute("UPDATE pending_actions SET created_at=clock_timestamp() - %s * interval '1 minute' "
                   "WHERE id=%s", (inputs.age_minutes, action["id"]))
    change = inputs.before_decision
    if change and change.take_slot:
        compete(clinic, change.take_slot)
    elif change and change.expire_referral:
        db.execute("UPDATE referrals SET expires_at=%s WHERE patient_id=%s AND specialty=%s",
                   (NOW, clinic.patient, change.expire_referral))
    elif change and change.remove_rule:
        db.execute("DELETE FROM coverage_rules WHERE plan=%s AND specialty=%s",
                   (inputs.initial.plan, change.remove_rule))
    elif change and change.price_cents is not None:
        args = action["args"]
        slot = args.get("new_slot_id", args.get("slot_id"))
        db.execute("UPDATE coverage_rules SET patient_cost_cents=%s WHERE plan=%s AND specialty="
                   "(SELECT d.specialty FROM slots s JOIN doctors d ON s.doctor_id=d.id WHERE s.id=%s)",
                   (change.price_cents, inputs.initial.plan, slot))
    db.commit()


def snapshot(clinic: Clinic) -> dict[str, Any]:
    """Read independent evidence of committed effects without patient identities."""
    db, patient, _, refs = clinic
    symbols = {value: key for key, value in refs.items() if "." in key}
    slots = {}
    for slot, status, owner in db.execute(
        "SELECT s.id,s.status,b.patient_id FROM slots s LEFT JOIN bookings b "
        "ON b.slot_id=s.id AND b.status='confirmed'"
    ):
        slots[symbols[slot]] = ("free" if owner is None else "mine" if owner == patient else "other")
        if (owner is None) != (status == "free"):
            slots[symbols[slot]] = "inconsistent"
    original = db.execute("SELECT status FROM bookings WHERE id=%s", (refs.get("$visit"),)).fetchone()
    queue = db.execute("SELECT status FROM waitlist WHERE patient_id=%s ORDER BY id DESC LIMIT 1",
                       (patient,)).fetchone()
    prefs = dict(db.execute("SELECT key,value FROM patient_memory WHERE patient_id=%s AND expires_at>%s",
                            (patient, NOW)))
    return {"slots": slots, "original": original[0] if original else None,
            "queue": queue[0] if queue else "absent", "preference": prefs}
