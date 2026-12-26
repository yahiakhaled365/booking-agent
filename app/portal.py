"""Logins, patient-scoped reads and staff-only case management."""

import hashlib
import os
import secrets
from typing import Any, Literal, NamedTuple
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException
from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from app import accounts, actions, agent, clock, seed, tools, waitlist
from app.db import connect, scope
from app.memory import sessions

router = APIRouter()
Record = dict[str, Any]


class Patient(NamedTuple):
    id: int
    session: str


class Login(BaseModel):
    patient_id: int = Field(gt=0)
    resume: bool = True


class Credentials(BaseModel):
    username: str = Field(pattern=accounts.USERNAME)
    password: str = Field(min_length=1, max_length=200)


class Message(BaseModel):
    message: str = Field(min_length=1, max_length=3000)
    mode: Literal["assisted", "guided"] = "assisted"
    request_id: UUID


def digest(token: str) -> str:
    """Store only the digest of the random demo session credential."""
    return hashlib.sha256(token.encode()).hexdigest()


def demo() -> bool:
    """Impersonation of synthetic patients needs an explicit setting."""
    return os.getenv("DEMO_MODE") == "1"


def patient(x_session_token: str = Header("")) -> Patient:
    """Derive both identifiers server-side on every patient request."""
    with connect() as db:
        row = db.execute("SELECT patient_id,session_id FROM portal_sessions WHERE token_hash=%s "
                         "AND expires_at>now() AND (username IS NOT NULL OR %s)",
                         (digest(x_session_token), demo())).fetchone()
    if not row:
        raise HTTPException(401, "Sign in again")
    return Patient(*row)


def staff(x_staff_token: str = Header("")) -> str:
    """Identify the individual staff member behind every request."""
    with connect() as db:
        row = db.execute("SELECT username FROM staff_sessions WHERE token_hash=%s AND expires_at>now()",
                         (digest(x_staff_token),)).fetchone()
    if not row:
        raise HTTPException(403, "Staff access required")
    return row[0]


def open_session(db: Connection, patient_id: int, username: str | None, resume: bool) -> Record:
    """Issue a token and resume only a conversation opened by the same login."""
    token = secrets.token_urlsafe(32)
    scope(db, patient_id)
    row = db.execute("""
        SELECT c.session_id FROM chat_sessions c JOIN portal_sessions p USING (session_id,patient_id)
        WHERE patient_id=%s AND username IS NOT DISTINCT FROM %s AND updated_at>%s
        ORDER BY updated_at DESC LIMIT 1
    """, (patient_id, username, clock.clinic_now() - sessions.LIFETIME)).fetchone() if resume else None
    db.execute("DELETE FROM portal_sessions WHERE expires_at<=now()")
    db.execute("DELETE FROM portal_requests WHERE created_at < now()-interval '24 hours'")
    session = row[0] if row else f"portal:{uuid4()}"
    db.execute("INSERT INTO portal_sessions(token_hash,session_id,patient_id,username) VALUES (%s,%s,%s,%s)",
               (digest(token), session, patient_id, username))
    return {"token": token, "session_id": session, "patient_id": patient_id}


def refuse(status: str) -> None:
    """Report failures only after the attempt has been committed."""
    if status == "locked":
        raise HTTPException(429, "Too many attempts. Try again in 15 minutes.")
    if status != "ok":
        raise HTTPException(401, "Incorrect username or password")


@router.post("/login")
def sign_in(body: Credentials) -> Record:
    """Bind the session and its conversation to the account's own patient."""
    with connect() as db:
        status, owner = accounts.authenticate(db, body.username, body.password, staff=False)
        result = open_session(db, owner, body.username, True) if status == "ok" else {}
    refuse(status)
    return result


@router.post("/staff/login")
def staff_sign_in(body: Credentials) -> Record:
    """Give each staff member a separate, expiring credential."""
    token = secrets.token_urlsafe(32)
    with connect() as db:
        status, _ = accounts.authenticate(db, body.username, body.password, staff=True)
        db.execute("DELETE FROM staff_sessions WHERE expires_at<=now()")
        if status == "ok":
            db.execute("INSERT INTO staff_sessions(token_hash,username) VALUES (%s,%s)",
                       (digest(token), body.username))
    refuse(status)
    return {"token": token}


