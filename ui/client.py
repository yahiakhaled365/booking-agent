"""Small HTTP boundary. Mutations are never retried."""

import os
from typing import Any

import requests

URL = os.getenv("API_URL", "http://api:8000")


class PortalError(Exception):
    """A message safe to display in either workspace."""


def call(path: str, body: dict | None = None, *, token: str = "", staff: str = "") -> Any:
    """Use only the clinic API and keep credentials out of URLs."""
    headers = {"X-Session-Token": token} if token else {}
    if staff:
        headers["X-Staff-Key"] = staff
    try:
        response = requests.request("POST" if body is not None else "GET", URL + path,
                                    headers=headers, json=body, timeout=(4, 240 if path == "/me/chat" else 15),
                                    allow_redirects=False)
        if response.status_code in (401, 403):
            raise PortalError("Access unavailable. Check your staff key or reopen the demo patient.")
        if response.status_code in (404, 409):
            raise PortalError("This item may have changed. Refresh to check its current status.")
        if response.status_code == 422:
            raise PortalError("Check your entry and try again.")
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError):
        hint = " Refresh to check the outcome before trying again." if body else " Try refreshing shortly."
        raise PortalError("The clinic service could not be reached." + hint) from None
