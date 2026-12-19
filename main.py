from fastapi import FastAPI

app = FastAPI(openapi_url=None)


@app.get("/health")
def health() -> dict[str, str]:
    """Report that the API is running."""
    return {"status": "ok"}