@router.post("/logout")
def sign_out(x_session_token: str = Header(""), x_staff_token: str = Header("")) -> Record:
    """End whichever session the caller holds."""
    with connect() as db:
        db.execute("DELETE FROM portal_sessions WHERE token_hash=%s", (digest(x_session_token),))
        db.execute("DELETE FROM staff_sessions WHERE token_hash=%s", (digest(x_staff_token),))
    return {"ok": True}


@router.get("/demo/patients")
def patients() -> list[Record]:
    """List the synthetic roster, or nothing when patients must sign in."""
    if not demo():
        return []
    with connect() as db:
        scope(db, "roster")
        return [{"id": i, "name": n} for i, n in db.execute(
            "SELECT id,name FROM patients WHERE name=ANY(%s) ORDER BY name", (seed.PATIENTS,))]


@router.post("/demo/session")
def login(body: Login) -> Record:
    """Resume only this demo patient's latest active portal conversation."""
    if body.patient_id not in {p["id"] for p in patients()}:
        raise HTTPException(404, "Unknown demo patient")
    with connect() as db:
        return open_session(db, body.patient_id, None, body.resume)


@router.post("/me/new")
def new_conversation(who: Patient = Depends(patient), x_session_token: str = Header("")) -> Record:
    """Start with a clean history while keeping the signed-in identity."""
    with connect() as db:
        db.execute("UPDATE portal_sessions SET session_id=%s WHERE token_hash=%s",
                   (f"portal:{uuid4()}", digest(x_session_token)))
    return {"ok": True}


def appointment(db: Connection, owner: int, args: Record) -> list[Record]:
    """Read the owner's original visit and the selected replacement in display order."""
    with db.cursor(row_factory=dict_row) as cur:
        return cur.execute("""
            SELECT d.name AS doctor_name,d.specialty,s.start_time
            FROM slots s JOIN doctors d ON d.id=s.doctor_id
            WHERE s.id=(SELECT slot_id FROM bookings WHERE id=%s AND patient_id=%s) OR s.id=%s
            ORDER BY s.id=%s
        """, (args.get("booking_id"), owner, args.get("new_slot_id", args.get("slot_id")),
              args.get("new_slot_id", args.get("slot_id")))).fetchall()


def reviews(db: Connection, who: Patient) -> list[Record]:
    """Expose open reviews plus recent decisions with database-clock expiry."""
    with db.cursor(row_factory=dict_row) as cur:
        rows = cur.execute("""
            SELECT id,tool,args,estimated_cost_cents,referral_required,execution_succeeded,
              created_at+interval '10 minutes' AS expires_at,
              CASE WHEN status='pending' AND created_at+interval '10 minutes' <= clock_timestamp()
                   THEN 'expired' ELSE status END AS status
            FROM pending_actions WHERE patient_id=%s AND session_id=%s
            ORDER BY (status='pending' AND created_at+interval '10 minutes'>now()) DESC,id DESC
        """, who).fetchall()
    for item in rows:
        args = item.pop("args")
        if item["tool"] in tools.WRITE_ACTIONS:
            item["visits"] = appointment(db, who.id, args)
        else:
            item["change"] = args
    return rows


@router.get("/me")
def dashboard(who: Patient = Depends(patient)) -> Record:
    """Refresh the workspace without a model call or returning raw tool messages."""
    with connect() as db:
        scope(db, who.id)
        now = clock.clinic_now()
        state = sessions.load(db, who.session, who.id)
        history = [{"role": m["role"], "content": m["content"]} for m in state.messages
                   if m["role"] in ("user", "assistant") and not m.get("tool_calls")]
        visits = tools.ops.get_my_bookings(db, tools.ops.MyBookings(), who.id)["data"]
        prefs = dict(db.execute("SELECT key,value FROM patient_memory WHERE patient_id=%s "
                                "AND expires_at>%s", (who.id, now)).fetchall())
        feedback = db.execute("SELECT feedback FROM portal_requests WHERE session_id=%s "
                              "ORDER BY created_at DESC LIMIT 1", (who.session,)).fetchone()
        return {"history": history, "actions": reviews(db, who), "preferences": prefs,
                "profile": tools.ops.get_my_profile(db, tools.ops.MyProfile(), who.id)["data"],
                "waitlist": waitlist.active_entries(db, who.id),
                "visits": [v for v in visits if v["start_time"] > now.strftime("%Y-%m-%d %H:%M")],
                "feedback": feedback[0] if feedback else None, "architecture": agent.ARCHITECTURE}


