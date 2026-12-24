import os
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Literal

from fastapi import FastAPI
from pydantic import BaseModel, Field

from app.actions import decide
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
    with connect() as connection:
        initialize(connection)
        delete_expired(connection)
        sessions.cleanup(connection)
        top_up_slots(connection)
        sync_faq(connection)
    yield

app = FastAPI(openapi_url=None, lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    """Report that the API is running."""
    return {"status": "ok"}


class ChatRequest(BaseModel):
    session_id: str = Field(min_length=1)
    patient_id: int = Field(gt=0, strict=True)
    message: str = Field(min_length=1)
    model: Literal["small", "main"] = "small"


@app.post("/chat")
def chat(request: ChatRequest) -> dict[str, Any]:
    """Run the agent with the selected model, defaulting to small."""
    model = os.environ["MODEL_SMALL" if request.model == "small" else "MODEL_MAIN"]
    return run_agent(request.patient_id, request.session_id, request.message, model)


class Decision(BaseModel):
    patient_id: int = Field(gt=0, strict=True)


@app.post("/actions/{id}/approve")
def approve(id: int, request: Decision) -> dict[str, Any]:
    """Execute the stored action once for its owner."""
    return decide(id, request.patient_id, True)


@app.post("/actions/{id}/reject")
def reject(id: int, request: Decision) -> dict[str, Any]:
    """Decline the action without executing it."""
    return decide(id, request.patient_id, False)


@app.get("/escalations")
def escalations() -> list[dict[str, Any]]:
    """List open cases for human review."""
    return open_escalations()
