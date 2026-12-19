from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from app.db import connect
from app.seed import initialize


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Prepare the database before accepting requests."""
    with connect() as connection:
        initialize(connection)
    yield

app = FastAPI(openapi_url=None, lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    """Report that the API is running."""
    return {"status": "ok"}