def feedback(result: Record) -> Record:
    """Allowlist interaction evidence and never forward exception text."""
    trace = result["trace"]
    errors = [c["error"] for step in trace for c in step["summary"] if c.get("error")]
    if result["stop_reason"] == "error":
        code = result["reply"].split(":")[0]
        errors.append(code if code in {"BUDGET_EXHAUSTED", "QUOTA_EXHAUSTED", "ACCOUNTING_PENDING",
                                       "ACCOUNTING_UNCERTAIN", "LLM_ERROR"} else "SERVICE_ERROR")
    return {"confidence": None if result["stop_reason"] == "error" else result.get("confidence"),
            "escalated": result.get("escalated"),
            "stop": result["stop_reason"], "errors": errors,
            "steps": [{"role": s["specialist"], "tools": [c["tool"] for c in s["summary"]
                       if c["tool"] in tools.TOOLS]} for s in trace]}


@router.post("/me/chat")
def submit(body: Message, who: Patient = Depends(patient)) -> Record:
    """Claim each user submission before any provider or business operation."""
    with connect() as db:
        if not db.execute("INSERT INTO portal_requests(session_id,request_id) VALUES (%s,%s) "
                          "ON CONFLICT DO NOTHING", (who.session, body.request_id)).rowcount:
            raise HTTPException(409, "Already submitted")
    token = agent.GUIDED.set(body.mode == "guided")
    try:
        result = agent.run_agent(who.id, who.session, body.message, os.environ["MODEL_SMALL"])
    finally:
        agent.GUIDED.reset(token)
    safe = feedback(result)
    with connect() as db:
        db.execute("UPDATE portal_requests SET feedback=%s WHERE session_id=%s AND request_id=%s",
                   (Jsonb(safe), who.session, body.request_id))
    return safe


def check_action(action_id: int, who: Patient) -> None:
    """Restrict review decisions to the patient's specific conversation."""
    with connect() as db:
        scope(db, who.id)
        if not db.execute("SELECT 1 FROM pending_actions WHERE id=%s AND patient_id=%s AND session_id=%s",
                          (action_id, *who)).fetchone():
            raise HTTPException(404, "Review unavailable")


@router.get("/staff/cases")
def cases(user: str = Depends(staff)) -> list[Record]:
    """Return selected user context and event labels without raw audit payloads."""
    with connect() as db, db.cursor(row_factory=dict_row) as cur:
        scope(db, "staff")
        accounts.record(db, user, "cases_viewed")
        rows = cur.execute("""
            SELECT e.id,e.ts,e.reason,e.status,e.context,e.session_id,e.patient_id,p.name
            FROM escalations e JOIN patients p ON p.id=e.patient_id
            ORDER BY (e.status='open') DESC,e.id DESC
        """).fetchall()
        for row in rows:
            context = row.pop("context")
            row["requests"] = [m["content"] for m in context.get("messages", [])
                               if m["role"] == "user"][-2:]
            row["events"] = cur.execute("""
                SELECT ts,event,detail->>'tool' AS tool,detail->>'outcome' AS outcome,
                       detail->>'error' AS error,detail->>'note' AS note
                FROM audit_log WHERE session_id=%s AND patient_id=%s ORDER BY id DESC LIMIT 15
            """, (row.pop("session_id"), row.pop("patient_id"))).fetchall()
        return rows


class Resolution(BaseModel):
    note: str = Field(min_length=1, max_length=300, pattern=r"\S")


@router.post("/staff/cases/{case_id}/resolve")
def resolve(case_id: int, body: Resolution, user: str = Depends(staff)) -> Record:
    """Close once and append an audit record in the same transaction."""
    with connect() as db:
        scope(db, "staff")
        row = db.execute("UPDATE escalations SET status='closed' WHERE id=%s AND status='open' "
                         "RETURNING session_id,patient_id", (case_id,)).fetchone()
        if not row:
            raise HTTPException(409, "Case unavailable")
        actions.audit(db, *row, "staff_resolved", {"id": case_id, "staff": user, "note": body.note.strip()})
    return {"status": "closed"}
