import os
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Literal

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from app.actions import decide
from app import portal, usage, telemetry
from app.agent import run_agent
from app.db import connect
from app.escalation import open_escalations
from app.memory import sync_faq
from app.memory.preferences import delete_expired
from app.memory import sessions
from app.seed import initialize, top_up_slots


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Prepare the database before accepting requests."""
    telemetry.configure("api")
    with connect() as connection:
        # Bootstrap only a brand-new clinic. Never recreate missing accounting for an existing clinic.
        fresh, = connection.execute("""
            SELECT current_schema()='public' AND to_regclass('public.patients') IS NULL
                AND to_regnamespace('accounting') IS NULL
        """).fetchone()
        if fresh:
            with usage.ledger(initialize=True):
                pass
        initialize(connection)
        delete_expired(connection)
        sessions.cleanup(connection)
        top_up_slots(connection)
        sync_faq(connection)
    yield

app = FastAPI(openapi_url=None, lifespan=lifespan)
app.add_middleware(telemetry.Requests)
app.include_router(portal.router)


@app.get("/health")
def health() -> dict[str, str]:
    """Report that the API is running."""
    return {"status": "ok"}


class ChatRequest(BaseModel):
    session_id: str = Field(min_length=1)
    patient_id: int = Field(gt=0, strict=True)
    message: str = Field(min_length=1)
    model: Literal["small", "main"] = "small"


def chat(request: ChatRequest) -> dict[str, Any]:
    """Run the agent with the selected model, defaulting to small."""
    model = os.environ["MODEL_SMALL" if request.model == "small" else "MODEL_MAIN"]
    return run_agent(request.patient_id, request.session_id, request.message, model)


@app.post("/chat")
def authenticated_chat(request: ChatRequest, who: portal.Patient = Depends(portal.patient)) -> dict[str, Any]:
    """Protect the original HTTP entry point while keeping internal evaluation calls local."""
    if (request.patient_id, request.session_id) != who:
        raise HTTPException(403, "Session mismatch")
    return chat(request)


class Decision(BaseModel):
    patient_id: int = Field(gt=0, strict=True)


def verify_decision(id: int, request: Decision, who: portal.Patient = Depends(portal.patient)) -> None:
    """Check the token and action scope before entering the existing decision flow."""
    if request.patient_id != who.id:
        raise HTTPException(403, "Session mismatch")
    portal.check_action(id, who)


@app.post("/actions/{id}/approve", dependencies=[Depends(verify_decision)])
def approve(id: int, request: Decision) -> dict[str, Any]:
    """Execute the stored action once for its owner."""
    return decide(id, request.patient_id, True)


@app.post("/actions/{id}/reject", dependencies=[Depends(verify_decision)])
def reject(id: int, request: Decision) -> dict[str, Any]:
    """Decline the action without executing it."""
    return decide(id, request.patient_id, False)


@app.get("/escalations", dependencies=[Depends(portal.staff)])
def escalations() -> list[dict[str, Any]]:
    """List open cases for human review."""
    return open_escalations()
