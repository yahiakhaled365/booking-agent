"""Phase 13B: individual logins, database privileges and MCP service tokens."""

import asyncio
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import Connection

import setup_env
from app import accounts, bootstrap, mcp_client, mcp_server
from app.db import connect, queue, scope
from app.main import app

PASSWORD = "synthetic-" + uuid4().hex


@pytest.fixture
def client(clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Two patients and one staff member with demo selection switched off."""
    monkeypatch.setenv("DEMO_MODE", "0")
    for name, patient in (("amal", 1), ("basma", 2), ("nurse", None)):
        accounts.replace(clinic, name, PASSWORD, patient)
    clinic.commit()
    return TestClient(app)


def sign_in(client: TestClient, name: str, password: str = PASSWORD, path: str = "/login") -> httpx.Response:
    """Send one login attempt."""
    return client.post(path, json={"username": name, "password": password})


def test_patient_login(client: TestClient, clinic: Connection) -> None:
    """A login reaches only its own patient, resumes its own chat and ends on sign out."""
    first, other = (sign_in(client, name).json() for name in ("amal", "basma"))
    assert (first["patient_id"], other["patient_id"]) == (1, 2)
    headers = {"X-Session-Token": first["token"]}
    assert client.get("/me", headers=headers).json()["profile"]["name"] == "Amal Noor"
    client.post("/me/chat", headers=headers, json={"message": "Emergency", "request_id": str(uuid4())})
    assert sign_in(client, "amal").json()["session_id"] == first["session_id"]
    assert not client.get("/me", headers={"X-Session-Token": other["token"]}).json()["history"]
    stolen = {"patient_id": 1, "session_id": first["session_id"], "message": "hi"}
    assert client.post("/chat", headers={"X-Session-Token": other["token"]}, json=stolen).status_code == 403
    client.post("/me/new", headers=headers)
    assert not client.get("/me", headers=headers).json()["history"]
    assert client.get("/staff/cases", headers={"X-Staff-Token": first["token"]}).status_code == 403
    client.post("/logout", headers=headers)
    assert client.get("/me", headers=headers).status_code == 401


def test_demo_switch(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Existing demo tokens stop working as soon as demo mode is off."""
    assert client.get("/demo/patients").json() == []
    assert client.post("/demo/session", json={"patient_id": 1}).status_code == 404
    monkeypatch.setenv("DEMO_MODE", "1")
    headers = {"X-Session-Token": client.post("/demo/session", json={"patient_id": 1}).json()["token"]}
    assert client.get("/me", headers=headers).status_code == 200
    monkeypatch.setenv("DEMO_MODE", "0")
    assert client.get("/me", headers=headers).status_code == 401


def test_roles_and_lockout(client: TestClient, clinic: Connection) -> None:
    """Login types are separate. Repeated failures block even the right password."""
    assert sign_in(client, "nurse").status_code == 401
    assert sign_in(client, "amal", path="/staff/login").status_code == 401
    assert sign_in(client, "secret-typed-as-name").status_code == 401
    for _ in range(accounts.MAX_FAILURES):
        assert sign_in(client, "basma", "wrong").status_code == 401
    assert sign_in(client, "basma").status_code == 429
    assert sign_in(client, "amal").status_code == 200
    log = str(clinic.execute("SELECT username,event FROM access_log").fetchall())
    assert "secret-typed" not in log and PASSWORD not in log


def test_replaced_account(client: TestClient, clinic: Connection) -> None:
    """A password reset ends sessions that used the old password."""
    headers = {"X-Staff-Token": sign_in(client, "nurse", path="/staff/login").json()["token"]}
    assert client.get("/staff/cases", headers=headers).status_code == 200
    accounts.replace(clinic, "nurse", PASSWORD + "new", None)
    clinic.commit()
    assert client.get("/staff/cases", headers=headers).status_code == 403
    assert sign_in(client, "nurse", path="/staff/login").status_code == 401
    with pytest.raises(ValueError):
        accounts.replace(clinic, "nurse", "short", None)


@pytest.mark.parametrize("role,query", [
    ("clinic_app", "UPDATE slots SET start_time=now()"),
    ("clinic_app", "UPDATE coverage_rules SET patient_cost_cents=0"),
    ("clinic_app", "UPDATE patients SET insurance='Demo Plan A'"),
    ("clinic_app", "DELETE FROM bookings"),
    ("clinic_app", "DELETE FROM audit_log"),
    ("clinic_app", "UPDATE audit_log SET event='x'"),
    ("clinic_app", "INSERT INTO accounts VALUES ('intruder','x',true,NULL)"),
    ("clinic_app", "UPDATE faq_documents SET body='x'"),
    ("clinic_app", "ALTER TABLE audit_log DISABLE TRIGGER ALL"),
    ("clinic_app", "CREATE TABLE extra(id integer)"),
    ("clinic_schedule", "SELECT * FROM patients"),
    ("clinic_schedule", "UPDATE slots SET status='free'"),
    ("clinic_coverage", "SELECT * FROM slots"),
    ("clinic_coverage", "UPDATE coverage_rules SET covered=true"),
])
def test_privileges(clinic: Connection, role: str, query: str) -> None:
    """A compromised service cannot reach beyond its own job."""
    clinic.execute(f"SET ROLE {role}")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        clinic.execute(query)


@pytest.mark.parametrize("role,name,args", [
    ("clinic_schedule", "check_availability", {}),
    ("clinic_coverage", "check_coverage", {"plan": "Demo Plan B", "specialty": "cardiology"}),
])
def test_service_reads(clinic: Connection, role: str, name: str, args: dict) -> None:
    """Each MCP role can still perform its one read."""
    model, operation = mcp_server.TOOLS[name]
    clinic.execute(f"SET ROLE {role}")
    assert operation(clinic, model(**args))["ok"]


def test_application_role(clinic: Connection) -> None:
    """The shared fixture really runs application code without owner rights."""
    with connect() as db:
        assert db.execute("SELECT current_user").fetchone() == ("clinic_app",)
        assert db.execute("SELECT count(*) FROM patients").fetchone() == (0,)


PRIVATE = ("patients", "chat_sessions", "referrals", "patient_memory", "bookings", "pending_actions",
           "audit_log", "escalations", "waitlist")


@pytest.fixture
def two_patients(clinic: Connection) -> Connection:
    """Give patients 1 and 2 one row in every private table."""
    for who in (1, 2):
        now = "2026-12-20"
        clinic.execute("DELETE FROM referrals WHERE patient_id=%s", (who,))
        for table, columns, values in (
                ("chat_sessions", "session_id,messages,specialist,workflow,updated_at", (f"s{who}", "[]", "", "", now)),
                ("referrals", "specialty,status,issued_at,expires_at", ("cardiology", "valid", now, "2027-01-20")),
                ("patient_memory", "key,value,created_at,expires_at", ("language", "Arabic", now, "2027-01-20")),
                ("bookings", "slot_id,status", (who, "cancelled")),
                ("pending_actions", "session_id,tool,args", (f"s{who}", "book_slot", "{}")),
                ("audit_log", "session_id,event,detail", (f"s{who}", "x", "{}")),
                ("escalations", "session_id,reason,context", (f"s{who}", "x", "{}")),
                ("waitlist", "doctor_id,date,status,created_at,updated_at", (1, now, "waiting", now, now))):
            marks = ",".join(["%s"] * (len(values) + 1))
            clinic.execute(f"INSERT INTO {table}(patient_id,{columns}) VALUES ({marks})", (who, *values))
    clinic.commit()
    return clinic


@pytest.mark.parametrize("table", PRIVATE)
def test_row_security(two_patients: Connection, table: str) -> None:
    """A query that forgets its patient filter still returns only the current patient's rows."""
    owner = "id" if table == "patients" else "patient_id"
    with connect() as db:
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        scope(db, 1)
        assert db.execute(f"SELECT DISTINCT {owner} FROM {table}").fetchall() == [(1,)]
        db.commit()
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)


