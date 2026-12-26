"""HTTP tests use only synthetic clinic schemas and scripted model decisions."""

import json
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg import Connection

from app import accounts, llm
from app.main import app

PASSWORD = "synthetic-" + uuid4().hex


@pytest.fixture
def client(clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Skip production lifespan because the clinic fixture already initialized the schema."""
    monkeypatch.setattr(llm, "OpenAI", Mock(side_effect=AssertionError("offline")))
    return TestClient(app)


def login(client: TestClient, patient: int = 2, resume: bool = True) -> dict:
    """Create a session and use the server-issued token."""
    result = client.post("/demo/session", json={"patient_id": patient, "resume": resume}).json()
    client.headers["X-Session-Token"] = result["token"]
    return result


def staff_token(client: TestClient, clinic: Connection) -> str:
    """Create one individual staff account as the database owner and sign in."""
    accounts.replace(clinic, "nurse.one", PASSWORD, None)
    clinic.commit()
    return client.post("/staff/login", json={"username": "nurse.one", "password": PASSWORD}).json()["token"]


def script(monkeypatch: pytest.MonkeyPatch, tool: str, **args: object) -> Mock:
    """Request a tool followed by an answer only if no review was required."""
    call = {"id": "a", "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}
    model = Mock(side_effect=[{"reply": "", "tool_calls": [call], "usage": {}, "latency_ms": 2},
                              {"reply": "Done", "tool_calls": [], "usage": {}, "latency_ms": 3}])
    monkeypatch.setattr(llm, "complete", model)
    return model


def send(client: TestClient, mode: str = "guided") -> dict:
    """Send once and retry the same idempotency key."""
    body = {"message": "Please make this change", "mode": mode, "request_id": str(uuid4())}
    response = client.post("/me/chat", json=body)
    assert response.status_code == 200, response.text
    assert client.post("/me/chat", json=body).status_code == 409
    return client.get("/me").json()


def test_access(client: TestClient) -> None:
    """Patient credentials never authorize a staff endpoint or a different patient."""
    assert client.get("/me").status_code == 401
    assert client.post("/demo/session", json={"patient_id": 99999}).status_code == 404
    session = login(client)
    assert client.get("/staff/cases").status_code == 403
    assert client.get("/escalations").status_code == 403
    assert client.post("/chat", json={"session_id": session["session_id"], "patient_id": 1,
                                     "message": "hi"}).status_code == 403
    assert client.post("/actions/1/approve", json={"patient_id": 1}).status_code == 403


@pytest.mark.parametrize("mode", ["guided", "assisted"])
def test_modes(client: TestClient, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """Only explicit approval can apply a guided memory change."""
    login(client)
    model = script(monkeypatch, "save_preference", key="language", value="Arabic")
    data = send(client, mode)
    if mode == "guided":
        assert not data["preferences"] and model.call_count == 1
        action = data["actions"][0]
        assert action["change"]["value"] == "Arabic"
        path = f"/actions/{action['id']}/approve"
        assert client.post(path, json={"patient_id": 2}).json()["ok"]
        assert not client.post(path, json={"patient_id": 2}).json()["ok"]
    else:
        assert not data["actions"] and model.call_count == 2
    assert client.get("/me").json()["preferences"]["language"] == "Arabic"
    login(client, 1)
    other = client.get("/me").json()
    assert not other["history"] and not other["actions"] and not other["preferences"]
    login(client)
    assert client.get("/me").json()["history"]
    login(client, resume=False)
    assert not client.get("/me").json()["history"]


@pytest.mark.parametrize("tool,args", [
    ("join_waitlist", {"doctor_name": "Salma Hassan", "date": "2026-12-21"}),
    ("leave_waitlist", {"entry_id": 1}),
])
def test_guided_queue(client: TestClient, monkeypatch: pytest.MonkeyPatch, tool: str, args: dict) -> None:
    """A reversible waitlist operation also waits for explicit guided confirmation."""
    login(client)
    script(monkeypatch, tool, **args)
    action = send(client)["actions"][0]
    assert action["tool"] == tool and action["status"] == "pending"
    result = client.post(f"/actions/{action['id']}/reject", json={"patient_id": 2})
    assert result.json()["data"]["status"] == "rejected"


@pytest.mark.parametrize("mode", ["guided", "assisted"])
def test_booking_card(client: TestClient, clinic: Connection, monkeypatch: pytest.MonkeyPatch,
                      mode: str) -> None:
    """The backend supplies appointment details and protects expired actions."""
    login(client)
    slot, = clinic.execute("SELECT min(id) FROM slots WHERE status='free'").fetchone()
    script(monkeypatch, "book_slot", slot_id=slot)
    data = send(client, mode)
    card = data["actions"][0]
    assert card["visits"][0]["doctor_name"] and card["estimated_cost_cents"] > 0
    assert card["status"] == "pending" and card["expires_at"]
    assert data["feedback"]["confidence"] == 1 and "trace" not in data
    path = f"/actions/{card['id']}/approve"
    login(client, 1)
    assert client.post(path, json={"patient_id": 1}).status_code == 404
    login(client)
    clinic.execute("UPDATE pending_actions SET created_at=now()-interval '11 minutes'")
    clinic.commit()
    assert client.get("/me").json()["actions"][0]["status"] == "expired"
    assert client.post(path, json={"patient_id": 2}).json()["error"]["code"] == "EXPIRED"


def test_changed_quote(client: TestClient, clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed approved write remains distinct from a successful booking after refresh."""
    login(client)
    slot, = clinic.execute("SELECT min(id) FROM slots WHERE status='free'").fetchone()
    script(monkeypatch, "book_slot", slot_id=slot)
    card = send(client)["actions"][0]
    clinic.execute("UPDATE coverage_rules SET patient_cost_cents=patient_cost_cents+100")
    clinic.commit()
    result = client.post(f"/actions/{card['id']}/approve", json={"patient_id": 2})
    assert result.json()["error"]["code"] == "COST_CHANGED"
    item = client.get("/me").json()["actions"][0]
    assert item["status"] == "approved" and item["execution_succeeded"] is False
    assert clinic.execute("SELECT status FROM slots WHERE id=%s", (slot,)).fetchone() == ("free",)


def test_move_review(client: TestClient, clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Return both original and replacement appointments for the same decision."""
    login(client)
    slots = clinic.execute("SELECT id FROM slots WHERE status='free' AND doctor_id=1 "
                           "ORDER BY start_time LIMIT 2").fetchall()
    old, new = [s[0] for s in slots]
    clinic.execute("UPDATE slots SET status='booked' WHERE id=%s", (old,))
    booking, = clinic.execute("INSERT INTO bookings(patient_id,slot_id,status) "
                              "VALUES (2,%s,'confirmed') RETURNING id", (old,)).fetchone()
    clinic.commit()
    script(monkeypatch, "reschedule_booking", booking_id=booking, new_slot_id=new)
    card, = send(client)["actions"]
    original, replacement = card["visits"]
    assert original["start_time"] < replacement["start_time"]
    assert original["specialty"] == replacement["specialty"]
    assert card["tool"] == "reschedule_booking"


def test_staff_resolution(client: TestClient, clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """A resolution is authorized, atomic, audited and independent of appointment changes."""
    login(client)
    client.post("/me/chat", json={"message": "Emergency", "request_id": str(uuid4())})
    headers = {"X-Staff-Token": staff_token(client, clinic)}
    case, = client.get("/staff/cases", headers=headers).json()
    assert case["requests"] == ["Emergency"] and case["events"]
    path = f"/staff/cases/{case['id']}/resolve"
    assert client.post(path, json={"note": "Reviewed"}).status_code == 403
    for code in (200, 409):
        assert client.post(path, headers=headers, json={"note": "Reviewed"}).status_code == code
    assert clinic.execute("SELECT detail->>'staff' FROM audit_log WHERE event='staff_resolved'").fetchall() == [
        ("nurse.one",)]
    assert clinic.execute("SELECT 1 FROM access_log WHERE event='cases_viewed' AND username='nurse.one'").fetchone()
    assert clinic.execute("SELECT count(*) FROM pending_actions").fetchone() == (0,)