def test_row_security_writes(two_patients: Connection) -> None:
    """One patient cannot change or create rows for another."""
    with connect() as db:
        scope(db, 1)
        assert db.execute("UPDATE bookings SET status='cancelled' WHERE patient_id=2").rowcount == 0
        assert db.execute("UPDATE waitlist SET status='removed' WHERE patient_id=2").rowcount == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("INSERT INTO bookings(patient_id,slot_id,status) VALUES (2,3,'confirmed')")


def test_shared_scopes(two_patients: Connection) -> None:
    """Queue, staff and roster work reaches only the tables that job needs."""
    reach = {"queue": {"patients", "referrals", "waitlist", "audit_log"},
             "staff": {"patients", "escalations", "audit_log"}, "roster": {"patients"}, "session": {"chat_sessions"}}
    with connect() as db:
        for who, tables in reach.items():
            scope(db, who)
            seen = {t for t in PRIVATE if db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] > 1}
            assert seen == tables
        scope(db, 1)
        with queue(db):
            assert db.execute("SELECT count(DISTINCT patient_id) FROM waitlist").fetchone()[0] > 1
        assert db.execute("SELECT DISTINCT patient_id FROM waitlist").fetchall() == [(1,)]


def test_service_passwords(clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Blank or shared database passwords stop the bootstrap job."""
    for name in bootstrap.ROLES.values():
        monkeypatch.setenv(name, "same")
    with pytest.raises(RuntimeError):
        bootstrap.enable_logins(clinic)


@pytest.mark.parametrize("server,header,status", [
    ("right", "Bearer right", 200), ("right", "Bearer wrong", 401), ("right", "", 401), ("", "Bearer ", 401),
])
def test_service_token(server: str, header: str, status: int) -> None:
    """Only the matching token passes, and an unset token refuses everyone."""
    async def inner(scope: dict, receive: object, send: object) -> None:
        """Stand in for the MCP transport."""
        await mcp_server.PlainTextResponse("ok")(scope, receive, send)

    async def send() -> tuple[int, int]:
        """Call the protected route and the open health probe."""
        transport = httpx.ASGITransport(app=mcp_server.authenticated(inner, server))
        async with httpx.AsyncClient(transport=transport, base_url="http://mcp:8001") as http:
            reply = await http.post("/mcp", headers={"authorization": header})
            return reply.status_code, (await http.get("/health")).status_code

    assert asyncio.run(send()) == (status, 200)


def test_client_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """The client sends each service only its own token."""
    seen = []

    def client(headers: dict) -> None:
        """Capture headers before any connection."""
        seen.append(headers["authorization"])
        raise ConnectionError

    monkeypatch.setattr(mcp_client, "create_mcp_http_client", client)
    for prefix in ("", "COVERAGE_"):
        monkeypatch.setenv(prefix + "MCP_URL", "http://" + (prefix or "MCP"))
        monkeypatch.setenv(prefix + "MCP_TOKEN", prefix + "token")

    async def attempt(url: str) -> None:
        """Open the real transport wrapper."""
        with pytest.raises(ConnectionError):
            async with mcp_client.streamable_http_client(url):
                pass

    asyncio.run(attempt("http://MCP"))
    asyncio.run(attempt("http://COVERAGE_"))
    assert seen == ["Bearer token", "Bearer COVERAGE_token"]


def test_env_merge() -> None:
    """Existing values survive, blanks are generated and an API key is never invented."""
    template = "LLM_API_KEY=\nPOSTGRES_PASSWORD=\nMCP_TOKEN=\nUI_PORT=8501\n"
    result = setup_env.merge(template, "# note\nPOSTGRES_PASSWORD=keep=this\nMCP_TOKEN=\nEXTRA=\n")
    assert "POSTGRES_PASSWORD=keep=this\n" in result and "# note\n" in result and "EXTRA=\n" in result
    assert "\nLLM_API_KEY=\n" in result and "UI_PORT=8501" in result
    token, = [line for line in result.splitlines() if line.startswith("MCP_TOKEN=")]
    assert len(token) == len("MCP_TOKEN=") + 64
    assert setup_env.merge(template, result).count("MCP_TOKEN=") == 1
